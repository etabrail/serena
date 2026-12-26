"""
Provides Astro-specific instantiation of the LanguageServer class using
@astrojs/language-server with a companion TypeScript language server (@astrojs/ts-plugin).

Operates in a dual-server setup: the Astro LS handles .astro files (AST parsing,
document symbols), while a companion TypeScript LS (configured with @astrojs/ts-plugin)
handles definitions, references, document symbols, and rename for .ts/.js files and
cross-file resolution between .ts/.js and .astro files.
"""

from __future__ import annotations

import logging
import os
import shutil
from typing import Any

from overrides import override

from solidlsp.language_servers.common import (
    RuntimeDependency,
    RuntimeDependencyCollection,
    build_npm_install_command,
)
from solidlsp.language_servers.typescript_companion import (
    CompanionTypeScriptServer,
    LanguageServerWithTypeScriptCompanion,
    TypeScriptPlugin,
)
from solidlsp.language_servers.typescript_language_server import TypeScriptLanguageServer
from solidlsp.ls import (
    LanguageServerDependencyProvider,
    LanguageServerDependencyProviderSinglePath,
    ReferenceLocationsResult,
)
from solidlsp.ls_config import LanguageServerConfig, LanguageServerId
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.settings import SolidLSPSettings

log = logging.getLogger(__name__)


class AstroTypeScriptServer(CompanionTypeScriptServer):
    """
    Companion TypeScript server for Astro projects.
    """

    INDEXING_PROGRESS_TIMEOUT = 120.0
    SERVER_READY_TIMEOUT = 30.0


class AstroLanguageServer(LanguageServerWithTypeScriptCompanion):
    """
    Astro language server using @astrojs/language-server with companion TypeScript LS.
    """

    _COMPONENT_FILE_SUFFIX = ".astro"
    _IGNORED_DIRNAMES = (*LanguageServerWithTypeScriptCompanion._IGNORED_DIRNAMES, ".astro")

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
            if shutil.which("node") is None:
                raise SolidLSPException("node is not installed or isn't in PATH. Please install NodeJS and try again.")
            if shutil.which("npm") is None:
                raise SolidLSPException("npm is not installed or isn't in PATH. Please install npm and try again.")

            package_version = self._custom_settings.get("astro_language_server_version", "2.17.0")
            typescript_version = self._custom_settings.get("typescript_version", self._ts_settings.get("typescript_version", "5.9.3"))
            typescript_language_server_version = self._custom_settings.get(
                "typescript_language_server_version",
                self._ts_settings.get("typescript_language_server_version", "5.1.3"),
            )
            astro_ts_plugin_version = self._custom_settings.get("astro_ts_plugin_version", "1.10.10")
            npm_registry = self._custom_settings.get("npm_registry", self._ts_settings.get("npm_registry"))

            install_dir = os.path.join(self._ls_resources_dir, f"astro-lsp-{package_version}")
            executable_path = os.path.join(install_dir, "node_modules", ".bin", "astro-ls")
            ts_ls_executable = os.path.join(install_dir, "node_modules", ".bin", "typescript-language-server")
            if os.name == "nt":
                executable_path += ".cmd"
                ts_ls_executable += ".cmd"

            version_file = os.path.join(install_dir, ".installed_version")
            expected_version = f"{package_version}_{typescript_version}_{typescript_language_server_version}_{astro_ts_plugin_version}"
            needs_install = not os.path.exists(executable_path) or not os.path.exists(ts_ls_executable)
            if not needs_install:
                if os.path.exists(version_file):
                    with open(version_file) as fv:
                        if fv.read().strip() != expected_version:
                            needs_install = True
                else:
                    needs_install = True

            if needs_install:
                log.info(
                    "Installing @astrojs/language-server@%s + @astrojs/ts-plugin@%s + typescript@%s + typescript-language-server@%s ...",
                    package_version,
                    astro_ts_plugin_version,
                    typescript_version,
                    typescript_language_server_version,
                )
                runtime_deps = [
                    RuntimeDependency(
                        id="@astrojs/language-server",
                        description="Astro language server",
                        command=build_npm_install_command("@astrojs/language-server", package_version, npm_registry),
                        platform_id="any",
                    ),
                    RuntimeDependency(
                        id="@astrojs/ts-plugin",
                        description="Astro TypeScript plugin for cross-file code intelligence",
                        command=build_npm_install_command("@astrojs/ts-plugin", astro_ts_plugin_version, npm_registry),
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
                ]
                RuntimeDependencyCollection(runtime_deps).install(install_dir)
                with open(version_file, "w") as fv:
                    fv.write(expected_version)

            if not os.path.exists(executable_path):
                raise FileNotFoundError(
                    f"executable not found at {executable_path}; "
                    f"npm install of @astrojs/language-server@{package_version} did not produce the expected binary."
                )
            return executable_path

        def _create_launch_command(self, core_path: str) -> list[str]:
            return [core_path, "--stdio"]

    @override
    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        ts_settings = self._solidlsp_settings.get_ls_specific_settings(LanguageServerId.TYPESCRIPT)
        return self.DependencyProvider(self._custom_settings, self._ls_resources_dir, ts_settings)

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings) -> None:
        super().__init__(
            config,
            repository_root_path,
            None,
            "astro",
            solidlsp_settings,
        )
        self.tsdk_path = self._get_tsdk_path()

    @override
    def _create_typescript_server(self, config: LanguageServerConfig) -> AstroTypeScriptServer:
        return AstroTypeScriptServer(
            config,
            self.repository_root_path,
            self._solidlsp_settings,
            source_fn_matcher=self.get_source_fn_matcher(),
            plugin=TypeScriptPlugin("@astrojs/ts-plugin", self._get_astro_ts_plugin_path(), "astro"),
            tsdk_path=self.tsdk_path,
            ts_ls_executable_path=self._get_ts_ls_executable(),
        )

    def _get_install_dir(self) -> str:
        version = self._custom_settings.get("astro_language_server_version", "2.17.0")
        return os.path.join(self._ls_resources_dir, f"astro-lsp-{version}")

    def _get_tsdk_path(self) -> str:
        tsdk_candidate = os.path.join(self._get_install_dir(), "node_modules", "typescript", "lib")
        if not os.path.isdir(tsdk_candidate):
            raise FileNotFoundError(
                f"TypeScript SDK not found at expected path: {tsdk_candidate}. Installation via DependencyProvider failed or version mismatch."
            )
        return tsdk_candidate

    def _get_ts_ls_executable(self) -> str:
        path = os.path.join(self._get_install_dir(), "node_modules", ".bin", "typescript-language-server")
        if os.name == "nt":
            path += ".cmd"
        return path

    def _get_astro_ts_plugin_path(self) -> str:
        return os.path.join(self._get_install_dir(), "node_modules", "@astrojs", "ts-plugin")

    def _create_base_initialize_params(self) -> dict:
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
                "typescript": {
                    "tsdk": self.tsdk_path,
                },
            },
        }
        return initialize_params

    def _start_server(self) -> None:
        def window_log_message(msg: dict) -> None:
            log.info("LSP: window/logMessage: %s", msg)

        def register_capability_handler(params: dict) -> None:
            if "registrations" not in params:
                raise SolidLSPException(f"Expected registrations in client/registerCapability params: {params}")

        def configuration_handler(params: dict) -> list:
            items = params.get("items", [])
            results = []
            for item in items:
                section = item.get("section", "") if isinstance(item, dict) else ""
                if section.endswith(".customData"):
                    results.append([])
                else:
                    results.append({})
            return results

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
        self.server.on_request("workspace/inlayHint/refresh", do_nothing)
        self.server.on_request("workspace/semanticTokens/refresh", do_nothing)
        self.server.start()

        init_params = self._create_initialize_params()
        init_response = self.server.send.initialize(init_params)

        if "documentSymbolProvider" not in init_response.get("capabilities", {}):
            raise SolidLSPException("Astro LSP did not advertise documentSymbolProvider")
        if "definitionProvider" not in init_response.get("capabilities", {}):
            raise SolidLSPException("Astro LSP did not advertise definitionProvider")

        self.server.notify.initialized({})
        self._start_typescript_server_with_component_files()

    @override
    def request_references_with_status(self, relative_file_path: str, line: int, column: int) -> ReferenceLocationsResult:
        primary_result = super().request_references_with_status(relative_file_path, line, column)
        symbol_refs = list(primary_result.locations)
        results: list[ReferenceLocationsResult] = [primary_result]
        partial_reasons: list[str] = []

        if TypeScriptLanguageServer.is_typescript_file(relative_file_path):
            if self._ts_server is not None:
                with self._synced_companion_context(self._ts_server, relative_file_path):
                    ts_result = self._ts_server.request_references_with_status(relative_file_path, line, column)
                results.append(ts_result)
                symbol_refs = self._deduplicate_reference_locations(symbol_refs, ts_result.locations)
            else:
                partial_reasons.append(
                    f"Companion TypeScript server is unavailable for {relative_file_path}; Astro cross-file references may be incomplete."
                )
        elif relative_file_path.lower().endswith(self._COMPONENT_FILE_SUFFIX):
            if self._ts_server is not None:
                try:
                    with self._synced_companion_context(self._ts_server, relative_file_path):
                        ts_result = self._ts_server.request_references_with_status(relative_file_path, line, column)
                    results.append(ts_result)
                    symbol_refs = self._deduplicate_reference_locations(symbol_refs, ts_result.locations)
                except Exception as exc:
                    log.debug("Companion TS references failed for %s: %s", relative_file_path, exc)
                    partial_reasons.append(f"Companion TS references failed for {relative_file_path}: {exc}")
            else:
                partial_reasons.append(
                    f"Companion TypeScript server is unavailable for {relative_file_path}; TypeScript references to Astro component may be incomplete."
                )

        return self._merge_reference_results(results, symbol_refs, extra_partial_reasons=partial_reasons)
