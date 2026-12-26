"""
Vue Language Server implementation using @vue/language-server (Volar) with companion TypeScript LS.
Operates in hybrid mode: Vue LS handles .vue files, TypeScript LS handles .ts/.js files.
"""
# SPDX-License-Identifier: MIT

import logging
import os
import shutil
import threading
from collections.abc import Sequence
from pathlib import Path
from time import sleep
from typing import Any, cast
from urllib.parse import urlparse

from overrides import override

from solidlsp import ls_types
from solidlsp.language_servers.common import RuntimeDependency, RuntimeDependencyCollection, build_npm_install_command
from solidlsp.language_servers.typescript_language_server import (
    TypeScriptLanguageServer,
    prefer_non_node_modules_definition,
)
from solidlsp.ls import (
    CallHierarchyEdge,
    CodeActionItem,
    DefinitionLocationsResult,
    DocumentDiagnosticsResult,
    ImplementationLocationsResult,
    LanguageServerDependencyProvider,
    LSPFileBuffer,
    ReferenceLocationsResult,
    SolidLanguageServer,
)
from solidlsp.ls_config import FilenameMatcher, LanguageServerConfig, LanguageServerId
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.ls_types import Location
from solidlsp.ls_utils import PathUtils
from solidlsp.lsp_protocol_handler import lsp_types
from solidlsp.lsp_protocol_handler.lsp_types import CallHierarchyItem, DocumentSymbol, ExecuteCommandParams, SymbolInformation
from solidlsp.lsp_protocol_handler.server import ProcessLaunchInfo
from solidlsp.navigation import DroppedReferenceLocation, ReferenceCoverage
from solidlsp.settings import SolidLSPSettings

log = logging.getLogger(__name__)


class VueTypeScriptServer(TypeScriptLanguageServer):
    """TypeScript LS configured with @vue/typescript-plugin for Vue file support."""

    def get_source_fn_matcher(self) -> FilenameMatcher:
        # must override with Vue-specific matcher to ensure .vue files are included (as they can be discovered via references,
        # for instance; otherwise, we may find references in .vue files but then filter the results out, because .vue files are ignored.)
        return LanguageServerId.VUE.get_source_fn_matcher()

    class DependencyProvider(TypeScriptLanguageServer.DependencyProvider):
        """Dependency provider that returns a pre-resolved executable path.

        The Vue LS install (run by ``VueLanguageServer._setup_runtime_dependencies``)
        already locates the ``typescript-language-server`` binary alongside the Vue
        language server, so the companion does not need to perform another install
        lookup — it just returns the path it was constructed with.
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

    @override
    def _get_language_id_for_file(self, relative_file_path: str) -> str:
        """Return the correct language ID for files.

        Vue files must be opened with language ID "vue" for the @vue/typescript-plugin
        to process them correctly. The plugin is configured with "languages": ["vue"]
        in the initialization options.
        """
        ext = os.path.splitext(relative_file_path)[1].lower()
        if ext == ".vue":
            return "vue"
        elif ext == ".tsx":
            return "typescriptreact"
        elif ext == ".jsx":
            return "javascriptreact"
        elif ext in (".ts", ".mts", ".cts"):
            return "typescript"
        elif ext in (".js", ".mjs", ".cjs"):
            return "javascript"
        else:
            return "typescript"

    def __init__(
        self,
        config: LanguageServerConfig,
        repository_root_path: str,
        solidlsp_settings: SolidLSPSettings,
        vue_plugin_path: str,
        tsdk_path: str,
        ts_ls_executable_path: str,
    ):
        self._vue_plugin_path = vue_plugin_path
        self._custom_tsdk_path = tsdk_path
        # Stored as instance state so the override survives across concurrent
        # constructions of multiple VueLanguageServer instances. The class
        # attribute pattern this replaces was racy: two parallel constructors
        # could see each other's value in the brief window between assignment
        # and reset.
        self._explicit_ts_ls_executable = ts_ls_executable_path
        super().__init__(config, repository_root_path, solidlsp_settings)

    @override
    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return self.DependencyProvider(
            self._custom_settings,
            self._ls_resources_dir,
            self._explicit_ts_ls_executable,
        )

    @override
    def _get_pinned_tsdk_path(self) -> str:
        return self._custom_tsdk_path

    @override
    def _create_base_initialize_params(self) -> dict:
        params = super()._create_base_initialize_params()

        params["initializationOptions"] = {
            "plugins": [
                {
                    "name": "@vue/typescript-plugin",
                    "location": self._vue_plugin_path,
                    "languages": ["vue"],
                }
            ],
            "tsserver": {
                "path": self._custom_tsdk_path,
            },
        }

        if "workspace" in params["capabilities"]:
            params["capabilities"]["workspace"]["executeCommand"] = {"dynamicRegistration": True}

        return params

    @override
    def _start_server(self) -> None:
        def workspace_configuration_handler(params: dict) -> list:
            items = params.get("items", [])
            return [{} for _ in items]

        self.server.on_request("workspace/configuration", workspace_configuration_handler)
        super()._start_server()


class VueLanguageServer(SolidLanguageServer):
    """
    Language server for Vue Single File Components using @vue/language-server (Volar) with companion TypeScript LS.

    You can pass the following entries in ls_specific_settings["vue"]:
        - vue_language_server_version: Version of @vue/language-server to install (default: "3.1.5")

    Note: TypeScript versions are configured via ls_specific_settings["typescript"]:
        - typescript_version: Version of TypeScript to install (default: "5.9.3")
        - typescript_language_server_version: Version of typescript-language-server to install (default: "5.1.3")
    """

    TS_SERVER_READY_TIMEOUT = 5.0
    VUE_SERVER_READY_TIMEOUT = 3.0

    @classmethod
    def supports_implementation_request(cls) -> bool:
        return True

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings):
        vue_lsp_executable_path, self.tsdk_path, self._ts_ls_cmd = self._setup_runtime_dependencies(config, solidlsp_settings)
        self._vue_ls_dir = os.path.join(self.ls_resources_dir(solidlsp_settings), "vue-lsp")
        super().__init__(
            config,
            repository_root_path,
            ProcessLaunchInfo(cmd=vue_lsp_executable_path, cwd=repository_root_path),
            "vue",
            solidlsp_settings,
            cache_version_raw_document_symbols=2,
        )
        self.server_ready = threading.Event()
        self.initialize_searcher_command_available = threading.Event()
        self._ts_server: VueTypeScriptServer | None = None
        self._ts_server_started = False
        self._vue_files_indexed = False
        self._indexed_vue_file_uris: list[str] = []
        self._ls_operational_ready_event = threading.Event()
        self._ls_operational_lock = threading.Lock()
        self._ls_operational_thread: threading.Thread | None = None
        self._stopping_event = threading.Event()

    def _warm_up_ls_operational_state(self) -> None:
        """Warm up the Vue language server operational state asynchronously."""
        # execute the operational warm-up
        try:
            self._ensure_ls_operational()
        except SolidLSPException:
            if not self.server_started:
                log.debug("Skipping Vue language server operational warm-up because the server is stopping")
                return
            log.exception("Error while warming up Vue language server operational state")
        except Exception:
            log.exception("Error while warming up Vue language server operational state")

    def _ensure_ls_operational(self) -> None:
        # short-circuit completed warm-up
        if self._ls_operational_ready_event.is_set():
            return

        # serialize the warm-up sequence
        with self._ls_operational_lock:
            # short-circuit repeated callers after waiting for the lock
            if self._ls_operational_ready_event.is_set():
                return

            # validate server availability
            stopping = getattr(self, "_stopping_event", None)
            if not self.server_started or (stopping is not None and stopping.is_set()):
                raise SolidLSPException("Language Server not started")

            # wait for cross-file reference readiness (interruptible by stop())
            if not self._has_waited_for_cross_file_references:
                wait_time = self._get_wait_time_for_cross_file_referencing()
                if stopping is not None:
                    if stopping.wait(timeout=wait_time):
                        raise SolidLSPException("Language Server not started")
                else:
                    sleep(wait_time)
                self._has_waited_for_cross_file_references = True

            if not self.server_started or (stopping is not None and stopping.is_set()):
                raise SolidLSPException("Language Server not started")

            # index Vue files on the companion TypeScript server
            self._ensure_vue_files_indexed_on_ts_server()

            if not self.server_started or (stopping is not None and stopping.is_set()):
                raise SolidLSPException("Language Server not started")

            # publish operational readiness
            self._ls_operational_ready_event.set()

    @override
    def is_ignored_dirname(self, dirname: str) -> bool:
        return super().is_ignored_dirname(dirname) or dirname in [
            "node_modules",
            "dist",
            "build",
            "coverage",
            ".nuxt",
            ".output",
        ]

    @override
    def _get_language_id_for_file(self, relative_file_path: str) -> str:
        ext = os.path.splitext(relative_file_path)[1].lower()
        if ext == ".vue":
            return "vue"
        elif ext == ".tsx":
            return "typescriptreact"
        elif ext == ".jsx":
            return "javascriptreact"
        elif ext in (".ts", ".mts", ".cts"):
            return "typescript"
        elif ext in (".js", ".mjs", ".cjs"):
            return "javascript"
        else:
            return "vue"

    def _is_typescript_file(self, file_path: str) -> bool:
        ext = os.path.splitext(file_path)[1].lower()
        return ext in (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")

    def _find_all_vue_files(self) -> list[str]:
        vue_files = []
        repo_path = Path(self.repository_root_path)

        for vue_file in repo_path.rglob("*.vue"):
            try:
                relative_path = str(vue_file.relative_to(repo_path))
                if not relative_path.startswith(".") and not self.is_ignored_path(relative_path):
                    vue_files.append(relative_path)
            except Exception as e:
                log.debug(f"Error processing Vue file {vue_file}: {e}")

        return vue_files

    def _ensure_vue_files_indexed_on_ts_server(self) -> None:
        if self._vue_files_indexed:
            return

        assert self._ts_server is not None
        log.info("Indexing .vue files on TypeScript server for cross-file references")
        vue_files = self._find_all_vue_files()
        log.debug(f"Found {len(vue_files)} .vue files to index")

        # Prepare the TS server to track new $/progress notifications triggered
        # by the didOpen calls below. Must happen BEFORE opening files to avoid
        # a race where progress begins and ends before we start waiting.
        self._ts_server.expect_indexing()

        for vue_file in vue_files:
            try:
                _tx_lock, res_lock, _reserved_paths, _reserved_prefixes = self._ts_server._ensure_reservation_state()
                with self._ts_server.open_file(vue_file) as file_buffer:
                    with res_lock:
                        file_buffer.ref_count += 1
                        file_buffer._is_workspace_activation_buffer = True
                    self._indexed_vue_file_uris.append(file_buffer.uri)
            except Exception as e:
                log.debug(f"Failed to open {vue_file} on TS server: {e}")

        self._vue_files_indexed = True
        log.info("Vue file indexing on TypeScript server complete, waiting for TS server to finish processing")

        self._wait_for_ts_indexing_complete()

    def _wait_for_ts_indexing_complete(self) -> None:
        """Wait for the companion TypeScript server to finish processing opened Vue files.

        Uses the $/progress tracking in TypeScriptLanguageServer: after Vue files are
        opened, tsserver sends "Initializing JS/TS language features…" progress.
        We wait for all progress tokens to complete, with a timeout fallback.
        """
        assert self._ts_server is not None
        timeout = TypeScriptLanguageServer.INDEXING_PROGRESS_TIMEOUT
        if self._ts_server.wait_for_indexing(timeout=timeout):
            log.info("TypeScript server finished indexing Vue files (signaled via $/progress)")
        else:
            log.warning(f"Timeout ({timeout}s) waiting for TypeScript server to finish indexing Vue files, proceeding anyway")

    def _send_references_request(self, relative_file_path: str, line: int, column: int) -> list[lsp_types.Location] | None:
        uri = PathUtils.path_to_uri(os.path.join(self.repository_root_path, relative_file_path))
        request_params = {
            "textDocument": {"uri": uri},
            "position": {"line": line, "character": column},
            "context": {"includeDeclaration": False},
        }

        return self.server.send.references(request_params)  # type: ignore[arg-type]

    def _normalize_vue_reference_item(
        self,
        item: dict[str, Any],
        dropped: list[DroppedReferenceLocation],
    ) -> dict[str, Any] | None:
        raw_uri = str(item["uri"])
        parsed_uri = urlparse(raw_uri)
        if parsed_uri.scheme.lower() != "file":
            dropped.append(DroppedReferenceLocation(uri=raw_uri, reason="invalid_item"))
            return None
        if parsed_uri.netloc and parsed_uri.netloc.lower() != "localhost":
            if parsed_uri.netloc.lower() not in self._get_configured_unc_authorities():
                dropped.append(DroppedReferenceLocation(uri=raw_uri, reason="outside_repository"))
                return None
        try:
            abs_path = PathUtils.uri_to_path(raw_uri)
            resolved_abs = Path(abs_path).resolve()
        except Exception:
            dropped.append(DroppedReferenceLocation(uri=raw_uri, reason="invalid_item"))
            return None
        ws_status = self.PathWorkspaceStatus.from_abs_resolved_path(resolved_abs, self)
        if not ws_status.is_in_workspace_folder or ws_status.workspace_root is None:
            log.debug(f"Found reference outside repository: {abs_path}, skipping")
            dropped.append(DroppedReferenceLocation(uri=raw_uri, reason="outside_repository", path=abs_path))
            return None
        if not resolved_abs.exists():
            dropped.append(DroppedReferenceLocation(uri=raw_uri, reason="nonexistent_path", path=abs_path))
            return None

        resolved_repo_root = Path(self.repository_root_path).resolve()
        resolved_ws_root = Path(ws_status.workspace_root).resolve()
        in_repo = resolved_abs.is_relative_to(resolved_repo_root)
        if in_repo:
            rel_path = str(resolved_abs.relative_to(resolved_repo_root))
            if self.is_ignored_path(rel_path):
                log.debug(f"Ignoring reference in {rel_path}")
                dropped.append(DroppedReferenceLocation(uri=raw_uri, reason="ignored_path", path=rel_path))
                return None
        else:
            ws_rel_path = str(resolved_abs.relative_to(resolved_ws_root))
            if self.is_ignored_path(ws_rel_path, root_path=str(resolved_ws_root)):
                log.debug(f"Ignoring external reference in {ws_rel_path}")
                dropped.append(DroppedReferenceLocation(uri=raw_uri, reason="ignored_path", path=ws_rel_path))
                return None
            rel_path = PathUtils.get_relative_path(str(resolved_abs), str(resolved_repo_root)) or str(resolved_abs)

        new_item: dict[str, Any] = {}
        new_item.update(item)
        new_item["absolutePath"] = str(abs_path)
        new_item["relativePath"] = rel_path
        return new_item

    def _send_ts_references_request_with_status(self, relative_file_path: str, line: int, column: int) -> ReferenceLocationsResult:
        assert self._ts_server is not None
        self._ts_server._raise_if_crashed()

        with self._synced_companion_context(self._ts_server, relative_file_path) as comp_fb:
            uri = comp_fb.uri if comp_fb is not None else self._resolve_file_uri(relative_file_path)
            request_params = {
                "textDocument": {"uri": uri},
                "position": {"line": line, "character": column},
                "context": {"includeDeclaration": True},
            }
            response = self._ts_server.handler.send.references(request_params)  # type: ignore[arg-type]

        result: list[ls_types.Location] = []
        dropped: list[DroppedReferenceLocation] = []
        if response is not None:
            for item in response:
                if not isinstance(item, dict) or "uri" not in item:
                    dropped.append(DroppedReferenceLocation(uri=str(item), reason="invalid_item"))
                    continue
                normalized = self._normalize_vue_reference_item(cast(dict[str, Any], item), dropped)
                if normalized is not None:
                    result.append(ls_types.Location(**normalized))  # type: ignore

        return self._normalized_reference_locations(result, dropped)

    def _send_ts_references_request(self, relative_file_path: str, line: int, column: int) -> list[ls_types.Location]:
        return self._send_ts_references_request_with_status(relative_file_path, line, column).locations

    def _request_file_references_with_status(self, relative_file_path: str) -> ReferenceLocationsResult:
        self._ensure_ls_operational()

        uri = self._resolve_file_uri(relative_file_path)

        request_params = {"textDocument": {"uri": uri}}

        log.info(f"Sending volar/client/findFileReference request for {relative_file_path}")
        log.info(f"Request URI: {uri}")
        log.info(f"Request params: {request_params}")

        try:
            with self.open_file(relative_file_path):
                log.debug(f"Sending volar/client/findFileReference for {relative_file_path}")
                log.debug(f"Request params: {request_params}")

                response = self.server.send_request("volar/client/findFileReference", request_params)

                log.debug(f"Received response type: {type(response)}")

            log.info(f"Received file references response: {response}")
            log.info(f"Response type: {type(response)}")

            if response is None:
                log.debug(f"No file references found for {relative_file_path}")
                return ReferenceLocationsResult(locations=[])

            # Response should be an array of Location objects
            if not isinstance(response, list):
                log.warning(f"Unexpected response format from volar/client/findFileReference: {type(response)}")
                return ReferenceLocationsResult(
                    locations=[],
                    coverage=ReferenceCoverage(
                        status="partial",
                        reason=f"Unexpected response format from volar/client/findFileReference: {type(response).__name__}",
                    ),
                )

            ret: list[Location] = []
            dropped: list[DroppedReferenceLocation] = []
            for item in response:
                if not isinstance(item, dict) or "uri" not in item:
                    log.debug(f"Skipping invalid location item: {item}")
                    dropped.append(DroppedReferenceLocation(uri=str(item), reason="invalid_item"))
                    continue

                normalized = self._normalize_vue_reference_item(item, dropped)
                if normalized is not None:
                    ret.append(Location(**normalized))  # type: ignore

            log.debug(f"Found {len(ret)} file references for {relative_file_path}")
            return self._normalized_reference_locations(ret, dropped)

        except Exception as e:
            log.warning(f"Error requesting file references for {relative_file_path}: {e}")
            return ReferenceLocationsResult(
                locations=[],
                coverage=ReferenceCoverage(
                    status="partial",
                    reason=f"Error requesting Vue file references for {relative_file_path}: {e}",
                ),
            )

    def request_file_references(self, relative_file_path: str) -> list:
        return self._request_file_references_with_status(relative_file_path).locations

    @override
    def request_references_with_status(self, relative_file_path: str, line: int, column: int) -> ReferenceLocationsResult:
        self._ensure_ls_operational()
        ts_result = self._send_ts_references_request_with_status(relative_file_path, line=line, column=column)
        symbol_refs = list(ts_result.locations)
        results: list[ReferenceLocationsResult] = [ts_result]

        if relative_file_path.endswith(".vue"):
            log.info(f"Attempting to find file-level references for Vue component {relative_file_path}")
            file_refs_result = self._request_file_references_with_status(relative_file_path)
            results.append(file_refs_result)
            log.info(f"file_refs result: {len(file_refs_result.locations)} references found")

            seen = set()
            for ref in symbol_refs:
                loc_key = os.path.normcase(ref["absolutePath"]) if "absolutePath" in ref else ref["uri"]
                key = (loc_key, ref["range"]["start"]["line"], ref["range"]["start"]["character"])
                seen.add(key)

            for file_ref in file_refs_result.locations:
                loc_key = os.path.normcase(file_ref["absolutePath"]) if "absolutePath" in file_ref else file_ref["uri"]
                key = (loc_key, file_ref["range"]["start"]["line"], file_ref["range"]["start"]["character"])
                if key not in seen:
                    symbol_refs.append(file_ref)
                    seen.add(key)

            log.info(f"Total references for {relative_file_path}: {len(symbol_refs)} (symbol refs + file refs, deduplicated)")

        return self._merge_reference_results(results, symbol_refs)

    @override
    def request_references(self, relative_file_path: str, line: int, column: int) -> list[ls_types.Location]:
        return self.request_references_with_status(relative_file_path, line, column).locations

    @override
    def request_definition_with_status(self, relative_file_path: str, line: int, column: int) -> DefinitionLocationsResult:
        self._ensure_ls_operational()
        assert self._ts_server is not None
        with self._synced_companion_context(self._ts_server, relative_file_path):
            return self._ts_server.request_definition_with_status(relative_file_path, line, column)

    @override
    def request_definition(self, relative_file_path: str, line: int, column: int) -> list[ls_types.Location]:
        return self.request_definition_with_status(relative_file_path, line, column).locations

    @override
    def request_implementation_with_status(self, relative_file_path: str, line: int, column: int) -> ImplementationLocationsResult:
        self._ensure_ls_operational()
        assert self._ts_server is not None
        with self._synced_companion_context(self._ts_server, relative_file_path):
            return self._ts_server.request_implementation_with_status(relative_file_path, line, column)

    @override
    def request_rename_symbol_edit(self, relative_file_path: str, line: int, column: int, new_name: str) -> ls_types.WorkspaceEdit | None:
        self._ensure_ls_operational()
        assert self._ts_server is not None
        with self._synced_companion_context(self._ts_server, relative_file_path):
            return self._ts_server.request_rename_symbol_edit(relative_file_path, line, column, new_name)

    @override
    def request_text_document_diagnostics_with_status(
        self,
        relative_file_path: str,
        start_line: int = 0,
        end_line: int = -1,
        min_severity: int = 4,
    ) -> DocumentDiagnosticsResult:
        self._ensure_ls_operational()
        assert self._ts_server is not None
        with self._synced_companion_context(self._ts_server, relative_file_path):
            return self._ts_server.request_text_document_diagnostics_with_status(relative_file_path, start_line, end_line, min_severity)

    @override
    def get_published_diagnostics_generation(self, relative_file_path: str) -> int:
        if self._ts_server is not None:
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
        if self._ts_server is not None:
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
        self._ensure_ls_operational()
        if self._ts_server is not None:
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
        self._ensure_ls_operational()
        if self._ts_server is not None and self._is_typescript_file(relative_file_path):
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
    def request_code_actions(
        self,
        relative_file_path: str,
        *,
        start_line: int | None = None,
        end_line: int | None = None,
        only_kinds: Sequence[str] | None = None,
    ) -> list[CodeActionItem]:
        self._ensure_ls_operational()
        if self._ts_server is not None:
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
    def resolve_code_action(self, item: CodeActionItem, *, relative_file_path: str | None = None) -> CodeActionItem:
        self._ensure_ls_operational()
        if (
            self._ts_server is not None
            and relative_file_path is not None
            and self._ts_server.server_started
            and self._ts_server._supports_code_action_resolve()
        ):
            return self._ts_server.resolve_code_action(item, relative_file_path=relative_file_path)
        return super().resolve_code_action(item, relative_file_path=relative_file_path)

    @override
    def request_call_hierarchy_outgoing_calls(
        self, relative_file_path: str, line: int, column: int
    ) -> tuple[CallHierarchyItem | None, list[CallHierarchyEdge], bool]:
        self._ensure_ls_operational()
        if self._ts_server is not None:
            with self._synced_companion_context(self._ts_server, relative_file_path):
                return self._ts_server.request_call_hierarchy_outgoing_calls(relative_file_path, line, column)
        return super().request_call_hierarchy_outgoing_calls(relative_file_path, line, column)

    @override
    def request_call_hierarchy_incoming_calls(
        self, relative_file_path: str, line: int, column: int
    ) -> tuple[CallHierarchyItem | None, list[CallHierarchyEdge], bool]:
        self._ensure_ls_operational()
        if self._ts_server is not None:
            with self._synced_companion_context(self._ts_server, relative_file_path):
                return self._ts_server.request_call_hierarchy_incoming_calls(relative_file_path, line, column)
        return super().request_call_hierarchy_incoming_calls(relative_file_path, line, column)

    @override
    def _iter_companion_servers(self) -> tuple[SolidLanguageServer, ...]:
        if self._ts_server is not None and self._ts_server_started:
            return (self._ts_server,)
        return ()

    @classmethod
    def _setup_runtime_dependencies(cls, config: LanguageServerConfig, solidlsp_settings: SolidLSPSettings) -> tuple[list[str], str, str]:
        is_node_installed = shutil.which("node") is not None
        assert is_node_installed, "node is not installed or isn't in PATH. Please install NodeJS and try again."
        is_npm_installed = shutil.which("npm") is not None
        assert is_npm_installed, "npm is not installed or isn't in PATH. Please install npm and try again."

        # Get TypeScript version settings from TypeScript language server settings
        typescript_config = solidlsp_settings.get_ls_specific_settings(LanguageServerId.TYPESCRIPT)
        typescript_version = typescript_config.get("typescript_version", "5.9.3")
        typescript_language_server_version = typescript_config.get("typescript_language_server_version", "5.1.3")
        vue_config = solidlsp_settings.get_ls_specific_settings(LanguageServerId.VUE)
        vue_language_server_version = vue_config.get("vue_language_server_version", "3.1.5")
        npm_registry = vue_config.get("npm_registry", typescript_config.get("npm_registry"))

        deps = RuntimeDependencyCollection(
            [
                RuntimeDependency(
                    id="vue-language-server",
                    description="Vue language server package (Volar)",
                    command=build_npm_install_command("@vue/language-server", vue_language_server_version, npm_registry),
                    platform_id="any",
                ),
                RuntimeDependency(
                    id="typescript",
                    description="TypeScript (required for tsdk)",
                    command=build_npm_install_command("typescript", typescript_version, npm_registry),
                    platform_id="any",
                ),
                RuntimeDependency(
                    id="typescript-language-server",
                    description="TypeScript language server (for Vue LS 3.x tsserver forwarding)",
                    command=build_npm_install_command("typescript-language-server", typescript_language_server_version, npm_registry),
                    platform_id="any",
                ),
            ]
        )

        vue_ls_dir = os.path.join(cls.ls_resources_dir(solidlsp_settings), "vue-lsp")
        vue_executable_path = os.path.join(vue_ls_dir, "node_modules", ".bin", "vue-language-server")
        ts_ls_executable_path = os.path.join(vue_ls_dir, "node_modules", ".bin", "typescript-language-server")

        if os.name == "nt":
            vue_executable_path += ".cmd"
            ts_ls_executable_path += ".cmd"

        tsdk_path = os.path.join(vue_ls_dir, "node_modules", "typescript", "lib")

        # Check if installation is needed based on executables AND version
        version_file = os.path.join(vue_ls_dir, ".installed_version")
        expected_version = f"{vue_language_server_version}_{typescript_version}_{typescript_language_server_version}"

        needs_install = False
        if not os.path.exists(vue_executable_path) or not os.path.exists(ts_ls_executable_path):
            log.info("Vue/TypeScript Language Server executables not found.")
            needs_install = True
        elif os.path.exists(version_file):
            with open(version_file) as f:
                installed_version = f.read().strip()
            if installed_version != expected_version:
                log.info(
                    f"Vue Language Server version mismatch: installed={installed_version}, expected={expected_version}. Reinstalling..."
                )
                needs_install = True
        else:
            # No version file exists, assume old installation needs refresh
            log.info("Vue Language Server version file not found. Reinstalling to ensure correct version...")
            needs_install = True

        if needs_install:
            log.info("Installing Vue/TypeScript Language Server dependencies...")
            deps.install(vue_ls_dir)
            # Write version marker file
            with open(version_file, "w") as f:
                f.write(expected_version)
            log.info("Vue language server dependencies installed successfully")

        if not os.path.exists(vue_executable_path):
            raise FileNotFoundError(
                f"vue-language-server executable not found at {vue_executable_path}, something went wrong with the installation."
            )

        if not os.path.exists(ts_ls_executable_path):
            raise FileNotFoundError(
                f"typescript-language-server executable not found at {ts_ls_executable_path}, something went wrong with the installation."
            )

        return [vue_executable_path, "--stdio"], tsdk_path, ts_ls_executable_path

    def _create_base_initialize_params(self) -> dict:
        initialize_params = {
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
                    "publishDiagnostics": {"relatedInformation": True},
                },
                "workspace": {
                    "workspaceFolders": True,
                    "didChangeConfiguration": {"dynamicRegistration": True},
                    "symbol": {"dynamicRegistration": True},
                },
            },
            "initializationOptions": {
                "vue": {
                    "hybridMode": True,
                },
                "typescript": {
                    "tsdk": self.tsdk_path,
                },
            },
        }
        return initialize_params

    def _start_typescript_server(self) -> None:
        try:
            vue_ts_plugin_path = os.path.join(self._vue_ls_dir, "node_modules", "@vue", "typescript-plugin")

            ts_config = LanguageServerConfig(
                ls_id=LanguageServerId.TYPESCRIPT,
                ignored_paths=list(self.config.ignored_paths),
                trace_lsp_communication=False,
                encoding=self.config.encoding,
                workspace_folders=list(self.config.workspace_folders),
                additional_workspace_folders=list(self.config.additional_workspace_folders),
                is_project_trusted=self.config.is_project_trusted,
            )

            log.info("Creating companion VueTypeScriptServer")
            self._ts_server = VueTypeScriptServer(
                config=ts_config,
                repository_root_path=self.repository_root_path,
                solidlsp_settings=self._solidlsp_settings,
                vue_plugin_path=vue_ts_plugin_path,
                tsdk_path=self.tsdk_path,
                ts_ls_executable_path=self._ts_ls_cmd,
            )
            self._ts_server.server.ls_id = self.ls_id
            self._ts_server.set_request_timeout(getattr(self.server, "_request_timeout", None))

            log.info("Starting companion TypeScript server")
            self._ts_server.start()

            log.info("Waiting for companion TypeScript server to be ready...")
            if not self._ts_server.server_ready.wait(timeout=self.TS_SERVER_READY_TIMEOUT):
                log.warning(
                    f"Timeout waiting for companion TypeScript server to be ready after {self.TS_SERVER_READY_TIMEOUT} seconds, proceeding anyway"
                )
                self._ts_server.server_ready.set()

            self._ts_server_started = True
            log.info("Companion TypeScript server ready")
        except BaseException as e:
            log.error(f"Error starting TypeScript server: {e}")
            self._stop_typescript_server()
            raise

    def _forward_tsserver_request(self, method: str, params: dict) -> Any:
        if self._ts_server is None:
            log.error("Cannot forward tsserver request - TypeScript server not started")
            return None

        try:
            execute_params: ExecuteCommandParams = {
                "command": "typescript.tsserverRequest",
                "arguments": [method, params, {"isAsync": True, "lowPriority": True}],
            }
            result = self._ts_server.handler.send.execute_command(execute_params)
            log.debug(f"TypeScript server raw response for {method}: {result}")

            if isinstance(result, dict) and "body" in result:
                return result["body"]
            return result
        except Exception as e:
            log.error(f"Error forwarding tsserver request {method}: {e}")
            return None

    def _cleanup_indexed_vue_files(self) -> None:
        if not self._indexed_vue_file_uris or self._ts_server is None:
            self._indexed_vue_file_uris.clear()
            self._vue_files_indexed = False
            return

        log.debug(f"Cleaning up {len(self._indexed_vue_file_uris)} indexed Vue files")
        _tx_lock, res_lock, _reserved_paths, _reserved_prefixes = self._ts_server._ensure_reservation_state()
        for uri in list(self._indexed_vue_file_uris):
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
                            log.debug(f"Closed indexed Vue file: {uri}")
            except Exception as e:
                log.debug(f"Error closing indexed Vue file {uri}: {e}")

        self._indexed_vue_file_uris.clear()
        self._vue_files_indexed = False

    def _stop_typescript_server(self) -> None:
        if self._ts_server is not None:
            try:
                log.info("Stopping companion TypeScript server")
                self._ts_server.stop()
            except Exception as e:
                log.warning(f"Error stopping TypeScript server: {e}")
            finally:
                self._ts_server = None
                self._ts_server_started = False

    @override
    def _start_server(self) -> None:
        self._start_typescript_server()

        def register_capability_handler(params: dict) -> None:
            assert "registrations" in params
            for registration in params["registrations"]:
                if registration["method"] == "workspace/executeCommand":
                    self.initialize_searcher_command_available.set()
            return

        def configuration_handler(params: dict) -> list:
            items = params.get("items", [])
            return [{} for _ in items]

        def do_nothing(params: dict) -> None:
            return

        def window_log_message(msg: dict) -> None:
            log.info(f"LSP: window/logMessage: {msg}")
            message_text = msg.get("message", "")
            if "initialized" in message_text.lower() or "ready" in message_text.lower():
                log.info("Vue language server ready signal detected")
                self.server_ready.set()

        def tsserver_request_notification_handler(params: list) -> None:
            try:
                if params and len(params) > 0 and len(params[0]) >= 2:
                    request_id = params[0][0]
                    method = params[0][1]
                    method_params = params[0][2] if len(params[0]) > 2 else {}
                    log.debug(f"Received tsserver/request: id={request_id}, method={method}")

                    if method == "_vue:projectInfo":
                        file_path = method_params.get("file", "")
                        tsconfig_path = self._find_tsconfig_for_file(file_path)
                        result = {"configFileName": tsconfig_path} if tsconfig_path else None
                        response = [[request_id, result]]
                        self.server.notify.send_notification("tsserver/response", response)
                        log.debug(f"Sent tsserver/response for projectInfo: {tsconfig_path}")
                    else:
                        result = self._forward_tsserver_request(method, method_params)
                        response = [[request_id, result]]
                        self.server.notify.send_notification("tsserver/response", response)
                        log.debug(f"Forwarded tsserver/response for {method}: {result}")
                else:
                    log.warning(f"Unexpected tsserver/request params format: {params}")
            except Exception as e:
                log.error(f"Error handling tsserver/request: {e}")

        self.server_ready.clear()
        self._vue_files_indexed = False
        self._indexed_vue_file_uris.clear()
        self.server.on_request("client/registerCapability", register_capability_handler)
        self.server.on_request("workspace/configuration", configuration_handler)
        self.server.on_notification("tsserver/request", tsserver_request_notification_handler)
        self.server.on_notification("window/logMessage", window_log_message)
        self.server.on_notification("$/progress", do_nothing)
        self.server.on_notification("textDocument/publishDiagnostics", do_nothing)

        log.info("Starting Vue server process")
        self.server.start()
        initialize_params = self._create_initialize_params()

        log.info("Sending initialize request from LSP client to LSP server and awaiting response")
        init_response = self.server.send.initialize(initialize_params)
        log.debug(f"Received initialize response from Vue server: {init_response}")

        assert init_response["capabilities"]["textDocumentSync"] in [1, 2]

        self.server.notify.initialized({})

        log.info("Waiting for Vue language server to be ready...")
        if not self.server_ready.wait(timeout=self.VUE_SERVER_READY_TIMEOUT):
            log.info("Timeout waiting for Vue server ready signal, proceeding anyway")
            self.server_ready.set()
        else:
            log.info("Vue server initialization complete")

        # kick off asynchronous operational warm-up
        self._stopping_event.clear()
        self._ls_operational_ready_event.clear()
        self._ls_operational_thread = threading.Thread(
            target=self._warm_up_ls_operational_state,
            name="vue-ls-operational-warmup",
            daemon=True,
        )
        self._ls_operational_thread.start()

    def _find_tsconfig_for_file(self, file_path: str) -> str | None:
        repo_root_path = Path(self.repository_root_path).resolve()
        if not file_path:
            tsconfig_path = repo_root_path / "tsconfig.json"
            return str(tsconfig_path) if tsconfig_path.exists() else None

        current_path = Path(os.path.dirname(file_path)).resolve()
        while current_path == repo_root_path or repo_root_path in current_path.parents:
            tsconfig_path = current_path / "tsconfig.json"
            if tsconfig_path.exists():
                return str(tsconfig_path)
            if current_path == repo_root_path:
                break
            parent = current_path.parent
            if parent == current_path:
                break
            current_path = parent

        tsconfig_path = repo_root_path / "tsconfig.json"
        return str(tsconfig_path) if tsconfig_path.exists() else None

    @override
    def _get_wait_time_for_cross_file_referencing(self) -> float:
        return 5.0

    @override
    def stop(self, shutdown_timeout: float = 5.0) -> None:
        # Signal warm-up to exit immediately and wake any companion indexing wait BEFORE
        # acquiring `_ls_operational_lock`, so shutdown cannot stall behind warm-up sleeps.
        stopping = getattr(self, "_stopping_event", None)
        if stopping is not None:
            stopping.set()
        self.server_started = False
        ts_server = self._ts_server
        if ts_server is not None:
            with ts_server._progress_lock:
                ts_server._indexing_complete.set()

        # serialize shutdown with operational warm-up
        with self._ls_operational_lock:
            self._ls_operational_ready_event.clear()
            self._cleanup_indexed_vue_files()
            self._stop_typescript_server()
            self._ls_operational_thread = None

        super().stop(shutdown_timeout)

    @override
    def _get_preferred_definition(self, definitions: list[ls_types.Location]) -> ls_types.Location:
        return prefer_non_node_modules_definition(definitions)

    @override
    def _request_raw_document_symbols(
        self, relative_file_path: str, file_data: LSPFileBuffer | None
    ) -> list[SymbolInformation] | list[DocumentSymbol] | None:
        """
        Override to filter out shorthand property references in Vue files.

        In Vue, when using shorthand syntax in defineExpose like `defineExpose({ pressCount })`,
        the Vue LSP returns both:
        - The Variable definition (e.g., `const pressCount = ref(0)`)
        - A Property symbol for the shorthand reference (e.g., `pressCount` in defineExpose)

        This causes duplicate symbols with the same name, which breaks symbol lookup.
        We filter out Property symbols that have a matching Variable with the same name
        at a different location (the definition), keeping only the definition.
        """
        symbols = super()._request_raw_document_symbols(relative_file_path, file_data)

        if symbols is None or len(symbols) == 0:
            return symbols

        # Only process DocumentSymbol format (hierarchical symbols with children)
        # SymbolInformation format doesn't have the same issue
        if not isinstance(symbols[0], dict) or "range" not in symbols[0]:
            return symbols

        return self._filter_shorthand_property_duplicates(symbols)

    @staticmethod
    def _filter_shorthand_property_duplicates(
        symbols: list[DocumentSymbol] | list[SymbolInformation],
    ) -> list[DocumentSymbol] | list[SymbolInformation]:
        """
        Filter out Property symbols that have a matching Variable symbol with the same name.

        This handles Vue's shorthand property syntax in defineExpose, where the same
        identifier appears as both a Variable definition and a Property reference.
        """
        VARIABLE_KIND = 13  # SymbolKind.Variable
        PROPERTY_KIND = 7  # SymbolKind.Property

        def filter_symbols(syms: list[dict]) -> list[dict]:
            # Collect all Variable symbol names with their line numbers
            variable_names: dict[str, set[int]] = {}
            for sym in syms:
                if sym.get("kind") == VARIABLE_KIND:
                    name = sym.get("name", "")
                    line = sym.get("range", {}).get("start", {}).get("line", -1)
                    if name not in variable_names:
                        variable_names[name] = set()
                    variable_names[name].add(line)

            # Filter: keep symbols that are either:
            # 1. Not a Property, or
            # 2. A Property without a matching Variable name at a different location
            filtered = []
            for sym in syms:
                name = sym.get("name", "")
                kind = sym.get("kind")
                line = sym.get("range", {}).get("start", {}).get("line", -1)

                # If it's a Property with a matching Variable name at a DIFFERENT line, skip it
                if kind == PROPERTY_KIND and name in variable_names:
                    # Check if there's a Variable definition at a different line
                    var_lines = variable_names[name]
                    if any(var_line != line for var_line in var_lines):
                        # This is a shorthand reference, skip it
                        log.debug(
                            f"Filtering shorthand property reference '{name}' at line {line} "
                            f"(Variable definition exists at line(s) {var_lines})"
                        )
                        continue

                # Recursively filter children
                children = sym.get("children", [])
                if children:
                    sym = dict(sym)  # Create a copy to avoid mutating the original
                    sym["children"] = filter_symbols(children)

                filtered.append(sym)

            return filtered

        return filter_symbols(list(symbols))  # type: ignore
