"""
Provides Svelte-specific instantiation of the LanguageServer class using
``svelte-language-server`` from Svelte Language Tools.
"""
# SPDX-License-Identifier: MIT

from __future__ import annotations

import logging
import os
import pathlib
import shutil
from collections.abc import Sequence
from contextlib import nullcontext
from typing import Any, cast

from overrides import override

from solidlsp import ls_types
from solidlsp.language_servers.common import (
    RuntimeDependency,
    RuntimeDependencyCollection,
    build_npm_install_command,
)
from solidlsp.language_servers.typescript_language_server import TypeScriptLanguageServer
from solidlsp.ls import (
    CallHierarchyEdge,
    CodeActionItem,
    DefinitionLocationsResult,
    DocumentDiagnosticsResult,
    DocumentSymbols,
    LanguageServerDependencyProvider,
    LanguageServerDependencyProviderSinglePath,
    LSPFileBuffer,
    ReferenceLocationsResult,
    SolidLanguageServer,
)
from solidlsp.ls_config import FilenameMatcher, LanguageServerConfig, LanguageServerId
from solidlsp.lsp_protocol_handler.lsp_types import CallHierarchyItem, DocumentSymbol, SymbolInformation
from solidlsp.settings import SolidLSPSettings

log = logging.getLogger(__name__)
TS_EXT = frozenset({".ts", ".tsx", ".mts", ".cts"})
JS_EXT = frozenset({".js", ".jsx", ".mjs", ".cjs"})
SVELTE_EXT = frozenset({".svelte"})
# cap the file listing in SvelteCompanionPreparationError so a large repo cannot bloat the message
_MAX_FAILED_FILES_IN_ERROR = 10


class SvelteCompanionPreparationError(RuntimeError):
    """Raised when the companion TypeScript server cannot be prepared deterministically."""


def _is_ts_file(uri: str) -> bool:
    return uri.lower().endswith(tuple(TS_EXT | JS_EXT))


def _is_svelte_file(uri: str) -> bool:
    return uri.lower().endswith(tuple(SVELTE_EXT))


class SvelteTypeScriptServer(TypeScriptLanguageServer):
    """Companion TypeScript language server for Svelte projects.

    Loads ``typescript-svelte-plugin`` so the TS graph becomes .svelte-aware:
    cross-file rename, find-references, and go-to-definition from .ts/.js files
    into .svelte consumers all work correctly through this companion.

    Spawned and owned by :class:`SvelteLanguageServer`; not instantiated directly.
    """

    INDEXING_PROGRESS_TIMEOUT = 120.0
    SERVER_READY_TIMEOUT = 30.0

    class DependencyProvider(TypeScriptLanguageServer.DependencyProvider):
        """Returns the pre-installed typescript-language-server binary.

        The binary is installed by ``SvelteLanguageServer.DependencyProvider``;
        this provider just resolves the pre-known path without a separate install.
        """

        def __init__(
            self,
            custom_settings: SolidLSPSettings.CustomLSSettings,
            ls_resources_dir: str,
            explicit_executable_path: str,
        ) -> None:
            super().__init__(custom_settings, ls_resources_dir)
            self._explicit_executable_path = explicit_executable_path

        @override
        def _get_or_install_core_dependency(self) -> str:
            return self._explicit_executable_path

    def __init__(
        self,
        config: LanguageServerConfig,
        repository_root_path: str,
        solidlsp_settings: SolidLSPSettings,
        svelte_plugin_path: str,
        tsdk_path: str,
        ts_ls_executable_path: str,
    ) -> None:
        self._svelte_plugin_path = svelte_plugin_path
        self._custom_tsdk_path = tsdk_path
        # store as instance state, not class attr, to avoid races across parallel instantiations
        self._explicit_ts_ls_executable = ts_ls_executable_path
        super().__init__(config, repository_root_path, solidlsp_settings)

    @override
    def get_source_fn_matcher(self) -> FilenameMatcher:
        # include .svelte so references returned by the plugin are not filtered out
        return LanguageServerId.SVELTE.get_source_fn_matcher()

    @override
    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return self.DependencyProvider(
            self._custom_settings,
            self._ls_resources_dir,
            self._explicit_ts_ls_executable,
        )

    @override
    def _get_language_id_for_file(self, relative_file_path: str) -> str:
        """.svelte files map to 'svelte' to activate the plugin; TS/JS as normal."""
        ext = os.path.splitext(relative_file_path)[1].lower()
        if ext in SVELTE_EXT:
            return "svelte"
        if ext == ".tsx":
            return "typescriptreact"
        if ext == ".jsx":
            return "javascriptreact"
        if ext in JS_EXT:
            return "javascript"
        return "typescript"

    @override
    def _get_pinned_tsdk_path(self) -> str:
        return self._custom_tsdk_path

    @override
    def _create_base_initialize_params(self) -> dict:
        params = super()._create_base_initialize_params()
        params["initializationOptions"] = {
            "plugins": [
                {
                    "name": "typescript-svelte-plugin",
                    "location": self._svelte_plugin_path,
                    "languages": ["svelte"],
                }
            ],
            "tsserver": {"path": self._custom_tsdk_path},
        }
        return params

    @override
    def _start_server(self) -> None:
        def workspace_configuration_handler(params: dict) -> list:
            items = params.get("items", [])
            return [{} for _ in items]

        self.server.on_request("workspace/configuration", workspace_configuration_handler)
        super()._start_server()

    @override
    def _handle_server_ready_timeout(self, timeout: float) -> None:
        raise TimeoutError(f"Svelte companion TypeScript server did not become ready within {timeout:.0f}s")

    @override
    def _handle_project_indexing_timeout(self, timeout: float) -> None:
        raise TimeoutError(
            f"Svelte companion TypeScript server project indexing did not complete within {timeout:.0f}s ({self.describe_indexing_state()})"
        )


class SvelteLanguageServer(SolidLanguageServer):
    """
    Svelte language server using ``svelte-language-server``.

    ``ls_specific_settings["svelte"]`` keys:
        * ``svelte_language_server_version``: version of ``svelte-language-server``
          to install (default: ``0.18.0``).
        * ``npm_registry``: optional alternative npm-compatible registry URL.
        * ``indexing_timeout``: optional timeout in seconds for companion TS indexing of
          Svelte files. Falls back to ``ls_specific_settings["typescript"].indexing_timeout``
          or the Svelte companion default.
        * ``initialization_options_configuration``: optional dict merged into
          ``initializeParams.initializationOptions.configuration`` (same top-level keys as in
          Svelte Language Tools: ``svelte``, ``prettier``, ``typescript``, …).
    """

    class DependencyProvider(LanguageServerDependencyProviderSinglePath):
        def __init__(
            self,
            custom_settings: SolidLSPSettings.CustomLSSettings,
            ls_resources_dir: str,
            ts_settings: SolidLSPSettings.CustomLSSettings,
        ) -> None:
            super().__init__(custom_settings, ls_resources_dir)
            self._ts_settings = ts_settings

        def _get_or_install_core_dependency(self) -> str:
            assert shutil.which("node") is not None, "node is not installed or isn't in PATH. Please install NodeJS and try again."
            assert shutil.which("npm") is not None, "npm is not installed or isn't in PATH. Please install npm and try again."

            package_version = self._custom_settings.get("svelte_language_server_version", "0.18.0")
            npm_registry = self._custom_settings.get("npm_registry", self._ts_settings.get("npm_registry"))
            typescript_version = self._custom_settings.get("typescript_version", self._ts_settings.get("typescript_version", "6.0.3"))
            typescript_language_server_version = self._custom_settings.get(
                "typescript_language_server_version",
                self._ts_settings.get("typescript_language_server_version", "5.1.3"),
            )
            typescript_svelte_plugin_version = self._custom_settings.get("typescript_svelte_plugin_version", "0.3.52")

            # versioned install dir avoids silently reusing stale language-server binaries
            install_dir = os.path.join(self._ls_resources_dir, f"svelte-lsp-{package_version}")
            executable_path = os.path.join(install_dir, "node_modules", ".bin", "svelteserver")
            if os.name == "nt":
                executable_path += ".cmd"

            # version file encodes all four component versions; mismatch triggers reinstall
            version_file = os.path.join(install_dir, ".installed_version")
            expected_version = (
                f"{package_version}_{typescript_version}_{typescript_language_server_version}_{typescript_svelte_plugin_version}"
            )
            needs_install = not os.path.exists(executable_path)
            if not needs_install:
                if os.path.exists(version_file):
                    with open(version_file) as fv:
                        if fv.read().strip() != expected_version:
                            needs_install = True
                else:
                    # absent version file → old install that predates companion deps
                    needs_install = True

            if needs_install:
                log.info(
                    "Installing svelte-language-server@%s + typescript@%s + typescript-language-server@%s + typescript-svelte-plugin@%s ...",
                    package_version,
                    typescript_version,
                    typescript_language_server_version,
                    typescript_svelte_plugin_version,
                )
                runtime_deps = [
                    RuntimeDependency(
                        id="svelte-language-server",
                        description="Svelte language server",
                        command=build_npm_install_command("svelte-language-server", package_version, npm_registry),
                        platform_id="any",
                    ),
                    RuntimeDependency(
                        id="typescript",
                        description="TypeScript language service",
                        command=build_npm_install_command("typescript", typescript_version, npm_registry),
                        platform_id="any",
                    ),
                    RuntimeDependency(
                        id="typescript-language-server",
                        description="TypeScript language server (companion)",
                        command=build_npm_install_command("typescript-language-server", typescript_language_server_version, npm_registry),
                        platform_id="any",
                    ),
                    RuntimeDependency(
                        id="typescript-svelte-plugin",
                        description="TypeScript plugin for Svelte cross-file awareness",
                        command=build_npm_install_command("typescript-svelte-plugin", typescript_svelte_plugin_version, npm_registry),
                        platform_id="any",
                    ),
                ]
                RuntimeDependencyCollection(runtime_deps).install(install_dir)
                with open(version_file, "w") as fv:
                    fv.write(expected_version)

            if not os.path.exists(executable_path):
                raise FileNotFoundError(
                    f"executable not found at {executable_path}; "
                    f"npm install of svelte-language-server@{package_version} did not produce the expected binary."
                )
            return executable_path

        def _create_launch_command(self, core_path: str) -> list[str]:
            # stdio suits SolidLSP's subprocess RPC; other hosts may use a different transport.
            return [core_path, "--stdio"]

    @override
    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        ts_settings = self._solidlsp_settings.get_ls_specific_settings(LanguageServerId.TYPESCRIPT)
        return self.DependencyProvider(self._custom_settings, self._ls_resources_dir, ts_settings)

    def __init__(self, config: LanguageServerConfig, repo_path: str, solidlsp_settings: SolidLSPSettings):
        resolved_root = os.path.abspath(repo_path)
        super().__init__(
            config,
            resolved_root,
            None,
            "svelte",
            solidlsp_settings,
        )
        self.repo_path: str = resolved_root
        self.tsdk_path = self._get_tsdk_path()
        self._lsp_configuration: dict[str, Any] = {}
        self._ts_server: SvelteTypeScriptServer | None = None
        self._ts_server_started: bool = False
        self._svelte_files_indexed: bool = False
        self._indexed_svelte_file_uris: list[str] = []

    def _get_tsdk_path(self) -> str:
        """
        Compute the local typescript/lib path for the Svelte language server.
        Asserts if not found, since DependencyProvider guarantees install.
        """
        package_version = self._custom_settings.get("svelte_language_server_version", "0.18.0")
        install_dir = os.path.join(self._ls_resources_dir, f"svelte-lsp-{package_version}")
        tsdk_candidate = os.path.join(install_dir, "node_modules", "typescript", "lib")
        assert os.path.isdir(tsdk_candidate), (
            f"TypeScript SDK not found at expected path: {tsdk_candidate}. Installation via DependencyProvider failed or version mismatch."
        )
        return tsdk_candidate

    def _get_install_dir(self) -> str:
        """:return: versioned install directory for svelte-language-server and companion deps."""
        version = self._custom_settings.get("svelte_language_server_version", "0.18.0")
        return os.path.join(self._ls_resources_dir, f"svelte-lsp-{version}")

    def _get_ts_ls_executable(self) -> str:
        """:return: path to the typescript-language-server binary installed alongside the svelte LS."""
        path = os.path.join(self._get_install_dir(), "node_modules", ".bin", "typescript-language-server")
        if os.name == "nt":
            path += ".cmd"
        return path

    def _get_svelte_ts_plugin_path(self) -> str:
        """:return: path to the ``typescript-svelte-plugin`` package directory."""
        return os.path.join(self._get_install_dir(), "node_modules", "typescript-svelte-plugin")

    def _find_all_svelte_files(self) -> list[str]:
        """:return: relative paths of all .svelte files in the repo (excluding ignored dirs and non-files)."""
        svelte_files: list[str] = []
        repo_root = os.path.abspath(self.repo_path)
        for root, dirs, files in os.walk(repo_root):
            dirs[:] = [
                d
                for d in dirs
                if not d.startswith(".") and not self.is_ignored_dirname(d) and not (os.name == "nt" and self.is_ignored_dirname(d.lower()))
            ]
            for fname in files:
                if not fname.lower().endswith(".svelte"):
                    continue
                full_path = os.path.join(root, fname)
                if not os.path.isfile(full_path):
                    continue
                try:
                    relative = os.path.relpath(full_path, repo_root)
                    if "is_ignored_path" in self.__dict__ or getattr(self, "_ignore_spec", None) is not None:
                        if self.is_ignored_path(relative, root_path=repo_root):
                            continue
                    svelte_files.append(relative)
                except Exception as exc:
                    log.debug("Error processing svelte file %s: %s", full_path, exc)
        return svelte_files

    def _get_companion_indexing_timeout(self) -> float:
        """:return: maximum seconds to wait for companion TS indexing after opening Svelte files."""
        ts_settings = self._solidlsp_settings.get_ls_specific_settings(LanguageServerId.TYPESCRIPT)
        timeout = self._custom_settings.get(
            "indexing_timeout",
            ts_settings.get("indexing_timeout", SvelteTypeScriptServer.INDEXING_PROGRESS_TIMEOUT),
        )
        return float(timeout)

    def _ensure_svelte_files_indexed_on_ts_server(self) -> None:
        """Open all .svelte files on the companion TS server so the plugin includes them in the TS program.

        The ``typescript-svelte-plugin``'s ``getExternalFiles`` is called by tsserver when a project
        is set up, but only after the first file in that project is opened. Opening each .svelte file
        with languageId ``"svelte"`` causes tsserver to invoke the plugin's ``getScriptSnapshot``
        for those files, adding them to the project graph so cross-file rename and references work.
        """
        if self._svelte_files_indexed:
            return
        assert self._ts_server is not None

        log.info("Indexing .svelte files on companion TypeScript server for cross-file awareness")
        svelte_files = self._find_all_svelte_files()
        log.debug("Found %d .svelte files to index", len(svelte_files))

        # prepare progress tracking BEFORE opening files to avoid a race
        self._ts_server.expect_indexing()

        failed_svelte_files = []
        first_open_error: Exception | None = None
        ensure_res = getattr(self._ts_server, "_ensure_reservation_state", None)
        res_lock = ensure_res()[1] if callable(ensure_res) else nullcontext()
        for svelte_file in svelte_files:
            try:
                with self._ts_server.open_file(svelte_file) as file_buffer:
                    with res_lock:
                        file_buffer.ref_count += 1
                        file_buffer._is_workspace_activation_buffer = True
                    self._indexed_svelte_file_uris.append(file_buffer.uri)
            except Exception as exc:
                log.debug("Failed to open %s on companion TS server: %s", svelte_file, exc)
                if first_open_error is None:
                    first_open_error = exc
                failed_svelte_files.append(svelte_file)

        if failed_svelte_files:
            shown_files = sorted(failed_svelte_files)[:_MAX_FAILED_FILES_IN_ERROR]
            remainder = len(failed_svelte_files) - len(shown_files)
            listing = ", ".join(shown_files) + (f" and {remainder} more" if remainder else "")
            raise SvelteCompanionPreparationError(
                f"Failed to open {len(failed_svelte_files)} Svelte file(s) on companion TypeScript server: {listing}"
            ) from first_open_error

        self._svelte_files_indexed = True
        log.info("Svelte file indexing complete; waiting for companion TS server to finish processing")

        timeout = self._get_companion_indexing_timeout()
        if self._ts_server._wait_for_indexing_start_or_completion(timeout=timeout):
            log.info("Companion TypeScript server finished indexing .svelte files")
        else:
            raise TimeoutError(
                f"Companion TypeScript server did not finish indexing {len(svelte_files)} .svelte files within {timeout:.0f}s "
                f"({self._ts_server.describe_indexing_state()})"
            )

    def _cleanup_indexed_svelte_files(self) -> None:
        """Decrement ref-counts for all .svelte files opened during indexing."""
        if not self._indexed_svelte_file_uris or self._ts_server is None:
            self._indexed_svelte_file_uris.clear()
            return
        log.debug("Cleaning up %d indexed .svelte files", len(self._indexed_svelte_file_uris))
        ensure_res = getattr(self._ts_server, "_ensure_reservation_state", None)
        res_lock = ensure_res()[1] if callable(ensure_res) else nullcontext()
        for uri in list(self._indexed_svelte_file_uris):
            try:
                with res_lock:
                    file_buffer = self._ts_server.open_file_buffers.get(uri)
                    if file_buffer is not None:
                        file_buffer.ref_count -= 1
                        if file_buffer.ref_count <= 0:
                            file_buffer.ref_count = 0
                            try:
                                file_buffer.close()
                            finally:
                                if self._ts_server.open_file_buffers.get(uri) is file_buffer:
                                    del self._ts_server.open_file_buffers[uri]
            except Exception as exc:
                log.debug("Error closing indexed svelte file %s: %s", uri, exc)
        self._indexed_svelte_file_uris.clear()

    @override
    def _iter_companion_servers(self) -> tuple[SolidLanguageServer, ...]:
        if self._ts_server is not None and self._ts_server_started:
            return (self._ts_server,)
        return ()

    def _start_typescript_server(self) -> None:
        """Spawn the companion :class:`SvelteTypeScriptServer`, wait for ready, then index .svelte files."""
        try:
            ts_config = LanguageServerConfig(
                ls_id=LanguageServerId.TYPESCRIPT,
                ignored_paths=list(self.config.ignored_paths),
                trace_lsp_communication=False,
                encoding=self.config.encoding,
                workspace_folders=list(self.config.workspace_folders),
                additional_workspace_folders=list(self.config.additional_workspace_folders),
                is_project_trusted=self.config.is_project_trusted,
            )
            log.info("Creating companion SvelteTypeScriptServer")
            self._ts_server = SvelteTypeScriptServer(
                config=ts_config,
                repository_root_path=self.repo_path,
                solidlsp_settings=self._solidlsp_settings,
                svelte_plugin_path=self._get_svelte_ts_plugin_path(),
                tsdk_path=self.tsdk_path,
                ts_ls_executable_path=self._get_ts_ls_executable(),
            )
            self._ts_server.server.ls_id = self.ls_id
            self._ts_server.set_request_timeout(getattr(self.server, "_request_timeout", None))
            log.info("Starting companion SvelteTypeScriptServer")
            self._ts_server.start()
            self._ts_server_started = True
            log.info("Companion SvelteTypeScriptServer ready")
            self._ensure_svelte_files_indexed_on_ts_server()
        except (TimeoutError, SvelteCompanionPreparationError):
            log.exception("Failed to prepare companion SvelteTypeScriptServer; aborting Svelte server startup")
            self._stop_typescript_server()
            raise
        except Exception:
            log.exception("Error starting companion SvelteTypeScriptServer; TS-side operations degrade to svelte LS")
            self._stop_typescript_server()
        except BaseException:
            self._stop_typescript_server()
            raise

    def _stop_typescript_server(self) -> None:
        """Shut down the companion TypeScript server if running."""
        if self._ts_server is not None:
            self._cleanup_indexed_svelte_files()
            try:
                log.info("Stopping companion SvelteTypeScriptServer")
                self._ts_server.stop()
            except Exception as exc:
                log.warning("Error stopping companion SvelteTypeScriptServer: %s", exc)
            finally:
                self._ts_server = None
                self._ts_server_started = False

    def _wrap_notify_send_for_ts_js_mirror(self) -> None:
        """Mirror TS/JS didChange via ``$/onDidChangeTsOrJsFile`` so the server updates TS snapshots.

        Unlike upstream ``svelte-vscode`` (svelte-only documentSelector), Serena must also open and
        query TS/JS files directly through the same server instance. Standard sync notifications are
        therefore kept; ``$/onDidChangeTsOrJsFile`` is sent additionally for didChange so the svelte
        LS keeps its internal TS snapshot in sync with the open-buffer content.
        """
        _orig_notify_send = self.server.notify.send_notification

        def send_notification_wrapped(method: str, params: dict | None = None) -> None:
            _orig_notify_send(method, params)
            if method != "textDocument/didChange" or not params:
                return
            text_document = params.get("textDocument")
            if not text_document:
                return
            uri = text_document.get("uri")
            if not uri:
                return
            fb = self.open_file_buffers.get(uri)
            # Extension, not languageId: .tsx/.jsx open as typescriptreact/javascriptreact (#2066/#1436); `_is_ts_file` is this class's TS/JS source of truth.
            if fb is None or not _is_ts_file(uri):
                return
            changes = params.get("contentChanges")
            if changes is None:
                return
            _orig_notify_send("$/onDidChangeTsOrJsFile", {"uri": uri, "changes": changes})

        self.server.notify.send_notification = send_notification_wrapped

    def _create_base_initialize_params(self) -> dict:
        """
        Returns the initialize params for the Svelte Language Server.

        Builds the full ``initializationOptions.configuration`` section mirroring all
        keys expected by ``svelte-language-server`` plugins (svelte, prettier, emmet,
        typescript, javascript, js/ts, css, less, scss, html). Caller-supplied overrides
        from ``initialization_options_configuration`` are deep-merged on top.
        The resulting dict is also stored as :attr:`_lsp_configuration` so
        ``workspace/configuration`` requests can be answered with real values.
        """
        # base configuration mirroring all plugin-sections from svelte-vscode initializationOptions
        lsp_config: dict[str, Any] = {
            "svelte": {},
            "prettier": {},
            "emmet": {},
            "javascript": {"tsdk": self.tsdk_path},
            "typescript": {"tsdk": self.tsdk_path},
            "js/ts": {"tsdk": self.tsdk_path},
            "css": {},
            "less": {},
            "scss": {},
            "html": {},
        }

        # apply caller-supplied overrides (same top-level keys)
        for key, val in self._custom_settings.get("initialization_options_configuration", {}).items():
            if key in lsp_config and isinstance(lsp_config[key], dict) and isinstance(val, dict):
                lsp_config[key] = {**lsp_config[key], **val}
            else:
                lsp_config[key] = val

        self._lsp_configuration = lsp_config

        initialize_params: dict = {
            "locale": "en",
            "capabilities": {
                "textDocument": {
                    "synchronization": {"didSave": True, "dynamicRegistration": True},
                    "completion": {"dynamicRegistration": True, "completionItem": {"snippetSupport": True}},
                    "definition": {"dynamicRegistration": True, "linkSupport": True},
                    "references": {"dynamicRegistration": True},
                    "documentSymbol": {
                        "dynamicRegistration": True,
                        "hierarchicalDocumentSymbolSupport": True,
                        "symbolKind": {"valueSet": list(range(1, 27))},
                    },
                    "hover": {"dynamicRegistration": True, "contentFormat": ["markdown", "plaintext"]},
                    "signatureHelp": {"dynamicRegistration": True},
                    "codeAction": {"dynamicRegistration": True},
                    "rename": {"dynamicRegistration": True, "prepareSupport": True},
                    "implementation": {"dynamicRegistration": True},
                    "typeDefinition": {"dynamicRegistration": True},
                    "diagnostic": {"dynamicRegistration": True},
                    "publishDiagnostics": {"relatedInformation": True},
                },
                "workspace": {
                    "applyEdit": True,
                    "configuration": True,
                    "workspaceFolders": True,
                    "didChangeConfiguration": {"dynamicRegistration": True},
                    "didChangeWatchedFiles": {"dynamicRegistration": True, "relativePatternSupport": True},
                    "symbol": {"dynamicRegistration": True},
                    "diagnostics": {"refreshSupport": True},
                    "fileOperations": {"didRename": True},
                },
            },
            "initializationOptions": {
                "isTrusted": True,
                "dontFilterIncompleteCompletions": True,
                "configuration": lsp_config,
            },
        }
        return initialize_params

    def _start_server(self) -> None:
        def window_log_message(msg: dict) -> None:
            log.info("LSP: window/logMessage: %s", msg)

        def register_capability_handler(params: dict) -> None:
            assert "registrations" in params

        def configuration_handler(params: dict) -> list:
            items = params.get("items", [])
            result = []
            for item in items:
                section = item.get("section", "") if isinstance(item, dict) else ""
                result.append(self._lsp_configuration.get(section, {}))
            return result

        def workspace_apply_edit_handler(_params: dict) -> dict[str, Any]:
            return {"applied": False}

        def work_done_progress_create(_params: dict) -> dict:
            return {}

        def do_nothing(_params: dict) -> None:
            pass

        self.server.on_notification("$/progress", do_nothing)
        self.server.on_notification("window/logMessage", window_log_message)
        self.server.on_request("client/registerCapability", register_capability_handler)
        self.server.on_request("window/workDoneProgress/create", work_done_progress_create)
        self.server.on_request("workspace/applyEdit", workspace_apply_edit_handler)
        self.server.on_request("workspace/configuration", configuration_handler)
        self.server.on_request("workspace/diagnostic/refresh", do_nothing)
        # `inlayHint` is singular per the LSP spec; the previous `inlayHints`
        # spelling matched no real request and was therefore never invoked.
        self.server.on_request("workspace/inlayHint/refresh", do_nothing)
        self.server.on_request("workspace/semanticTokens/refresh", do_nothing)
        self._wrap_notify_send_for_ts_js_mirror()
        self.server.start()

        init_params = self._create_initialize_params()
        init_response = self.server.send.initialize(init_params)

        assert "documentSymbolProvider" in init_response["capabilities"], "Svelte LSP did not advertise documentSymbolProvider"
        assert "definitionProvider" in init_response["capabilities"], "Svelte LSP did not advertise definitionProvider"

        self.server.notify.initialized({})
        self._start_typescript_server()

    @staticmethod
    def _deduplicate_reference_locations(a: list[ls_types.Location], b: list[ls_types.Location]) -> list[ls_types.Location]:
        seen = set()

        for loc in a:
            start = loc["range"]["start"]
            loc_key = os.path.normcase(loc["absolutePath"]) if "absolutePath" in loc else loc["uri"]
            seen.add((loc_key, start["line"], start["character"]))

        deduped_refs = list(a)

        for loc in b:
            start = loc["range"]["start"]
            loc_key = os.path.normcase(loc["absolutePath"]) if "absolutePath" in loc else loc["uri"]
            key = (loc_key, start["line"], start["character"])

            if key not in seen:
                seen.add(key)
                deduped_refs.append(loc)

        return deduped_refs

    @override
    def stop(self, shutdown_timeout: float = 5.0) -> None:
        self._stop_typescript_server()
        super().stop(shutdown_timeout)

    @override
    def can_open_in_ls(self, buffer: LSPFileBuffer) -> bool:
        """Keep TS/JS documents on the companion server to preserve Svelte import diagnostics."""
        return not _is_ts_file(buffer.uri)

    @override
    def request_references_with_status(self, relative_file_path: str, line: int, column: int) -> ReferenceLocationsResult:
        """Combine references from svelte LS and companion TS server while preserving completeness metadata.

        For .svelte files: svelte LS + ``$/getComponentReferences``.
        For .ts/.js files: companion TS server (svelte-plugin-aware) merged with
        svelte LS ``$/getFileReferences`` to maximise cross-file coverage.
        Returns only file-level references for TS/JS files if the companion is unavailable.
        """
        normalize_helper = self.ReferencesLocationRequest(self, relative_file_path, line, column)
        partial_reasons: list[str] = []

        if _is_ts_file(relative_file_path):
            # Opening a TS/JS document in svelteserver can invalidate its export snapshot.
            # The file-level request needs only a URI and does not open the document.
            symbol_refs: list[ls_types.Location] = []
            results: list[ReferenceLocationsResult] = []
            if self._ts_server is not None:
                with self._synced_companion_context(self._ts_server, relative_file_path):
                    ts_result = self._ts_server.request_references_with_status(relative_file_path, line, column)
                results.append(ts_result)
                symbol_refs = self._deduplicate_reference_locations(symbol_refs, ts_result.locations)
            else:
                partial_reasons.append(
                    f"Companion TypeScript server is unavailable for {relative_file_path}; Svelte cross-file references may be incomplete."
                )

            raw = self.server.send_request("$/getFileReferences", cast(Any, self._resolve_file_uri(relative_file_path)))
            if raw is not None and not isinstance(raw, list):
                partial_reasons.append(f"Unexpected $/getFileReferences response type: {type(raw).__name__}")
            file_refs = normalize_helper.normalize_response(raw if isinstance(raw, list) else [])
            symbol_refs = self._deduplicate_reference_locations(symbol_refs, file_refs)
            return self._merge_reference_results(
                results,
                symbol_refs,
                extra_dropped=normalize_helper.dropped_locations,
                extra_partial_reasons=partial_reasons,
            )

        primary_result = super().request_references_with_status(relative_file_path, line, column)
        symbol_refs = list(primary_result.locations)
        results = [primary_result]
        if _is_svelte_file(relative_file_path):
            raw = self.server.send_request("$/getComponentReferences", cast(Any, self._resolve_file_uri(relative_file_path)))
            if raw is not None and not isinstance(raw, list):
                partial_reasons.append(f"Unexpected $/getComponentReferences response type: {type(raw).__name__}")
            comp_refs = normalize_helper.normalize_response(raw if isinstance(raw, list) else [])
            symbol_refs = self._deduplicate_reference_locations(symbol_refs, comp_refs)

        return self._merge_reference_results(
            results,
            symbol_refs,
            extra_dropped=normalize_helper.dropped_locations,
            extra_partial_reasons=partial_reasons,
        )

    @override
    def request_references(self, relative_file_path: str, line: int, column: int) -> list[ls_types.Location]:
        return self.request_references_with_status(relative_file_path, line, column).locations

    @override
    def request_rename_symbol_edit(self, relative_file_path: str, line: int, column: int, new_name: str) -> ls_types.WorkspaceEdit | None:
        """Delegate TS/JS renames to the companion so the svelte plugin handles cross-file edits.

        Falls back to the svelte LS when the companion is unavailable or when the file is .svelte.
        """
        if _is_ts_file(relative_file_path) and self._ts_server is not None:
            with self._synced_companion_context(self._ts_server, relative_file_path):
                return self._ts_server.request_rename_symbol_edit(relative_file_path, line, column, new_name)
        return super().request_rename_symbol_edit(relative_file_path, line, column, new_name)

    @override
    def request_definition_with_status(self, relative_file_path: str, line: int, column: int) -> DefinitionLocationsResult:
        """Delegate TS/JS go-to-definition to the companion for .svelte-aware resolution while preserving status."""
        if _is_ts_file(relative_file_path) and self._ts_server is not None:
            with self._synced_companion_context(self._ts_server, relative_file_path):
                return self._ts_server.request_definition_with_status(relative_file_path, line, column)
        return super().request_definition_with_status(relative_file_path, line, column)

    @override
    def request_definition(self, relative_file_path: str, line: int, column: int) -> list[ls_types.Location]:
        """Delegate TS/JS go-to-definition to the companion for .svelte-aware resolution.

        Falls back to the svelte LS when the companion is unavailable or when the file is .svelte.
        """
        return self.request_definition_with_status(relative_file_path, line, column).locations

    def _mirror_ts_js_change_to_svelte(self, file_buffer: LSPFileBuffer) -> None:
        """Notify svelteserver of in-memory TS/JS buffer mutations when the file is not opened on svelteserver."""
        if not file_buffer.is_open_in_ls and _is_ts_file(file_buffer.uri):
            self.server.notify.send_notification(
                "$/onDidChangeTsOrJsFile",
                {"uri": file_buffer.uri, "changes": [{"text": file_buffer.contents}]},
            )

    @override
    def _apply_set_contents_to_buffer_locked(self, file_buffer: LSPFileBuffer, new_contents: str) -> None:
        super()._apply_set_contents_to_buffer_locked(file_buffer, new_contents)
        self._mirror_ts_js_change_to_svelte(file_buffer)

    @override
    def _apply_insert_to_buffer_locked(
        self, file_buffer: LSPFileBuffer, line: int, column: int, text_to_be_inserted: str
    ) -> tuple[int, int]:
        result = super()._apply_insert_to_buffer_locked(file_buffer, line, column, text_to_be_inserted)
        self._mirror_ts_js_change_to_svelte(file_buffer)
        return result

    @override
    def _apply_delete_to_buffer_locked(self, file_buffer: LSPFileBuffer, start: ls_types.Position, end: ls_types.Position) -> str:
        deleted = super()._apply_delete_to_buffer_locked(file_buffer, start, end)
        self._mirror_ts_js_change_to_svelte(file_buffer)
        return deleted

    @override
    def _apply_text_edits_to_buffer_locked(self, file_buffer: LSPFileBuffer, edits: list[ls_types.TextEdit]) -> None:
        super()._apply_text_edits_to_buffer_locked(file_buffer, edits)
        self._mirror_ts_js_change_to_svelte(file_buffer)

    @override
    def _sync_open_buffers_reload(self, abs_path: pathlib.Path) -> None:
        super()._sync_open_buffers_reload(abs_path)
        _tx_lock, res_lock, _reserved_paths, _reserved_prefixes = self._ensure_reservation_state()
        with res_lock:
            for fb in self._find_open_buffers_for_path_locked(abs_path):
                self._mirror_ts_js_change_to_svelte(fb)

    @override
    def resync_open_buffer_for_path(self, abs_path: pathlib.Path, *, force: bool = False) -> bool:
        synced = super().resync_open_buffer_for_path(abs_path, force=force)
        if synced:
            _tx_lock, res_lock, _reserved_paths, _reserved_prefixes = self._ensure_reservation_state()
            with res_lock:
                for fb in self._find_open_buffers_for_path_locked(abs_path):
                    self._mirror_ts_js_change_to_svelte(fb)
        return synced

    @override
    def _request_raw_document_symbols(
        self, relative_file_path: str, file_data: LSPFileBuffer | None
    ) -> list[SymbolInformation] | list[DocumentSymbol] | None:
        if _is_ts_file(relative_file_path) and self._ts_server is not None:
            with self._synced_companion_context(
                self._ts_server, relative_file_path, extra_dirty_buffer=(relative_file_path, file_data)
            ) as comp_fb:
                return self._ts_server._request_raw_document_symbols(relative_file_path, file_data=comp_fb)
        return super()._request_raw_document_symbols(relative_file_path, file_data)

    @override
    def _document_symbols_cache_fingerprint(self) -> int:
        return 3

    @override
    def _build_document_symbols_from_raw_symbols(self, relative_file_path: str, file_buffer: LSPFileBuffer) -> DocumentSymbols:
        document_symbols = super()._build_document_symbols_from_raw_symbols(relative_file_path, file_buffer=file_buffer)
        if _is_ts_file(relative_file_path) and self._ts_server is not None and document_symbols.root_symbols:
            with self._open_file_context(relative_file_path, file_buffer, open_in_ls=False) as file_data:
                return self._ts_server._extend_ts_document_symbols(document_symbols, file_data)
        return document_symbols

    @override
    def request_text_document_diagnostics_with_status(
        self,
        relative_file_path: str,
        start_line: int = 0,
        end_line: int = -1,
        min_severity: int = 4,
    ) -> DocumentDiagnosticsResult:
        if _is_ts_file(relative_file_path) and self._ts_server is not None:
            with self._synced_companion_context(self._ts_server, relative_file_path):
                return self._ts_server.request_text_document_diagnostics_with_status(relative_file_path, start_line, end_line, min_severity)
        return super().request_text_document_diagnostics_with_status(relative_file_path, start_line, end_line, min_severity)

    @override
    def get_published_diagnostics_generation(self, relative_file_path: str) -> int:
        if _is_ts_file(relative_file_path) and self._ts_server is not None:
            return self._ts_server.get_published_diagnostics_generation(relative_file_path)
        return super().get_published_diagnostics_generation(relative_file_path)

    @override
    def get_cached_published_text_document_diagnostics(
        self,
        relative_file_path: str,
        start_line: int = 0,
        end_line: int = -1,
        min_severity: int = 4,
    ) -> list[ls_types.Diagnostic] | None:
        if _is_ts_file(relative_file_path) and self._ts_server is not None:
            return self._ts_server.get_cached_published_text_document_diagnostics(relative_file_path, start_line, end_line, min_severity)
        return super().get_cached_published_text_document_diagnostics(relative_file_path, start_line, end_line, min_severity)

    @override
    def request_published_text_document_diagnostics(
        self,
        relative_file_path: str,
        after_generation: int = -1,
        timeout: float = 2.5,
        start_line: int = 0,
        end_line: int = -1,
        min_severity: int = 4,
        allow_cached: bool = True,
    ) -> list[ls_types.Diagnostic] | None:
        if _is_ts_file(relative_file_path) and self._ts_server is not None:
            with self._synced_companion_context(self._ts_server, relative_file_path):
                return self._ts_server.request_published_text_document_diagnostics(
                    relative_file_path,
                    after_generation=after_generation,
                    timeout=timeout,
                    start_line=start_line,
                    end_line=end_line,
                    min_severity=min_severity,
                    allow_cached=allow_cached,
                )
        return super().request_published_text_document_diagnostics(
            relative_file_path,
            after_generation=after_generation,
            timeout=timeout,
            start_line=start_line,
            end_line=end_line,
            min_severity=min_severity,
            allow_cached=allow_cached,
        )

    @override
    def request_document_formatting(
        self,
        relative_file_path: str,
        *,
        start_line: int | None = None,
        end_line: int | None = None,
        tab_size: int = 4,
        insert_spaces: bool = True,
    ) -> list[ls_types.TextEdit]:
        if _is_ts_file(relative_file_path) and self._ts_server is not None:
            with self._synced_companion_context(self._ts_server, relative_file_path):
                return self._ts_server.request_document_formatting(
                    relative_file_path,
                    start_line=start_line,
                    end_line=end_line,
                    tab_size=tab_size,
                    insert_spaces=insert_spaces,
                )
        return super().request_document_formatting(
            relative_file_path,
            start_line=start_line,
            end_line=end_line,
            tab_size=tab_size,
            insert_spaces=insert_spaces,
        )

    @override
    def request_code_actions(
        self,
        relative_file_path: str,
        *,
        start_line: int | None = None,
        end_line: int | None = None,
        only_kinds: Sequence[str] | None = None,
    ) -> list[CodeActionItem]:
        if _is_ts_file(relative_file_path) and self._ts_server is not None:
            with self._synced_companion_context(self._ts_server, relative_file_path):
                return self._ts_server.request_code_actions(
                    relative_file_path,
                    start_line=start_line,
                    end_line=end_line,
                    only_kinds=only_kinds,
                )
        return super().request_code_actions(
            relative_file_path,
            start_line=start_line,
            end_line=end_line,
            only_kinds=only_kinds,
        )

    @override
    def supports_document_formatting(self) -> bool:
        return super().supports_document_formatting() or (self._ts_server is not None and self._ts_server.supports_document_formatting())

    @override
    def supports_document_range_formatting(self) -> bool:
        return super().supports_document_range_formatting() or (
            self._ts_server is not None and self._ts_server.supports_document_range_formatting()
        )

    @override
    def supports_code_actions(self) -> bool:
        return super().supports_code_actions() or (self._ts_server is not None and self._ts_server.supports_code_actions())

    @override
    def supports_call_hierarchy(self) -> bool | None:
        primary = super().supports_call_hierarchy()
        secondary = self._ts_server.supports_call_hierarchy() if self._ts_server is not None else False
        if primary is True or secondary is True:
            return True
        if primary is False and secondary is False:
            return False
        return None

    @override
    def resolve_code_action(self, item: CodeActionItem, *, relative_file_path: str | None = None) -> CodeActionItem:
        if (
            self._ts_server is not None
            and relative_file_path is not None
            and _is_ts_file(relative_file_path)
            and self._ts_server.server_started
            and self._ts_server._supports_code_action_resolve()
        ):
            return self._ts_server.resolve_code_action(item, relative_file_path=relative_file_path)
        return super().resolve_code_action(item, relative_file_path=relative_file_path)

    @override
    def request_call_hierarchy_outgoing_calls(
        self, relative_file_path: str, line: int, column: int
    ) -> tuple[CallHierarchyItem | None, list[CallHierarchyEdge], bool]:
        if _is_ts_file(relative_file_path) and self._ts_server is not None:
            with self._synced_companion_context(self._ts_server, relative_file_path):
                return self._ts_server.request_call_hierarchy_outgoing_calls(relative_file_path, line, column)
        return super().request_call_hierarchy_outgoing_calls(relative_file_path, line, column)

    @override
    def request_call_hierarchy_incoming_calls(
        self, relative_file_path: str, line: int, column: int
    ) -> tuple[CallHierarchyItem | None, list[CallHierarchyEdge], bool]:
        if _is_ts_file(relative_file_path) and self._ts_server is not None:
            with self._synced_companion_context(self._ts_server, relative_file_path):
                return self._ts_server.request_call_hierarchy_incoming_calls(relative_file_path, line, column)
        return super().request_call_hierarchy_incoming_calls(relative_file_path, line, column)

    @override
    def _get_language_id_for_file(self, relative_file_path: str) -> str:
        ext = os.path.splitext(relative_file_path)[1].lower()
        # JSX must use *react language IDs (same as typescript_language_server / #1436)
        if ext == ".tsx":
            return "typescriptreact"
        if ext == ".jsx":
            return "javascriptreact"
        if ext in TS_EXT:
            return "typescript"
        if ext in JS_EXT:
            return "javascript"
        return self.language_id

    @override
    def is_ignored_dirname(self, dirname: str) -> bool:
        return super().is_ignored_dirname(dirname) or dirname in ["node_modules", "dist", "build", "coverage"]
