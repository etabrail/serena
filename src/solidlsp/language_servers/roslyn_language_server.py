"""
Common basis of the language servers which are built on Roslyn's `Microsoft.CodeAnalysis.LanguageServer`.
"""
# SPDX-License-Identifier: MIT

import logging
import os
import threading
from abc import ABC, abstractmethod
from collections.abc import Hashable, Iterable, Sequence
from pathlib import Path
from typing import Any, cast

from overrides import override

from serena.util.dotnet import DotNETUtil
from serena.util.file_system import match_path
from solidlsp.ls import (
    DocumentSymbols,
    LanguageServerDependencyProvider,
    LSPFileBuffer,
    RawDocumentSymbol,
    SolidLanguageServer,
)
from solidlsp.ls_config import LanguageServerConfig
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.ls_types import Hover
from solidlsp.ls_utils import PathUtils
from solidlsp.lsp_protocol_handler.lsp_types import FileChangeType, FileEvent, InitializeResult
from solidlsp.settings import SolidLSPSettings
from solidlsp.util.file_scan import breadth_first_file_scan

log = logging.getLogger(__name__)


class _RestoredPackagesWatcher:
    """
    Watches the files in which NuGet records the packages of a project (`project.assets.json`) on behalf of the
    language server.

    For a project with unresolved dependencies, the server runs `dotnet restore` itself, but it relies on the client
    to report the file that the restore has written and does not resolve any references of the project before that.
    """

    _WATCHED_METHOD = "workspace/didChangeWatchedFiles"
    _ASSETS_FILENAME = "project.assets.json"

    def __init__(self) -> None:
        self._last_modified_by_path: dict[Path, int | None] = {}
        self._reported_paths: set[Path] = set()

    @staticmethod
    def _last_modified(path: Path) -> int | None:
        try:
            return path.stat().st_mtime_ns
        except OSError:
            return None

    def handle_registration(self, params: dict) -> None:
        """
        Starts watching the asset files, if any, for which the server requests file watching.
        The server requests this for a project before it restores the project.

        :param params: the parameters of a `client/registerCapability` request
        """
        for registration in params.get("registrations", []):
            if registration.get("method") != self._WATCHED_METHOD:
                continue
            for watcher in (registration.get("registerOptions") or {}).get("watchers", []):
                glob_pattern = watcher.get("globPattern")
                if not isinstance(glob_pattern, dict) or glob_pattern.get("pattern") != self._ASSETS_FILENAME:
                    continue
                path = Path(PathUtils.uri_to_path(glob_pattern["baseUri"])) / self._ASSETS_FILENAME
                self._last_modified_by_path.setdefault(path, self._last_modified(path))

    def pop_changes(self) -> list[FileEvent]:
        """
        Each file is reported only once, because the server repeats an unsuccessful restore whenever it reloads
        the project, such that reporting every change would never come to an end.

        :return: the changes to the watched files which are yet to be reported to the server
        """
        changes: list[FileEvent] = []
        for path, last_modified_before in self._last_modified_by_path.items():
            last_modified = self._last_modified(path)
            if path in self._reported_paths or last_modified is None or last_modified == last_modified_before:
                continue
            self._reported_paths.add(path)
            change_type = FileChangeType.Created if last_modified_before is None else FileChangeType.Changed
            changes.append({"uri": path.as_uri(), "type": change_type})
        return changes


class RoslynLanguageServer(SolidLanguageServer, ABC):
    """
    Adapter for a language server which is built on Roslyn's `Microsoft.CodeAnalysis.LanguageServer`.

    It covers the interaction with the server, which is independent of the language.
    Subclasses define the language and how the server is installed.
    """

    _SOLUTION_FILE_SUFFIXES = (".sln", ".slnx")
    _IGNORED_DIRNAMES = ("bin", "obj", "packages", ".vs")

    class DependencyProvider(LanguageServerDependencyProvider, ABC):
        """
        Provides the .NET runtime (version 10+) and the language server, which is run by it.
        """

        @override
        def create_launch_command(self) -> list[str]:
            # ensure that the runtime and the server are installed
            dotnet_path = DotNETUtil("10.0", allow_higher_version=True).get_dotnet_path_or_raise()
            language_server_path = self._get_or_install_language_server()

            # create the log directory
            log_dir = Path(self._ls_resources_dir) / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)

            cmd = [dotnet_path, str(language_server_path), "--logLevel=Information", f"--extensionLogDirectory={log_dir}", "--stdio"]
            log.debug(f"Language server command: {' '.join(cmd)}")
            return cmd

        @abstractmethod
        def _get_or_install_language_server(self) -> Path:
            """
            :return: the path of the language server's main DLL, which is installed beforehand if necessary
            """

    def __init__(
        self,
        config: LanguageServerConfig,
        repository_root_path: str,
        solidlsp_settings: SolidLSPSettings,
        *,
        language_id: str,
        language_name: str,
        project_file_suffixes: tuple[str, ...],
    ):
        """
        :param config: the language server configuration
        :param repository_root_path: the root path of the repository
        :param solidlsp_settings: the settings
        :param language_id: the LSP identifier of the language
        :param language_name: the name of the language for use in messages
        :param project_file_suffixes: the filename suffixes of the project files which the server shall load
        """
        super().__init__(config, repository_root_path, None, language_id, solidlsp_settings)
        self._language_name = language_name
        self._project_file_suffixes = project_file_suffixes
        # Cache for original Roslyn symbol names with type annotations
        # Key: (relative_file_path, line, character) -> Value: original name
        self._original_symbol_names: dict[tuple[str, int, int], str] = {}
        self._opened_project_files: set[str] = set()
        # Cleared while a reload of the solution/projects is outstanding, set once Roslyn confirms its completion
        self._project_reload_complete = threading.Event()
        self._project_reload_complete.set()

    @override
    def is_ignored_dirname(self, dirname: str) -> bool:
        return super().is_ignored_dirname(dirname) or self._matches_dirname(dirname, self._IGNORED_DIRNAMES)

    def _purge_original_symbol_names_for_file(self, relative_file_path: str) -> None:
        key_path = self._document_symbols_cache_key(relative_file_path)
        for cache_key in [k for k in self._original_symbol_names if k[0] == key_path]:
            self._original_symbol_names.pop(cache_key, None)

    @override
    def _build_document_symbols_from_raw_symbols(self, relative_file_path: str, file_buffer: LSPFileBuffer) -> DocumentSymbols:
        self._purge_original_symbol_names_for_file(relative_file_path)
        return super()._build_document_symbols_from_raw_symbols(relative_file_path, file_buffer)

    @override
    def invalidate_caches_for_paths(
        self,
        abs_paths: Iterable[Path | str],
        dir_prefixes: Iterable[Path | str] = (),
    ) -> None:
        norm_exact: set[str] = set()
        for p in abs_paths:
            norm_exact.update(self._reservation_path_identities(p))
        norm_prefixes: set[str] = set()
        for d in dir_prefixes:
            norm_prefixes.update(self._reservation_prefix_identities(d))
        for cache_key in list(self._original_symbol_names.keys()):
            candidate = Path(self.repository_root_path, cache_key[0])
            if any(
                ident in norm_exact or any((ident.rstrip(os.sep) + os.sep) == pfx or ident.startswith(pfx) for pfx in norm_prefixes)
                for ident in self._reservation_path_identities(candidate)
            ):
                self._original_symbol_names.pop(cache_key, None)
        super().invalidate_caches_for_paths(abs_paths, dir_prefixes)

    @override
    def stop(self, shutdown_timeout: float = 2.0) -> None:
        self._original_symbol_names.clear()
        super().stop(shutdown_timeout)

    @override
    def request_hover(self, relative_file_path: str, line: int, column: int, file_buffer: LSPFileBuffer | None = None) -> Hover | None:
        """
        Override to inject original Roslyn symbol names (with type annotations) into hover responses.

        When hovering over a symbol whose name was normalized, we prepend the original
        full name (e.g., 'Add(int, int) : int') to the hover content.
        """
        hover = super().request_hover(relative_file_path, line, column, file_buffer=file_buffer)

        if hover is None:
            return None

        # Check if we have an original name for this position
        key_path = self._document_symbols_cache_key(relative_file_path)
        original_name = self._original_symbol_names.get((key_path, line, column))

        if original_name and "contents" in hover:
            contents = hover["contents"]
            if isinstance(contents, dict) and "value" in contents:
                # Prepend the original full name with type information to the hover content
                prefix = f"**{original_name}**\n\n---\n\n"
                contents["value"] = prefix + contents["value"]

        return hover

    def _document_symbols_cache_fingerprint(self) -> Hashable | None:
        normalize_symbol_name_version = 2
        return normalize_symbol_name_version

    def _normalize_symbol_name(self, symbol: RawDocumentSymbol, relative_file_path: str) -> str:
        # Roslyn 5.5.0+ returns symbol names with type annotations:
        #  - Properties: "Name : string"
        #  - Methods: "Add(int, int) : int"
        #
        # This method:
        #  1. Normalizes names to base form ("Name", "Add")
        #  2. Caches original names for rich information display
        #  3. Populates LSP spec's 'detail' field with type/signature info
        original_name = symbol["name"]

        # Extract base name and type/signature info
        normalized_name, type_info = self._extract_base_name_and_type(original_name)

        # Store original name if it was normalized
        if original_name != normalized_name:
            sel_range = symbol.get("selectionRange")
            if sel_range:
                start = sel_range.get("start")
                if start and "line" in start and "character" in start:
                    line = start["line"]
                    char = start["character"]
                    cache_key = (self._document_symbols_cache_key(relative_file_path), line, char)
                    self._original_symbol_names[cache_key] = original_name

            # Populate 'detail' field with type/signature information (for UnifiedSymbolInformation)
            if type_info and "detail" not in symbol:
                symbol["detail"] = type_info  # type: ignore

        return normalized_name

    @staticmethod
    def _extract_base_name_and_type(roslyn_name: str) -> tuple[str, str]:
        """
        Extract base name and type/signature information from Roslyn symbol names.

        Examples:
            "Name : string" -> ("Name", ": string")
            "Add(int, int) : int" -> ("Add", "(int, int) : int")
            "ToString()" -> ("ToString", "()")
            "SimpleMethod" -> ("SimpleMethod", "")
            "Position : (int X, string Y)" -> ("Position", ": (int X, string Y)")

        Returns:
            Tuple of (base_name, type_info)

        """
        # Check for property pattern: "Name : Type". The '(' guard must look only at the
        # name segment before the first " : ", not the whole string, since a tuple type
        # ("(int X, string Y)") legitimately contains parentheses.
        if " : " in roslyn_name:
            base_name, type_part = roslyn_name.split(" : ", 1)
            if "(" not in base_name:
                return base_name.strip(), f": {type_part.strip()}"

        # Check for method pattern: "MethodName(params) : ReturnType"
        if "(" in roslyn_name:
            paren_idx = roslyn_name.index("(")
            base_name = roslyn_name[:paren_idx].strip()
            signature = roslyn_name[paren_idx:].strip()
            return base_name, signature

        # No type annotation
        return roslyn_name, ""

    def _create_base_initialize_params(self) -> dict:
        """
        Returns the initialize params for the Microsoft.CodeAnalysis.LanguageServer.
        """
        return {
            "capabilities": {
                "window": {
                    "workDoneProgress": True,
                    "showMessage": {"messageActionItem": {"additionalPropertiesSupport": True}},
                    "showDocument": {"support": True},
                },
                "workspace": {
                    "applyEdit": True,
                    "workspaceEdit": {"documentChanges": True},
                    "didChangeConfiguration": {"dynamicRegistration": True},
                    "didChangeWatchedFiles": {"dynamicRegistration": True},
                    "symbol": {
                        "dynamicRegistration": True,
                        "symbolKind": {"valueSet": list(range(1, 27))},
                    },
                    "executeCommand": {"dynamicRegistration": True},
                    "configuration": True,
                    "workspaceFolders": True,
                    "workDoneProgress": True,
                },
                "textDocument": {
                    "synchronization": {"dynamicRegistration": True, "willSave": True, "willSaveWaitUntil": True, "didSave": True},
                    "hover": {"dynamicRegistration": True, "contentFormat": ["markdown", "plaintext"]},
                    "signatureHelp": {
                        "dynamicRegistration": True,
                        "signatureInformation": {
                            "documentationFormat": ["markdown", "plaintext"],
                            "parameterInformation": {"labelOffsetSupport": True},
                        },
                    },
                    "definition": {"dynamicRegistration": True},
                    "references": {"dynamicRegistration": True},
                    "documentSymbol": {
                        "dynamicRegistration": True,
                        "symbolKind": {"valueSet": list(range(1, 27))},
                        "hierarchicalDocumentSymbolSupport": True,
                    },
                },
            },
        }

    @staticmethod
    def _get_configuration_value(section: str) -> Any:
        """
        :param section: the name of a configuration section which the server requests
        :return: the value of the section; None for the server's default
        """
        if section.startswith(("dotnet", "csharp")):
            if any(keyword in section for keyword in ("enable", "show", "suppress", "navigate")):
                return False
            if "scope" in section:
                return "openFiles"

        match section:
            case "dotnet_member_insertion_location":
                return "with_other_members_of_the_same_kind"
            case "dotnet_property_generation_behavior":
                return "prefer_throwing_properties"
            case "tab_width" | "indent_size":
                return 4
            case "insert_final_newline":
                return True
            case _:
                return None

    def _start_server(self) -> None:
        indexing_complete = threading.Event()
        restored_packages_watcher = _RestoredPackagesWatcher()

        def do_nothing(params: dict) -> None:
            return

        def window_log_message(msg: dict) -> None:
            """Log messages from the language server."""
            message_text = msg.get("message", "")
            level = msg.get("type", 4)  # Default to Log level

            # Map LSP message types to Python logging levels
            level_map = {1: logging.ERROR, 2: logging.WARNING, 3: logging.INFO, 4: logging.DEBUG}  # Error  # Warning  # Info  # Log

            log.log(level_map.get(level, logging.DEBUG), f"LSP: {message_text}")

            # workspace/projectInitializationComplete (below) fires too early on a project
            # *re*-open to signal reload completion; this log line is the reliable one.
            if "Completed (re)load of all projects" in message_text:
                handle_projects_loaded()

        def handle_projects_loaded() -> None:
            """Have projects which were restored while loading loaded again, now with their packages."""
            changes = restored_packages_watcher.pop_changes()
            if changes:
                log.info("Reloading %d project(s) after their packages were restored", len(changes))
                self._project_reload_complete.clear()
                self.server.notify.did_change_watched_files({"changes": changes})
            else:
                self._project_reload_complete.set()

        def handle_progress(params: dict) -> None:
            """Handle progress notifications from the language server."""
            token = params.get("token", "")
            value = params.get("value", {})

            # Log raw progress for debugging
            log.debug(f"Progress notification received: {params}")

            # Handle different progress notification types
            kind = value.get("kind")

            if kind == "begin":
                title = value.get("title", "Operation in progress")
                message = value.get("message", "")
                percentage = value.get("percentage")

                if percentage is not None:
                    log.debug(f"Progress [{token}]: {title} - {message} ({percentage}%)")
                else:
                    log.info(f"Progress [{token}]: {title} - {message}")

            elif kind == "report":
                message = value.get("message", "")
                percentage = value.get("percentage")

                if percentage is not None:
                    log.info(f"Progress [{token}]: {message} ({percentage}%)")
                elif message:
                    log.info(f"Progress [{token}]: {message}")

            elif kind == "end":
                message = value.get("message", "Operation completed")
                log.info(f"Progress [{token}]: {message}")

        def handle_workspace_configuration(params: dict) -> list:
            """Handle workspace/configuration requests from the server."""
            return [self._get_configuration_value(item.get("section", "")) for item in params.get("items", [])]

        def handle_work_done_progress_create(params: dict) -> None:
            """Handle work done progress create requests."""
            # Just acknowledge the request
            return

        def handle_register_capability(params: dict) -> None:
            """Handle client/registerCapability requests."""
            restored_packages_watcher.handle_registration(params)

        def handle_project_needs_restore(params: dict) -> None:
            return

        def handle_workspace_indexing_complete(params: dict) -> None:
            indexing_complete.set()

        # Set up notification handlers
        self.server.on_notification("window/logMessage", window_log_message)
        self.server.on_notification("$/progress", handle_progress)
        self.server.on_notification("textDocument/publishDiagnostics", do_nothing)
        self.server.on_notification("workspace/projectInitializationComplete", handle_workspace_indexing_complete)
        self.server.on_request("workspace/configuration", handle_workspace_configuration)
        self.server.on_request("window/workDoneProgress/create", handle_work_done_progress_create)
        self.server.on_request("client/registerCapability", handle_register_capability)
        self.server.on_request("workspace/_roslyn_projectNeedsRestore", handle_project_needs_restore)

        log.info("Starting Microsoft.CodeAnalysis.LanguageServer process for %s", self._language_name)

        try:
            self.server.start()
        except Exception as e:
            raise SolidLSPException(f"Failed to start {self._language_name} language server: {e}") from e

        # Send initialization
        initialize_params = self._create_initialize_params()

        log.info("Sending initialize request to language server")
        try:
            init_response = self.server.send.initialize(initialize_params)
            log.info(f"Received initialize response: {init_response}")
        except Exception as e:
            raise SolidLSPException(
                f"Failed to initialize {self._language_name} language server for {self.repository_root_path}: {e}"
            ) from e

        # Apply diagnostic capabilities
        self._force_pull_diagnostics(init_response)

        # Verify required capabilities
        capabilities = init_response.get("capabilities", {})
        required_capabilities = [
            "textDocumentSync",
            "definitionProvider",
            "referencesProvider",
            "documentSymbolProvider",
        ]
        missing = [cap for cap in required_capabilities if cap not in capabilities]
        if missing:
            raise RuntimeError(
                f"Language server is missing required capabilities: {', '.join(missing)}. "
                "Initialization failed. Please ensure the correct version of Microsoft.CodeAnalysis.LanguageServer is installed and the .NET runtime is working."
            )

        # Complete initialization
        self.server.notify.initialized({})

        # Open solution and project files
        self._open_solution_and_projects()

        log.info(
            "Microsoft.CodeAnalysis.LanguageServer initialized and ready\n"
            "Waiting for language server to index project files...\n"
            "This may take a while for large projects"
        )

        if indexing_complete.wait(30):  # Wait up to 30 seconds for indexing
            log.info("Indexing complete")
        else:
            log.warning("Timeout waiting for indexing to complete, proceeding anyway")

        # projects which were restored during indexing are reloaded, before which their references are unresolved
        if not self._project_reload_complete.wait(30):
            log.warning("Timeout waiting for restored projects to be reloaded, proceeding anyway")

    def _force_pull_diagnostics(self, init_response: dict | InitializeResult) -> None:
        """
        Apply the diagnostic capabilities hack.
        Forces the server to support pull diagnostics.
        """
        raw_capabilities = init_response.get("capabilities")
        if not isinstance(raw_capabilities, dict):
            return
        capabilities: dict[str, Any] = cast(dict[str, Any], raw_capabilities)
        diagnostic_provider: Any = capabilities.get("diagnosticProvider")
        if diagnostic_provider is None:
            diagnostic_provider = {}
            capabilities["diagnosticProvider"] = diagnostic_provider

        # Add the diagnostic capabilities hack
        if isinstance(diagnostic_provider, dict):
            diagnostic_provider.update(
                {
                    "interFileDependencies": True,
                    "workDoneProgress": True,
                    "workspaceDiagnostics": True,
                }
            )
            self.server.server_capabilities = dict(capabilities)
            log.debug("Applied diagnostic capabilities hack")

    def _find_solution_and_projects(self) -> tuple[str | None, list[str]]:
        """
        Paths matched by the configured ignore patterns (e.g. from .gitignore) are neither traversed nor returned.
        Vendored, third-party and sample trees routinely contain project files that the language
        server cannot restore or build. Each one costs a project load on every server start, and
        the resulting restore failures bury the diagnostics of the projects the user cares about.

        :return: the path of the solution file which is closest to the root, if any, and the paths of all project files
        """

        def is_ignored_path(relative_path: str) -> bool:
            return match_path(relative_path, self.get_ignore_spec(), root_path=self.repository_root_path)

        solution_file: str | None = None
        project_files: list[str] = []
        for path in breadth_first_file_scan(self.repository_root_path, is_ignored_path):
            if path.endswith(self._SOLUTION_FILE_SUFFIXES):
                solution_file = solution_file or path
            elif path.endswith(self._project_file_suffixes):
                project_files.append(path)
        return solution_file, project_files

    def _open_solution_and_projects(self) -> None:
        """
        Has the server load the solution and all projects.
        """
        solution_file, project_files = self._find_solution_and_projects()
        if solution_file is None and not project_files:
            log.warning("Found neither a solution nor a project file (%s) to open", "/".join(self._project_file_suffixes))

        if solution_file is not None:
            self.server.notify.send_notification("solution/open", {"solution": PathUtils.path_to_uri(solution_file)})
            log.debug(f"Opened solution file: {solution_file}")
        self._open_projects(project_files)

    def _open_projects(self, project_files: Sequence[str]) -> None:
        if project_files:
            self.server.notify.send_notification("project/open", {"projects": [PathUtils.path_to_uri(path) for path in project_files]})
            self._opened_project_files.update(project_files)
            log.debug(f"Opened project files: {project_files}")

    @override
    def notify_files_created(self, relative_file_paths: Sequence[str]) -> None:
        """
        The server determines which files belong to a project when it loads the project. Until the project is loaded
        again, it analyzes a file which was added since then as a standalone document. Whether the creation of a file
        itself makes the server load the project again depends on the server's version, whereas a change to the project
        file always does. Projects which were added along with the files are opened.
        """
        created_paths = [Path(self.repository_root_path, relative_path) for relative_path in relative_file_paths]
        _, project_files = self._find_solution_and_projects()
        added_projects = [path for path in project_files if path not in self._opened_project_files]
        extended_projects = [
            path
            for path in project_files
            if path in self._opened_project_files and any(created.is_relative_to(Path(path).parent) for created in created_paths)
        ]
        if not added_projects and not extended_projects:
            return

        # have the projects loaded before any of the files is opened
        self._project_reload_complete.clear()
        self._open_projects(added_projects)
        if extended_projects:
            changes: list[FileEvent] = [{"uri": Path(path).as_uri(), "type": FileChangeType.Changed} for path in extended_projects]
            self.server.notify.did_change_watched_files({"changes": changes})
        if not self._project_reload_complete.wait(30):
            log.warning("Timeout waiting for project reload after new file(s) were created: %s", list(relative_file_paths))
