"""
Angular Language Server integration for Serena.

Architecture (tri-server, modeled on the Vue LS dual-server pattern but with
an additional HTML companion because ngserver does not implement
``textDocument/documentSymbol`` for any file type):

    ngserver (parent process, this class)
        - handles .html templates: definition, references, hover, completion,
          rename on template expressions (@if/@for/{{ }}/[prop]/(event))
        - handles .ts references (ngserver aggregates template + TS usages in
          one pass; typescript-language-server alone misses template usages
          and often returns partial cross-file .ts references on Angular
          projects where files aren't pre-opened). It answers from the project
          owning the queried file only, so the companion's answer is merged in
          to cover callers in other projects (additional workspace folders,
          monorepos with several tsconfigs)
        - exposes Angular-specific custom requests
          (IsInAngularProject, GetComponentsWithTemplateFile, ...)
        - DOES NOT implement ``textDocument/documentSymbol`` at all — returns
          -32601 for every .html and we do not route documentSymbol to it.

    CompanionTypeScriptServer (companion process)
        - handles .ts/.tsx/.cts/.mts documentSymbol, definition, hover, rename
        - the @angular/language-service plugin is loaded into the companion
          typescript-language-server via initializationOptions.plugins, which
          makes tsserver Angular-aware for completions/hover on inline
          templates. (Note: template *references* on .ts symbols are
          empirically incomplete here; see ngserver routing above.)

    VsCodeHtmlLanguageServer (companion process)
        - handles .html ``textDocument/documentSymbol`` only: returns the
          structural element tree (``<section>``, ``<app-*>``, ``<mat-*>``…)
          which ngserver refuses to provide. Angular template directives like
          ``@if``/``@for`` are passed through as text content, which is fine —
          this companion is only for structural outline.

Routing:
    request_document_symbols(.ts)   -> companion TS server
    request_document_symbols(.html) -> companion HTML server
    request_definition(.ts)         -> companion TS server
    request_definition(.html)       -> ngserver
    request_references(.ts)         -> ngserver + companion TS server (union)
    request_references(.html)       -> ngserver
    request_hover(.ts)              -> companion TS server
    request_hover(.html)            -> ngserver
    request_implementation(.ts)     -> companion TS server
    request_implementation(.html)   -> unsupported (ngserver answers -32601)
    request_rename_symbol_edit      -> companion TS server (.ts), ngserver (.html)
    published diagnostics (.ts)     -> companion TS server
    published diagnostics (.html)   -> ngserver
      ("published diagnostics" = request_published_text_document_diagnostics plus the
       cached/generation accessors, which must route identically or the generation
       counter would be read off a different server than the diagnostics.)

Hard project requirements (failure modes if violated):
    * tsconfig.json at the repository root (or above any opened .ts file).
    * @angular/core resolvable from that tsconfig, i.e. ``npm install`` has been
      run in the project. Without it, ngserver's `isInAngularProject` returns
      false for every file and template features silently return empty.
"""
# SPDX-License-Identifier: MIT

from __future__ import annotations

import json
import logging
import os
import pathlib
import shutil
import threading

from overrides import override

from solidlsp.language_servers.common import RuntimeDependency, RuntimeDependencyCollection, build_npm_install_command
from solidlsp.language_servers.typescript_companion import (
    CompanionTypeScriptServer,
    LanguageServerWithTypeScriptCompanion,
    TypeScriptPlugin,
)
from solidlsp.language_servers.typescript_language_server import TypeScriptLanguageServer
from solidlsp.language_servers.vscode_html_language_server import VsCodeHtmlLanguageServer
from solidlsp.ls import (
    LSPFileBuffer,
    ReferenceLocationsResult,
    SolidLanguageServer,
)
from solidlsp.ls_config import LanguageServerConfig, LanguageServerId
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.lsp_protocol_handler.lsp_types import DocumentSymbol, SymbolInformation
from solidlsp.lsp_protocol_handler.server import ProcessLaunchInfo
from solidlsp.settings import SolidLSPSettings

log = logging.getLogger(__name__)

# Angular installs four interdependent npm packages into a single ``node_modules`` (npm
# hoists them so ngserver's plugin resolution works); the install-dir name encodes all
# four versions so a bump of any single one routes to a fresh subdir.
DEFAULT_ANGULAR_LANGUAGE_SERVER_VERSION = "21.2.10"
DEFAULT_ANGULAR_LANGUAGE_SERVICE_VERSION = "21.2.10"
DEFAULT_TYPESCRIPT_VERSION = "5.9.3"
DEFAULT_TYPESCRIPT_LANGUAGE_SERVER_VERSION = "5.1.3"
NGSERVER_BIN = "ngserver"
TSLS_BIN = "typescript-language-server"


class AngularLanguageServer(LanguageServerWithTypeScriptCompanion):
    """
    Angular Language Server — dual-process orchestration of ngserver + a companion
    typescript-language-server with the @angular/language-service plugin loaded.

    ``ls_specific_settings["angular"]`` keys:
        * ``angular_language_server_version``: version of ``@angular/language-server``
          (default: ``21.2.10``).
        * ``angular_language_service_version``: version of ``@angular/language-service``
          (default: matches the language-server version).
        * ``typescript_version``: TypeScript version installed for the companion
          (default: ``5.9.3``).
        * ``typescript_language_server_version``: typescript-language-server version
          (default: ``5.1.3``).
        * ``npm_registry``: optional alternative npm registry URL.
    """

    NG_SERVER_READY_TIMEOUT = 30.0
    # Upper bound on the warm-up seed search once a usable (non-component) seed is already in hand.
    MAX_SEED_SEARCH_DIRS = 2000
    HTML_SERVER_READY_TIMEOUT = 10.0

    _IGNORED_DIRNAMES = (*LanguageServerWithTypeScriptCompanion._IGNORED_DIRNAMES, ".angular", ".nx")

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings):
        ng_executable, self._tsdk_path, self._ts_ls_executable, self._angular_plugin_path, self._install_dir = (
            self._setup_runtime_dependencies(config, solidlsp_settings)
        )
        ng_cmd = [
            ng_executable,
            "--stdio",
            "--tsProbeLocations",
            os.path.join(self._install_dir, "node_modules"),
            "--ngProbeLocations",
            os.path.join(self._install_dir, "node_modules"),
        ]
        super().__init__(
            config,
            repository_root_path,
            ProcessLaunchInfo(cmd=ng_cmd, cwd=repository_root_path),
            "angular",
            solidlsp_settings,
        )
        self.server_ready = threading.Event()
        self._html_server: VsCodeHtmlLanguageServer | None = None
        self._html_server_started = False

    @override
    def _create_typescript_server(self, config: LanguageServerConfig) -> CompanionTypeScriptServer:
        return CompanionTypeScriptServer(
            config,
            self.repository_root_path,
            self._solidlsp_settings,
            source_fn_matcher=self.get_source_fn_matcher(),
            plugin=TypeScriptPlugin("@angular/language-service", self._angular_plugin_path, "html"),
            tsdk_path=self._tsdk_path,
            ts_ls_executable_path=self._ts_ls_executable,
        )

    @override
    def _get_language_id_for_file(self, relative_file_path: str) -> str:
        if self._is_html_template_file(relative_file_path):
            return "html"
        return super()._get_language_id_for_file(relative_file_path)

    @staticmethod
    def _is_html_template_file(file_path: str) -> bool:
        return os.path.splitext(file_path)[1].lower() in (".html", ".htm")

    @classmethod
    def _setup_runtime_dependencies(
        cls, config: LanguageServerConfig, solidlsp_settings: SolidLSPSettings
    ) -> tuple[str, str, str, str, str]:
        """
        Install the Angular LS stack into the managed ls_resources_dir.

        :return: tuple of (ngserver_path, tsdk_path, ts_ls_executable_path, angular_plugin_path, install_dir)
        """
        assert shutil.which("node") is not None, "node is not installed or isn't in PATH. Please install NodeJS and try again."
        assert shutil.which("npm") is not None, "npm is not installed or isn't in PATH. Please install npm and try again."

        ng_settings = solidlsp_settings.get_ls_specific_settings(LanguageServerId.ANGULAR)
        ts_settings = solidlsp_settings.get_ls_specific_settings(LanguageServerId.TYPESCRIPT)
        ls_version = ng_settings.get("angular_language_server_version", DEFAULT_ANGULAR_LANGUAGE_SERVER_VERSION)
        svc_version = ng_settings.get("angular_language_service_version", DEFAULT_ANGULAR_LANGUAGE_SERVICE_VERSION)
        ts_version = ng_settings.get("typescript_version", ts_settings.get("typescript_version", DEFAULT_TYPESCRIPT_VERSION))
        tsls_version = ng_settings.get(
            "typescript_language_server_version",
            ts_settings.get("typescript_language_server_version", DEFAULT_TYPESCRIPT_LANGUAGE_SERVER_VERSION),
        )
        npm_registry = ng_settings.get("npm_registry", ts_settings.get("npm_registry"))

        # Fully-versioned subdir so a bump of any single package cannot silently reuse
        # stale companions in a shared node_modules.
        ls_dirname = f"angular-lsp-{ls_version}-{svc_version}-{ts_version}-{tsls_version}"
        install_dir = os.path.join(cls.ls_resources_dir(solidlsp_settings), ls_dirname)
        ng_executable = os.path.join(install_dir, "node_modules", ".bin", NGSERVER_BIN)
        ts_ls_executable = os.path.join(install_dir, "node_modules", ".bin", TSLS_BIN)
        if os.name == "nt":
            ng_executable += ".cmd"
            ts_ls_executable += ".cmd"

        tsdk_path = os.path.join(install_dir, "node_modules", "typescript", "lib")
        angular_plugin_path = os.path.join(install_dir, "node_modules", "@angular", "language-service")

        if not (os.path.exists(ng_executable) and os.path.exists(ts_ls_executable)):
            log.info(
                "Installing Angular LS stack: ngserver=%s, language-service=%s, typescript=%s, typescript-language-server=%s",
                ls_version,
                svc_version,
                ts_version,
                tsls_version,
            )
            deps = RuntimeDependencyCollection(
                [
                    RuntimeDependency(
                        id="typescript",
                        description="typescript (tsserver runtime, used by ngserver and the companion TS LS)",
                        command=build_npm_install_command("typescript", ts_version, npm_registry),
                        platform_id="any",
                    ),
                    RuntimeDependency(
                        id="@angular/language-service",
                        description="Angular language service tsserver plugin",
                        command=build_npm_install_command("@angular/language-service", svc_version, npm_registry),
                        platform_id="any",
                    ),
                    RuntimeDependency(
                        id="@angular/language-server",
                        description="Angular language server (ngserver binary)",
                        command=build_npm_install_command("@angular/language-server", ls_version, npm_registry),
                        platform_id="any",
                    ),
                    RuntimeDependency(
                        id="typescript-language-server",
                        description="typescript-language-server (companion LS for .ts operations)",
                        command=build_npm_install_command("typescript-language-server", tsls_version, npm_registry),
                        platform_id="any",
                    ),
                ]
            )
            deps.install(install_dir)

        for path, label in (
            (ng_executable, NGSERVER_BIN),
            (ts_ls_executable, TSLS_BIN),
            (angular_plugin_path, "@angular/language-service"),
            (os.path.join(tsdk_path, "tsserverlibrary.js"), "typescript/lib/tsserverlibrary.js"),
        ):
            if not os.path.exists(path):
                raise FileNotFoundError(f"Expected {label} at {path} after install, but it was not found.")

        return ng_executable, tsdk_path, ts_ls_executable, angular_plugin_path, install_dir

    @override
    def _iter_companion_servers(self) -> tuple[SolidLanguageServer, ...]:
        companions = super()._iter_companion_servers()
        if self._html_server is not None and self._html_server_started:
            companions += (self._html_server,)
        return companions

    def _start_html_server(self) -> None:
        """Spawn vscode-html-language-server as a tertiary companion.

        ngserver does not implement ``textDocument/documentSymbol`` (returns
        -32601 for every .html file — both plain HTML and Angular templates).
        The HTML companion provides the structural element outline the user
        expects from documentSymbol on .html files. Failure to start it is
        non-fatal: we log and fall back to returning an empty list.
        """
        try:
            html_config = self._create_companion_config(LanguageServerId.HTML)
            log.info("Creating companion VsCodeHtmlLanguageServer")
            self._html_server = VsCodeHtmlLanguageServer(
                config=html_config,
                repository_root_path=self.repository_root_path,
                solidlsp_settings=self._solidlsp_settings,
            )
            self._html_server.server.ls_id = self.ls_id
            self._html_server.set_request_timeout(getattr(self.server, "_request_timeout", None))
            log.info("Starting companion HTML server")
            self._html_server.start()
            if not self._html_server.server_ready.wait(timeout=self.HTML_SERVER_READY_TIMEOUT):
                log.warning("Companion HTML server ready timeout (%s s); proceeding anyway", self.HTML_SERVER_READY_TIMEOUT)
                self._html_server.server_ready.set()
            self._html_server_started = True
            log.info("Companion HTML server ready")
        except Exception:
            # Same spawn-then-initialize leak as the TS companion, and worse here: this failure is
            # swallowed, so an orphaned process would never be surfaced by a propagating exception.
            log.exception("Error starting companion HTML server; .html documentSymbol will return []")
            self._stop_html_server()
        except BaseException:
            self._stop_html_server()
            raise

    def _stop_html_server(self) -> None:
        if self._html_server is not None:
            try:
                log.info("Stopping companion HTML server")
                self._html_server.stop()
            except Exception as e:
                log.warning(f"Error stopping companion HTML server: {e}")
            finally:
                self._html_server = None
                self._html_server_started = False

    def _find_angular_core_install(self) -> str | None:
        """Walk up from ``repository_root_path`` looking for ``node_modules/@angular/core``.

        Handles monorepo layouts (Nx, yarn/pnpm workspaces) where ``node_modules`` is
        hoisted to a workspace root above the activated sub-package. Stops walking at:
        the filesystem root, a mount-point change, or a ``package.json`` that declares
        ``"workspaces"`` (the workspace root — no need to look further).

        :return: absolute path to the discovered ``@angular/core/package.json``, or None.
        """
        cur = pathlib.Path(self.repository_root_path).resolve()
        try:
            start_dev = cur.stat().st_dev
        except OSError:
            start_dev = None
        steps = 0
        for parent in [cur, *cur.parents]:
            # Stop *before* probing across a mount-point change: a different
            # st_dev typically means we've crossed a container/volume boundary
            # and node_modules over there is unrelated.
            if start_dev is not None:
                try:
                    if parent.stat().st_dev != start_dev:
                        log.debug("Stopping @angular/core probe at %s after %d step(s) (mount-point change)", parent, steps)
                        break
                except OSError:
                    break
            steps += 1
            candidate = parent / "node_modules" / "@angular" / "core" / "package.json"
            if candidate.exists():
                log.debug("Found @angular/core after %d step(s) at %s", steps, candidate)
                return str(candidate)
            workspace_pkg = parent / "package.json"
            if workspace_pkg.exists():
                try:
                    with open(workspace_pkg, encoding="utf-8") as f:
                        if "workspaces" in json.load(f):
                            log.debug("Stopping @angular/core probe at workspace root %s after %d step(s)", parent, steps)
                            break
                except (OSError, ValueError) as e:
                    log.debug("Could not parse %s as JSON dict (%s); ignoring as workspace marker", workspace_pkg, e)
        else:
            log.debug("@angular/core probe walked %d ancestor(s) without finding an install or a workspace root", steps)
        return None

    def _check_angular_core_in_project(self) -> None:
        """Warn loudly if the project does not appear to have @angular/core installed."""
        found = self._find_angular_core_install()
        if found is None:
            log.warning(
                "Angular language server activated but @angular/core was not found in any "
                "node_modules from %s upward. ngserver will report files as 'not in an "
                "Angular project' and template-aware features will be disabled. Run "
                "`npm install` in the workspace root to enable Angular features.",
                self.repository_root_path,
            )
        else:
            log.debug("Found @angular/core at %s", found)

    def _create_base_initialize_params(self) -> dict:
        params: dict = {
            "locale": "en",
            "capabilities": {
                "textDocument": {
                    "synchronization": {"didSave": True, "dynamicRegistration": True},
                    "completion": {"dynamicRegistration": True, "completionItem": {"snippetSupport": True}},
                    "definition": {"dynamicRegistration": True},
                    "references": {"dynamicRegistration": True},
                    "documentSymbol": {
                        "dynamicRegistration": True,
                        "hierarchicalDocumentSymbolSupport": True,
                        "symbolKind": {"valueSet": list(range(1, 27))},
                    },
                    "hover": {"dynamicRegistration": True, "contentFormat": ["markdown", "plaintext"]},
                    "rename": {"dynamicRegistration": True, "prepareSupport": True},
                },
                "workspace": {
                    "workspaceFolders": True,
                    "didChangeConfiguration": {"dynamicRegistration": True},
                    "symbol": {"dynamicRegistration": True},
                },
            },
            "initializationOptions": {
                "ngProbeLocations": [os.path.join(self._install_dir, "node_modules")],
                "tsProbeLocations": [os.path.join(self._install_dir, "node_modules")],
                "forceStrictTemplates": False,
            },
        }
        return params

    @override
    def _start_server(self) -> None:
        self._check_angular_core_in_project()
        # Start the companion TS server first so .ts operations are immediately available.
        # Unlike for the HTML companion, a failure is fatal: a missing HTML companion costs the outline of
        # templates, whereas .ts is most of an Angular project and ngserver's answers for it are incomplete,
        # which would be indistinguishable from "nothing found".
        self._start_typescript_server()
        # Start the HTML companion so .html documentSymbol works on first call.
        self._start_html_server()

        def do_nothing(_params: dict) -> None:
            return

        def window_log_message(msg: dict) -> None:
            log.info(f"LSP: window/logMessage: {msg}")

        def angular_project_loading_finish(_params: dict) -> None:
            log.info("Angular project loading finished")
            self.server_ready.set()

        # Standard LSP boilerplate
        self.server.on_notification("window/logMessage", window_log_message)
        self.server.on_notification("textDocument/publishDiagnostics", do_nothing)
        self.server.on_notification("$/progress", do_nothing)
        self.server.on_request("client/registerCapability", lambda _params: None)
        self.server.on_request("workspace/configuration", lambda _params: [{}])

        # Angular-specific notifications (custom protocol from ngserver)
        self.server.on_notification("angular/projectLoadingStart", do_nothing)
        self.server.on_notification("angular/projectLoadingFinish", angular_project_loading_finish)
        self.server.on_notification("angular/projectLanguageService", do_nothing)

        # Companions are already running. If anything below fails, our caller never
        # received an initialised handle and therefore can't invoke stop() — so we
        # tear down both companions and any partially-started ngserver process here
        # to avoid leaking Node processes.
        try:
            log.info("Starting Angular language server (ngserver)")
            self.server.start()
            init_params = self._create_initialize_params()
            init_response = self.server.send.initialize(init_params)
            log.debug("Angular LS initialize response: %s", init_response)
            self.server.notify.initialized({})
            self._warm_up_project()
            self._activate_additional_workspaces()
        except BaseException:
            self._stop_typescript_server()
            self._stop_html_server()
            try:
                self.server.stop()
            except Exception as e:
                log.warning("Error stopping ngserver during startup-failure cleanup: %s", e)
            raise

    def _warm_up_project(self) -> None:
        """
        Resolve the Angular project before the first query.

        ngserver does not load the project on `initialized` — it loads it lazily, on the first document
        open. Without this, `projectLoadingFinish` arrives only when a real query happens (on one real
        app: never sooner than 71s after startup, median ~8 minutes), so the *first* symbol query runs
        against an unresolved project and cross-file references come back silently incomplete. Opening
        one .ts file up front triggers the load, which is what makes the wait below meaningful.
        """
        seed = self._find_representative_source_file(self.repository_root_path)
        if seed is None:
            log.info("No TypeScript project to warm ngserver up with; skipping the project load wait")
            self.server_ready.set()
            return

        log.info("Opening %s to trigger the ngserver project load", seed)
        try:
            with self.open_file(os.path.relpath(seed, self.repository_root_path)):
                if not self.server_ready.wait(timeout=self.NG_SERVER_READY_TIMEOUT):
                    log.info("Timeout waiting for ngserver project load; proceeding anyway")
                    self.server_ready.set()
        except SolidLSPException as e:
            # A terminated ngserver is not a warm-up problem: swallowing it would report a
            # successful startup and surface the failure from whatever ran next instead.
            if e.is_language_server_terminated():
                raise
            log.warning("ngserver warm-up via %s failed (%s); proceeding anyway", seed, e)
            self.server_ready.set()
        except Exception as e:
            # The warm-up is an optimisation; a seed file we cannot read is no reason to fail startup.
            log.warning("ngserver warm-up via %s failed (%s); proceeding anyway", seed, e)
            self.server_ready.set()

    @override
    def _find_representative_source_file(self, directory: str) -> str | None:
        """The cheapest .ts file that makes ngserver resolve the project: prefer a component, else any.

        Returns None if the directory contains no ``tsconfig.json``: without one ngserver never loads a
        project and so never sends ``projectLoadingFinish``, and opening a file would only burn the
        full ``NG_SERVER_READY_TIMEOUT`` on every startup (measured: 31s vs 1s when skipped).

        The ``tsconfig.json`` may sit anywhere in the tree, not necessarily next to the chosen seed —
        deliberately looser than the TypeScript sibling, which picks a file adjacent to the tsconfig:
        ngserver resolves the owning project from the file itself, and in a monorepo the seed and the
        tsconfig that covers it routinely live in different directories.
        """
        component: str | None = None
        fallback: str | None = None
        has_tsconfig = False
        scanned_dirs = 0
        for dirpath, dirnames, filenames in os.walk(directory):
            # prune in place so a big node_modules is never descended into; sort so the seed is the
            # same file on every machine rather than whatever the filesystem happened to list first
            dirnames[:] = sorted(d for d in dirnames if not self.is_ignored_dirname(d))
            has_tsconfig = has_tsconfig or "tsconfig.json" in filenames
            for name in sorted(filenames):
                if not name.endswith(".ts") or name.endswith((".d.ts", ".spec.ts")):
                    continue
                path = os.path.join(dirpath, name)
                if name.endswith(".component.ts"):
                    if component is None:
                        component = path
                elif fallback is None:
                    fallback = path
            if has_tsconfig and component is not None:
                return component
            scanned_dirs += 1
            # ponytail: fixed budget rather than a cleverer search. A repo with no .component.ts
            # anywhere (a plain-TS workspace folder) would otherwise walk its whole source tree just
            # to confirm the preference cannot be satisfied; once a fallback exists, that walk buys
            # nothing after a point. Raise it if a real project's components turn out to sit deeper.
            if has_tsconfig and fallback is not None and scanned_dirs >= self.MAX_SEED_SEARCH_DIRS:
                log.info("Seed search stopped after %d directories under %s; using %s", scanned_dirs, directory, fallback)
                return fallback
        return (component or fallback) if has_tsconfig else None

    @override
    def _signal_expect_indexing(self) -> None:
        # `_activate_additional_workspaces` is about to didOpen a file from an extra folder, which is
        # what makes ngserver load that folder's project. Clear the flag the load will re-raise.
        self.server_ready.clear()

    @override
    def _wait_for_additional_workspace_indexing(self) -> None:
        # Without this the base class returns from `start()` as soon as the didOpens are sent, and the
        # first query races ngserver's project load — the very bug the startup warm-up fixed.
        if self.server_ready.wait(timeout=self.NG_SERVER_READY_TIMEOUT):
            log.info("Additional workspace project load finished")
        else:
            log.info("Timeout waiting for additional workspace project load; proceeding anyway")
            self.server_ready.set()

    @override
    def stop(self, shutdown_timeout: float = 5.0) -> None:
        self._stop_html_server()
        super().stop(shutdown_timeout)

    @override
    def _get_wait_time_for_cross_file_referencing(self) -> float:
        return 5.0

    # ---------------------------------------------------------------------
    # Request routing — see module docstring for rationale per (op, ext) pair.
    # ---------------------------------------------------------------------

    @override
    def _request_raw_document_symbols(
        self, relative_file_path: str, file_data: LSPFileBuffer | None
    ) -> list[SymbolInformation] | list[DocumentSymbol] | None:
        # ngserver returns -32601 for textDocument/documentSymbol on every .html file.
        # Route to the HTML companion which gives the structural element tree
        # (works on both plain HTML like index.html and Angular templates).
        if self._is_html_template_file(relative_file_path):
            if self._html_server is not None and self._html_server_started:
                with self._synced_companion_context(
                    self._html_server, relative_file_path, extra_dirty_buffer=(relative_file_path, file_data)
                ) as comp_fb:
                    return self._html_server._request_raw_document_symbols(relative_file_path, file_data=comp_fb)
            log.debug("HTML companion unavailable for %s; returning None", relative_file_path)
            return None
        return super()._request_raw_document_symbols(relative_file_path, file_data)

    @override
    def request_references_with_status(self, relative_file_path: str, line: int, column: int) -> ReferenceLocationsResult:
        """For .ts symbols, the union of ngserver's and the TS companion's references, with completeness metadata.

        Neither is complete on its own. ngserver aggregates the template usages the companion
        cannot see (which is why it stays the primary), but it answers from the project owning
        the queried file alone: usages living in another project — a folder from
        ``additional_workspace_folders``, or a second ``tsconfig.json`` in a monorepo — are
        absent from its answer and present in the companion's. Both were verified on the
        ``cross_package_lib`` fixture.
        """
        primary_result = super().request_references_with_status(relative_file_path, line, column)
        references = list(primary_result.locations)
        if self._ts_server is None or not TypeScriptLanguageServer.is_typescript_file(relative_file_path):
            return primary_result

        try:
            with self._synced_companion_context(self._ts_server, relative_file_path):
                companion_result = self._ts_server.request_references_with_status(relative_file_path, line, column)
        except SolidLSPException as e:
            # Termination must propagate so tools_base can restart the LS and retry (as in ls.py).
            if e.is_language_server_terminated():
                raise
            log.warning("Companion TS server failed on references for %s (%s); using ngserver's answer alone", relative_file_path, e)
            return self._merge_reference_results(
                [primary_result],
                references,
                extra_partial_reasons=[f"Companion TS server failed on references for {relative_file_path} ({e}); using ngserver alone."],
            )
        except Exception as e:
            # ngserver's answer is already in hand and is the primary one; a companion failure
            # degrades cross-project coverage but must not turn a usable result into an error.
            log.warning("Companion TS server failed on references for %s (%s); using ngserver's answer alone", relative_file_path, e)
            return self._merge_reference_results(
                [primary_result],
                references,
                extra_partial_reasons=[f"Companion TS server failed on references for {relative_file_path} ({e}); using ngserver alone."],
            )

        references = self._deduplicate_reference_locations(references, companion_result.locations)
        return self._merge_reference_results([primary_result, companion_result], references)
