# SPDX-License-Identifier: MIT

"""
Provides the basis for language servers of languages which embed TypeScript in their files (e.g. Vue components)
and which are combined with a TypeScript language server.
"""

import dataclasses
import logging
import os
from abc import ABC, abstractmethod
from collections.abc import Hashable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from overrides import override

from solidlsp import ls_types
from solidlsp.language_servers.npm import LanguageServerDependencyProviderNpm, NpmInstallation
from solidlsp.language_servers.typescript_language_server import TypeScriptLanguageServer, prefer_non_node_modules_definition
from solidlsp.ls import (
    CallHierarchyEdge,
    CodeActionItem,
    DefinitionLocationsResult,
    DocumentDiagnosticsResult,
    DocumentSymbols,
    ImplementationLocationsResult,
    LanguageServerDependencyProvider,
    LSPFileBuffer,
    SolidLanguageServer,
)
from solidlsp.ls_config import FilenameMatcher, LanguageServerConfig, LanguageServerId, LanguageServerIdLike
from solidlsp.ls_utils import PathUtils
from solidlsp.lsp_protocol_handler.lsp_types import CallHierarchyItem, DocumentSymbol, SymbolInformation
from solidlsp.navigation import ImplementationCoverage
from solidlsp.settings import SolidLSPSettings

log = logging.getLogger(__name__)


class CompanionPreparationError(RuntimeError):
    """Raised when the companion TypeScript server cannot be made aware of all component files."""


@dataclass(frozen=True)
class TypeScriptPlugin:
    """A plugin for tsserver, which makes it understand the files of another language."""

    name: str
    """the name of the plugin's package"""
    location: str
    """the path of the plugin's package directory"""
    language_id: str
    """the LSP identifier of the language whose files the plugin handles"""


class CompanionTypeScriptServer(TypeScriptLanguageServer):
    """
    A TypeScript language server with a plugin through which its TypeScript program includes the component files
    of another language, such that e.g. renaming and finding references work across both kinds of files.
    """

    _MAX_FAILED_FILES_IN_ERROR = 10

    def __init__(
        self,
        config: LanguageServerConfig,
        repository_root_path: str,
        solidlsp_settings: SolidLSPSettings,
        *,
        source_fn_matcher: FilenameMatcher,
        plugin: TypeScriptPlugin,
        npm_installation: NpmInstallation,
    ) -> None:
        """
        :param config: the language server configuration
        :param repository_root_path: the root path of the repository
        :param solidlsp_settings: the settings
        :param source_fn_matcher: matches the files which may appear in results; must include the component files
        :param plugin: the plugin to load
        :param npm_installation: the installation which contains TypeScript, typescript-language-server and the plugin
        """
        self._plugin = plugin
        self._npm_installation = npm_installation
        super().__init__(config, repository_root_path, solidlsp_settings)
        self._source_fn_matcher = source_fn_matcher

    @override
    def _create_npm_installation(self) -> NpmInstallation:
        return self._npm_installation

    @override
    def _get_language_id_for_file(self, relative_file_path: str) -> str:
        return self.get_typescript_language_id(relative_file_path) or self._plugin.language_id

    @override
    def _create_base_initialize_params(self) -> dict:
        params = super()._create_base_initialize_params()
        params["initializationOptions"] = {
            "plugins": [{"name": self._plugin.name, "location": self._plugin.location, "languages": [self._plugin.language_id]}],
            "tsserver": {"path": self._get_pinned_tsdk_path()},
        }
        params["capabilities"].setdefault("workspace", {})["executeCommand"] = {"dynamicRegistration": True}
        return params

    def load_component_files(self, relative_file_paths: Sequence[str], timeout: float, *, must_load_all: bool) -> None:
        """
        Adds the given files to the TypeScript program and waits until they have been processed.
        The files are kept open, because tsserver asks the plugin for a file's contents only when the file is opened.

        :param relative_file_paths: the paths of the component files
        :param timeout: the maximum time to wait, in seconds
        :param must_load_all: whether to raise an error if a file cannot be opened; otherwise, the file is left out
        :raises CompanionPreparationError: if a file which must be loaded cannot be opened
        """
        if not relative_file_paths:
            return
        log.info("Loading %d component files on companion TypeScript server", len(relative_file_paths))

        # track progress from before the first file is opened, since it may be reported immediately
        self.expect_indexing()

        # open the files
        failed_files: list[str] = []
        first_error: Exception | None = None
        _tx_lock, res_lock, _reserved_paths, _reserved_prefixes = self._ensure_reservation_state()
        for relative_file_path in relative_file_paths:
            try:
                with self.open_file(relative_file_path) as file_buffer:
                    with res_lock:
                        file_buffer.ref_count += 1
                        file_buffer._is_workspace_activation_buffer = True
            except Exception as e:
                log.debug("Failed to open %s on companion TypeScript server: %s", relative_file_path, e)
                first_error = first_error or e
                failed_files.append(relative_file_path)

        # handle files which could not be opened
        if failed_files:
            shown_files = sorted(failed_files)[: self._MAX_FAILED_FILES_IN_ERROR]
            num_omitted = len(failed_files) - len(shown_files)
            listing = ", ".join(shown_files) + (f" and {num_omitted} more" if num_omitted else "")
            message = f"Failed to open {len(failed_files)} component file(s) on companion TypeScript server: {listing}"
            if must_load_all:
                raise CompanionPreparationError(message) from first_error
            log.warning(message)

        # wait for the files to be processed
        if self._wait_for_indexing_start_or_completion(timeout=timeout, start_grace=self._get_indexing_start_grace()):
            log.info("Companion TypeScript server finished processing the component files")
        else:
            self._handle_project_indexing_timeout(timeout)


class LanguageServerWithTypeScriptCompanion(SolidLanguageServer, ABC):
    """
    A language server for component files, i.e. files which embed TypeScript, which is combined with a companion:
    a :class:`CompanionTypeScriptServer`, which handles the TypeScript and JavaScript files.

    Subclasses define the packages of both servers, which are installed together, and have to start the companion.
    They also combine the references which the two servers find, because neither finds all of them.
    """

    _COMMAND_NAME: str
    """the name of the npm command which starts this server"""

    _TS_PLUGIN_NAME: str
    """the name of the package which contains the companion's plugin"""

    _TS_PLUGIN_LANGUAGE_ID: str
    """the LSP identifier of the language whose files the plugin handles"""

    _TS_SERVER_CLASS: type[CompanionTypeScriptServer] = CompanionTypeScriptServer
    """the class of the companion"""

    _COMPONENT_FILE_SUFFIX: str | None = None
    """the filename suffix of component files, if the companion needs to have them loaded"""

    _IGNORED_DIRNAMES = ("node_modules", "dist", "build", "coverage")

    def __init__(
        self,
        config: LanguageServerConfig,
        repository_root_path: str,
        language_id: str,
        solidlsp_settings: SolidLSPSettings,
        cache_version_raw_document_symbols: Hashable = 1,
    ) -> None:
        super().__init__(
            config,
            repository_root_path,
            None,
            language_id,
            solidlsp_settings,
            cache_version_raw_document_symbols=cache_version_raw_document_symbols,
        )
        self._ts_server: CompanionTypeScriptServer | None = None
        self._ts_server_started = False

        # ensure that the companion's packages are installed, even if the user provides this server's executable
        self._npm_installation = self._create_npm_installation()
        self.tsdk_path = os.path.join(self._npm_installation.get_package_dir("typescript"), "lib")
        """the path of the `lib` directory of the TypeScript installation which both servers use"""
        self._npm_installation.ensure_installed(
            self._npm_installation.get_executable_path("typescript-language-server"),
            os.path.join(self.tsdk_path, "tsserver.js"),
            self._npm_installation.get_package_dir(self._TS_PLUGIN_NAME),
        )

    # region installation

    @abstractmethod
    def _create_npm_installation(self) -> NpmInstallation:
        """
        :return: the installation of the packages which provide this server, TypeScript, typescript-language-server and
            the companion's plugin
        """

    def _get_setting_or_typescript_setting(self, key: str, default_value: Any = None) -> Any:
        """
        :param key: the key of a setting
        :param default_value: the value to use if the setting is not defined
        :return: the value of this server's setting or, if it is not defined, of the TypeScript language server's setting
        """
        ts_settings = self._solidlsp_settings.get_ls_specific_settings(LanguageServerId.TYPESCRIPT)
        return self._custom_settings.get(key, ts_settings.get(key, default_value))

    @override
    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return LanguageServerDependencyProviderNpm(
            self._custom_settings, self._ls_resources_dir, self._create_npm_installation(), self._COMMAND_NAME
        )

    # endregion
    # region companion lifecycle

    def _create_typescript_server(self, config: LanguageServerConfig) -> CompanionTypeScriptServer:
        """
        :param config: the configuration to use
        :return: the companion (not started)
        """
        plugin_location = self._npm_installation.get_package_dir(self._TS_PLUGIN_NAME)
        return self._TS_SERVER_CLASS(
            config,
            self.repository_root_path,
            self._solidlsp_settings,
            source_fn_matcher=self.get_source_fn_matcher(),
            plugin=TypeScriptPlugin(self._TS_PLUGIN_NAME, plugin_location, self._TS_PLUGIN_LANGUAGE_ID),
            npm_installation=self._npm_installation,
        )

    def _create_companion_config(self, ls_id: LanguageServerIdLike) -> LanguageServerConfig:
        """
        :param ls_id: identifies the companion's type
        :return: this server's configuration, applied to a companion. Since companions serve the same files, only the
            type differs, and communication is not traced in order to keep it out of this server's trace.
        """
        return dataclasses.replace(self.config, ls_id=ls_id, trace_lsp_communication=False)

    def _start_typescript_server(self) -> None:
        """
        Starts the companion.
        If this fails, the companion is stopped, because its process may be running already, and the error is raised.
        """
        try:
            log.info("Starting companion TypeScript server")
            self._ts_server = self._create_typescript_server(self._create_companion_config(LanguageServerId.TYPESCRIPT))
            self._ts_server.server.ls_id = self.ls_id
            self._ts_server.set_request_timeout(getattr(self.server, "_request_timeout", None))
            self._ts_server.start()
            self._ts_server_started = True
            log.info("Companion TypeScript server ready")
        except BaseException:
            log.exception("Error starting companion TypeScript server")
            self._stop_typescript_server()
            raise

    def _start_typescript_server_with_component_files(self) -> None:
        """
        Starts the companion with all component files loaded.
        If the companion is not ready in time or lacks a component file, its results would be incomplete without
        notice, so the error is raised. Upon any other error, this server continues without a companion.
        """
        try:
            self._start_typescript_server()
            self._load_component_files(must_load_all=True)
        except (TimeoutError, CompanionPreparationError):
            self._stop_typescript_server()
            raise
        except Exception:
            log.exception("Continuing without companion TypeScript server")
            self._stop_typescript_server()

    def _stop_typescript_server(self) -> None:
        if self._ts_server is not None:
            try:
                log.info("Stopping companion TypeScript server")
                self._ts_server.stop()
            except Exception as e:
                log.warning("Error stopping companion TypeScript server: %s", e)
            finally:
                self._ts_server = None
                self._ts_server_started = False

    def _load_component_files(self, *, must_load_all: bool) -> None:
        """
        Has the companion load the project's component files.

        :param must_load_all: whether to raise an error if a file cannot be opened
        """
        assert self._ts_server is not None
        timeout = float(self._custom_settings.get("indexing_timeout", self._ts_server._get_indexing_timeout()))
        self._ts_server.load_component_files(self._find_component_files(), timeout, must_load_all=must_load_all)

    def _find_component_files(self) -> list[str]:
        """
        :return: the relative paths of the project's component files which are not ignored.
            The following directories are not traversed: directories with a name that is always ignored, symbolic links
            and hidden directories in the project root (which hold configuration and the output of tools).
            Ignore patterns apply to files only, because they may re-include files in an ignored directory.
        """
        assert self._COMPONENT_FILE_SUFFIX is not None
        component_files: list[str] = []
        for dir_path, dir_names, file_names in os.walk(self.repository_root_path):
            relative_dir_path = os.path.relpath(dir_path, self.repository_root_path)

            # determine the directories to traverse
            is_root = relative_dir_path == os.curdir
            dir_names[:] = [name for name in dir_names if not (is_root and name.startswith(".")) and not self.is_ignored_dirname(name)]

            # collect the component files, leaving out e.g. broken symbolic links
            for name in file_names:
                if name.lower().endswith(self._COMPONENT_FILE_SUFFIX) and os.path.isfile(os.path.join(dir_path, name)):
                    relative_path = os.path.normpath(os.path.join(relative_dir_path, name))
                    if not self.is_ignored_path(relative_path):
                        component_files.append(relative_path)
        return component_files

    @override
    def _iter_companion_servers(self) -> tuple[SolidLanguageServer, ...]:
        if self._ts_server is not None and self._ts_server_started:
            return (self._ts_server,)
        return ()

    @override
    def stop(self, shutdown_timeout: float = 5.0) -> None:
        self._stop_typescript_server()
        super().stop(shutdown_timeout)

    # endregion
    # region assignment of requests to the servers

    def _ensure_ls_operational(self) -> None:
        """
        Blocks until the servers can answer requests whose results depend on other files.
        """

    def _is_analyzed_by_companion(self, relative_file_path: str) -> bool:
        """
        :return: whether the companion handles requests which concern the meaning of the given file's code
        """
        return TypeScriptLanguageServer.is_typescript_file(relative_file_path)

    def _get_companion_for_analysis(self, relative_file_path: str) -> CompanionTypeScriptServer | None:
        """
        :return: the companion if it handles requests which concern the meaning of the given file's code
        """
        return self._ts_server if self._is_analyzed_by_companion(relative_file_path) else None

    def _get_companion_for_file_type(self, relative_file_path: str) -> CompanionTypeScriptServer | None:
        """
        :return: the companion if the given file is a TypeScript or JavaScript file.
            For component files, only this server knows the syntax outside of the embedded code.
        """
        return self._ts_server if TypeScriptLanguageServer.is_typescript_file(relative_file_path) else None

    @contextmanager
    def _delegation(
        self, companion: CompanionTypeScriptServer | None, relative_file_path: str
    ) -> Iterator[CompanionTypeScriptServer | None]:
        """
        Provides the given companion in a state where it can answer requests on the given file.
        """
        if companion is None:
            yield None
        else:
            with self._synced_companion_context(companion, relative_file_path):
                yield companion

    @contextmanager
    def _analysis_delegation(self, relative_file_path: str) -> Iterator[CompanionTypeScriptServer | None]:
        """
        Provides the companion if it handles requests which concern the meaning of the given file's code (else None).
        """
        self._ensure_ls_operational()
        with self._delegation(self._get_companion_for_analysis(relative_file_path), relative_file_path) as companion:
            yield companion

    # endregion
    # region files

    @override
    def _get_language_id_for_file(self, relative_file_path: str) -> str:
        return TypeScriptLanguageServer.get_typescript_language_id(relative_file_path) or self.language_id

    # endregion
    # region document symbols

    @override
    def _request_raw_document_symbols(
        self, relative_file_path: str, file_data: LSPFileBuffer | None
    ) -> list[SymbolInformation] | list[DocumentSymbol] | None:
        companion = self._get_companion_for_file_type(relative_file_path)
        if companion is not None:
            with self._synced_companion_context(
                companion, relative_file_path, extra_dirty_buffer=(relative_file_path, file_data)
            ) as companion_buffer:
                return companion._request_raw_document_symbols(relative_file_path, file_data=companion_buffer)
        return super()._request_raw_document_symbols(relative_file_path, file_data)

    @override
    def _build_document_symbols_from_raw_symbols(self, relative_file_path: str, file_buffer: LSPFileBuffer) -> DocumentSymbols:
        document_symbols = super()._build_document_symbols_from_raw_symbols(relative_file_path, file_buffer=file_buffer)
        companion = self._get_companion_for_file_type(relative_file_path)
        if companion is not None:
            return companion._extend_ts_document_symbols(document_symbols, file_buffer)
        return document_symbols

    @override
    def _document_symbols_cache_fingerprint(self) -> Hashable:
        return "typescript_companion", TypeScriptLanguageServer.DOCUMENT_SYMBOLS_VERSION

    # endregion
    # region navigation

    @override
    def request_definition(self, relative_file_path: str, line: int, column: int) -> list[ls_types.Location]:
        return self.request_definition_with_status(relative_file_path, line, column).locations

    @override
    def request_definition_with_status(self, relative_file_path: str, line: int, column: int) -> DefinitionLocationsResult:
        with self._analysis_delegation(relative_file_path) as companion:
            if companion is not None:
                return companion.request_definition_with_status(relative_file_path, line, column)
        return super().request_definition_with_status(relative_file_path, line, column)

    @override
    def _get_preferred_definition(self, definitions: list[ls_types.Location]) -> ls_types.Location:
        return prefer_non_node_modules_definition(definitions)

    @override
    def request_references(self, relative_file_path: str, line: int, column: int) -> list[ls_types.Location]:
        return self.request_references_with_status(relative_file_path, line, column).locations

    @staticmethod
    def _deduplicate_reference_locations(a: list[ls_types.Location], b: list[ls_types.Location]) -> list[ls_types.Location]:
        """
        :return: the locations in `a`, followed by the ones in `b` which are not contained in `a`.
            Locations are compared by path, because the servers spell the same URI differently (e.g. the drive letter).
        """

        def key(location: ls_types.Location) -> tuple[str, int, int]:
            start = location["range"]["start"]
            path = os.path.normcase(location["absolutePath"]) if "absolutePath" in location else location["uri"]
            return path, start["line"], start["character"]

        seen = {key(location) for location in a}
        result = list(a)
        for location in b:
            if key(location) not in seen:
                seen.add(key(location))
                result.append(location)
        return result

    @classmethod
    @override
    def supports_implementation_request(cls) -> bool:
        return True

    @override
    def request_implementation_with_status(self, relative_file_path: str, line: int, column: int) -> ImplementationLocationsResult:
        with self._analysis_delegation(relative_file_path) as companion:
            if companion is not None:
                return companion.request_implementation_with_status(relative_file_path, line, column)
        if self._capability_advertised("implementationProvider", "textDocument/implementation") is not True:
            reason = f"The language server handling {relative_file_path} does not support textDocument/implementation requests."
            return ImplementationLocationsResult(locations=[], coverage=ImplementationCoverage(unsupported_reason=reason))
        return super().request_implementation_with_status(relative_file_path, line, column)

    @override
    def supports_call_hierarchy(self) -> bool | None:
        own_support = super().supports_call_hierarchy()
        companion_support = self._ts_server.supports_call_hierarchy() if self._ts_server is not None else False
        if own_support is True or companion_support is True:
            return True
        if own_support is False and companion_support is False:
            return False
        return None

    @override
    def request_call_hierarchy_outgoing_calls(
        self, relative_file_path: str, line: int, column: int
    ) -> tuple[CallHierarchyItem | None, list[CallHierarchyEdge], bool]:
        with self._analysis_delegation(relative_file_path) as companion:
            if companion is not None:
                return companion.request_call_hierarchy_outgoing_calls(relative_file_path, line, column)
        return super().request_call_hierarchy_outgoing_calls(relative_file_path, line, column)

    @override
    def request_call_hierarchy_incoming_calls(
        self, relative_file_path: str, line: int, column: int
    ) -> tuple[CallHierarchyItem | None, list[CallHierarchyEdge], bool]:
        with self._analysis_delegation(relative_file_path) as companion:
            if companion is not None:
                return companion.request_call_hierarchy_incoming_calls(relative_file_path, line, column)
        return super().request_call_hierarchy_incoming_calls(relative_file_path, line, column)

    # endregion
    # region information at a position

    @override
    def request_hover(
        self, relative_file_path: str, line: int, column: int, file_buffer: LSPFileBuffer | None = None
    ) -> ls_types.Hover | None:
        companion = self._get_companion_for_file_type(relative_file_path)
        if companion is not None:
            return self._request_companion_hover(companion, relative_file_path, line, column, file_buffer)
        return super().request_hover(relative_file_path, line, column, file_buffer=file_buffer)

    @override
    def request_hover_for_open_buffer(self, file_buffer: LSPFileBuffer, line: int, column: int) -> ls_types.Hover | None:
        relative_file_path = self._get_relative_path_of_buffer(file_buffer)
        companion = self._get_companion_for_file_type(relative_file_path)
        if companion is not None:
            return self._request_companion_hover(companion, relative_file_path, line, column, file_buffer)
        return super().request_hover_for_open_buffer(file_buffer, line, column)

    def _get_relative_path_of_buffer(self, file_buffer: LSPFileBuffer) -> str:
        abs_path = str(file_buffer.abs_path)
        return PathUtils.get_relative_path(abs_path, self.repository_root_path) or abs_path

    def _request_companion_hover(
        self, companion: CompanionTypeScriptServer, relative_file_path: str, line: int, column: int, file_buffer: LSPFileBuffer | None
    ) -> ls_types.Hover | None:
        """
        :param file_buffer: this server's buffer for the file, if any
        """
        with self._synced_companion_context(
            companion, relative_file_path, extra_dirty_buffer=(relative_file_path, file_buffer)
        ) as companion_buffer:
            return companion.request_hover(relative_file_path, line, column, file_buffer=companion_buffer)

    @override
    def request_signature_help(self, relative_file_path: str, line: int, column: int) -> ls_types.SignatureHelp | None:
        with self._analysis_delegation(relative_file_path) as companion:
            if companion is not None:
                return companion.request_signature_help(relative_file_path, line, column)
        return super().request_signature_help(relative_file_path, line, column)

    @override
    def request_completions(
        self, relative_file_path: str, line: int, column: int, allow_incomplete: bool = False
    ) -> list[ls_types.CompletionItem]:
        with self._delegation(self._get_companion_for_file_type(relative_file_path), relative_file_path) as companion:
            if companion is not None:
                return companion.request_completions(relative_file_path, line, column, allow_incomplete=allow_incomplete)
        return super().request_completions(relative_file_path, line, column, allow_incomplete=allow_incomplete)

    # endregion
    # region diagnostics

    @override
    def request_text_document_diagnostics_with_status(
        self, relative_file_path: str, start_line: int = 0, end_line: int = -1, min_severity: int = 4
    ) -> DocumentDiagnosticsResult:
        with self._analysis_delegation(relative_file_path) as companion:
            if companion is not None:
                return companion.request_text_document_diagnostics_with_status(relative_file_path, start_line, end_line, min_severity)
        return super().request_text_document_diagnostics_with_status(relative_file_path, start_line, end_line, min_severity)

    @override
    def get_published_diagnostics_generation(self, relative_file_path: str) -> int:
        companion = self._get_companion_for_analysis(relative_file_path)
        if companion is not None:
            return companion.get_published_diagnostics_generation(relative_file_path)
        return super().get_published_diagnostics_generation(relative_file_path)

    @override
    def get_cached_published_text_document_diagnostics(
        self, relative_file_path: str, start_line: int = 0, end_line: int = -1, min_severity: int = 4
    ) -> list[ls_types.Diagnostic] | None:
        companion = self._get_companion_for_analysis(relative_file_path)
        if companion is not None:
            return companion.get_cached_published_text_document_diagnostics(relative_file_path, start_line, end_line, min_severity)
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
        with self._analysis_delegation(relative_file_path) as companion:
            if companion is not None:
                return companion.request_published_text_document_diagnostics(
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

    # endregion
    # region edits

    @override
    def request_rename_symbol_edit(self, relative_file_path: str, line: int, column: int, new_name: str) -> ls_types.WorkspaceEdit | None:
        with self._analysis_delegation(relative_file_path) as companion:
            if companion is not None:
                return companion.request_rename_symbol_edit(relative_file_path, line, column, new_name)
        return super().request_rename_symbol_edit(relative_file_path, line, column, new_name)

    @override
    def supports_document_formatting(self) -> bool:
        return super().supports_document_formatting() or (self._ts_server is not None and self._ts_server.supports_document_formatting())

    @override
    def supports_document_range_formatting(self) -> bool:
        return super().supports_document_range_formatting() or (
            self._ts_server is not None and self._ts_server.supports_document_range_formatting()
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
        with self._delegation(self._get_companion_for_file_type(relative_file_path), relative_file_path) as companion:
            if companion is not None:
                return companion.request_document_formatting(
                    relative_file_path, start_line=start_line, end_line=end_line, tab_size=tab_size, insert_spaces=insert_spaces
                )
        return super().request_document_formatting(
            relative_file_path, start_line=start_line, end_line=end_line, tab_size=tab_size, insert_spaces=insert_spaces
        )

    @override
    def supports_code_actions(self) -> bool:
        return super().supports_code_actions() or (self._ts_server is not None and self._ts_server.supports_code_actions())

    @override
    def request_code_actions(
        self,
        relative_file_path: str,
        *,
        start_line: int | None = None,
        end_line: int | None = None,
        only_kinds: Sequence[str] | None = None,
    ) -> list[CodeActionItem]:
        with self._analysis_delegation(relative_file_path) as companion:
            if companion is not None:
                return companion.request_code_actions(relative_file_path, start_line=start_line, end_line=end_line, only_kinds=only_kinds)
        return super().request_code_actions(relative_file_path, start_line=start_line, end_line=end_line, only_kinds=only_kinds)

    @override
    def resolve_code_action(self, item: CodeActionItem, *, relative_file_path: str | None = None) -> CodeActionItem:
        companion = self._get_companion_for_analysis(relative_file_path) if relative_file_path is not None else None
        if companion is not None and companion.server_started and companion._supports_code_action_resolve():
            return companion.resolve_code_action(item, relative_file_path=relative_file_path)
        return super().resolve_code_action(item, relative_file_path=relative_file_path)

    # endregion
