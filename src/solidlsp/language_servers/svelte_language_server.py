"""
Provides Svelte-specific instantiation of the LanguageServer class using
``svelte-language-server`` from Svelte Language Tools.
"""
# SPDX-License-Identifier: MIT

from __future__ import annotations

import logging
import os
import pathlib
from typing import Any, cast

from overrides import override

from solidlsp import ls_types
from solidlsp.language_servers.npm import NpmInstallation, NpmPackage
from solidlsp.language_servers.typescript_companion import (
    CompanionTypeScriptServer,
    LanguageServerWithTypeScriptCompanion,
)
from solidlsp.language_servers.typescript_language_server import TypeScriptLanguageServer
from solidlsp.ls import (
    LSPFileBuffer,
    ReferenceLocationsResult,
)
from solidlsp.ls_config import LanguageServerConfig
from solidlsp.settings import SolidLSPSettings

log = logging.getLogger(__name__)


class SvelteTypeScriptServer(CompanionTypeScriptServer):
    """
    Companion TypeScript server for Svelte projects.
    It raises an error if it is not ready in time, because a partially indexed program would silently degrade
    cross-file renames and references.
    """

    INDEXING_PROGRESS_TIMEOUT = 120.0
    SERVER_READY_TIMEOUT = 30.0

    @override
    def _handle_server_ready_timeout(self, timeout: float) -> None:
        raise TimeoutError(f"Svelte companion TypeScript server did not become ready within {timeout:.0f}s")

    @override
    def _handle_project_indexing_timeout(self, timeout: float) -> None:
        raise TimeoutError(
            f"Svelte companion TypeScript server project indexing did not complete within {timeout:.0f}s ({self.describe_indexing_state()})"
        )


class SvelteLanguageServer(LanguageServerWithTypeScriptCompanion):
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

    _REQUIRED_SERVER_CAPABILITIES = ("documentSymbolProvider", "definitionProvider")

    _COMPONENT_FILE_SUFFIX = ".svelte"
    _IGNORED_DIRNAMES = (*LanguageServerWithTypeScriptCompanion._IGNORED_DIRNAMES, ".svelte-kit")

    _COMMAND_NAME = "svelteserver"
    _TS_PLUGIN_NAME = "typescript-svelte-plugin"
    _TS_PLUGIN_LANGUAGE_ID = "svelte"
    _TS_SERVER_CLASS = SvelteTypeScriptServer

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings):
        super().__init__(config, repository_root_path, "svelte", solidlsp_settings)
        self._lsp_configuration: dict[str, Any] = {}

    @override
    def _create_npm_installation(self) -> NpmInstallation:
        version = self._custom_settings.get("svelte_language_server_version", "0.18.0")
        plugin_version = self._custom_settings.get("typescript_svelte_plugin_version", "0.3.52")
        ts_version = self._get_setting_or_typescript_setting("typescript_version", "6.0.3")
        ts_ls_version = self._get_setting_or_typescript_setting("typescript_language_server_version", "5.1.3")
        return NpmInstallation(
            os.path.join(self._ls_resources_dir, f"svelte-lsp-{version}"),
            [
                NpmPackage("svelte-language-server", version),
                NpmPackage("typescript", ts_version),
                NpmPackage("typescript-language-server", ts_ls_version),
                NpmPackage(self._TS_PLUGIN_NAME, plugin_version),
            ],
            registry=self._get_setting_or_typescript_setting("npm_registry"),
            version_marker=f"{version}_{ts_version}_{ts_ls_version}_{plugin_version}",
        )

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
            if fb is None or not TypeScriptLanguageServer.is_typescript_file(uri):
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

    @override
    def _prepare_launch(self) -> None:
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

        self.server.on_request("window/workDoneProgress/create", work_done_progress_create)
        self.server.on_request("workspace/applyEdit", workspace_apply_edit_handler)
        self.server.on_request("workspace/configuration", configuration_handler)
        self.server.on_request("workspace/diagnostic/refresh", do_nothing)
        # `inlayHint` is singular per the LSP spec; the previous `inlayHints`
        # spelling matched no real request and was therefore never invoked.
        self.server.on_request("workspace/inlayHint/refresh", do_nothing)
        self.server.on_request("workspace/semanticTokens/refresh", do_nothing)
        self._wrap_notify_send_for_ts_js_mirror()

    @override
    def _complete_startup(self) -> None:
        self._start_typescript_server_with_component_files()

    @override
    def can_open_in_ls(self, buffer: LSPFileBuffer) -> bool:
        """Keep TS/JS documents on the companion server to preserve Svelte import diagnostics."""
        return not TypeScriptLanguageServer.is_typescript_file(buffer.uri)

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

        if TypeScriptLanguageServer.is_typescript_file(relative_file_path):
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
        if relative_file_path.lower().endswith(self._COMPONENT_FILE_SUFFIX):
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

    def _mirror_ts_js_change_to_svelte(self, file_buffer: LSPFileBuffer) -> None:
        """Notify svelteserver of in-memory TS/JS buffer mutations when the file is not opened on svelteserver."""
        if not file_buffer.is_open_in_ls and TypeScriptLanguageServer.is_typescript_file(file_buffer.uri):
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
