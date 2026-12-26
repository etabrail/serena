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
from typing import Any

from overrides import override

from solidlsp.language_servers.npm import NpmInstallation, NpmPackage
from solidlsp.language_servers.typescript_companion import (
    CompanionTypeScriptServer,
    LanguageServerWithTypeScriptCompanion,
)
from solidlsp.language_servers.typescript_language_server import TypeScriptLanguageServer
from solidlsp.ls import (
    ReferenceLocationsResult,
)
from solidlsp.ls_config import LanguageServerConfig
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

    _REQUIRED_SERVER_CAPABILITIES = ("documentSymbolProvider", "definitionProvider")

    _COMPONENT_FILE_SUFFIX = ".astro"
    _IGNORED_DIRNAMES = (*LanguageServerWithTypeScriptCompanion._IGNORED_DIRNAMES, ".astro")

    _COMMAND_NAME = "astro-ls"
    _TS_PLUGIN_NAME = "@astrojs/ts-plugin"
    _TS_PLUGIN_LANGUAGE_ID = "astro"
    _TS_SERVER_CLASS = AstroTypeScriptServer

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings) -> None:
        super().__init__(config, repository_root_path, "astro", solidlsp_settings)

    @override
    def _create_npm_installation(self) -> NpmInstallation:
        version = self._custom_settings.get("astro_language_server_version", "2.17.0")
        plugin_version = self._custom_settings.get("astro_ts_plugin_version", "1.10.10")
        ts_version = self._get_setting_or_typescript_setting("typescript_version", "5.9.3")
        ts_ls_version = self._get_setting_or_typescript_setting("typescript_language_server_version", "5.1.3")
        return NpmInstallation(
            os.path.join(self._ls_resources_dir, f"astro-lsp-{version}"),
            [
                NpmPackage("@astrojs/language-server", version),
                NpmPackage(self._TS_PLUGIN_NAME, plugin_version),
                NpmPackage("typescript", ts_version),
                NpmPackage("typescript-language-server", ts_ls_version),
            ],
            registry=self._get_setting_or_typescript_setting("npm_registry"),
            version_marker=f"{version}_{ts_version}_{ts_ls_version}_{plugin_version}",
        )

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

    @override
    def _prepare_launch(self) -> None:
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

        self.server.on_request("window/workDoneProgress/create", work_done_progress_create)
        self.server.on_request("workspace/applyEdit", workspace_apply_edit_handler)
        self.server.on_request("workspace/configuration", configuration_handler)
        self.server.on_request("workspace/diagnostic/refresh", do_nothing)
        self.server.on_request("workspace/inlayHint/refresh", do_nothing)
        self.server.on_request("workspace/semanticTokens/refresh", do_nothing)

    @override
    def _complete_startup(self) -> None:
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
