"""
MATLAB language server integration using the maintained MATLAB Language Server fork.

Architecture:
    This module launches a Node.js-based MATLAB Language Server configured via
    ``ls_specific_settings.matlab.server_script`` and validates exact agreement on
    ``experimental.matlabAnalysisProtocol`` v3 during LSP initialization. The server
    spawns a local MATLAB session to perform semantic analysis, diagnostics, and
    cross-file refactoring.

    Flow: Serena -> Node.js Maintained LSP Server -> MATLAB Process -> Code Analysis

Requirements:
    - MATLAB R2021b or later installed and licensed (``MATLAB_PATH`` or ``matlab_path``)
    - Node.js installed on PATH
    - ``ls_specific_settings.matlab.server_script`` pointing to the built maintained server entry script
"""
# SPDX-License-Identifier: MIT

import glob
import hashlib
import logging
import os
import pathlib
import platform
import re
import shutil
import threading
from collections import deque
from dataclasses import dataclass
from typing import Any, ClassVar, Literal, cast

from serena.util.file_system import is_symlink_or_junction
from solidlsp import ls_types
from solidlsp.ls import (
    CatalogSymbolRecord,
    DefinitionCandidate,
    DefinitionLocationsResult,
    DefinitionResolutionStatus,
    DroppedReferenceLocation,
    ExternalDefinitionTarget,
    FieldPathCategoryResult,
    FieldPathCompletenessStatus,
    FieldPathOccurrence,
    FieldPathQueryInfo,
    FieldPathUnresolvedCandidate,
    FieldPathUsagesResult,
    FreshnessResult,
    HierarchyCycleInfo,
    ImplementationCompletenessStatus,
    ImplementationLocationsResult,
    LanguageServerDependencyProvider,
    LSPFileBuffer,
    MutationPlanToken,
    MutationSyncResult,
    OutgoingCallerInfo,
    OutgoingCallsCompletenessStatus,
    OutgoingCallsResult,
    OutgoingExternalCallee,
    OutgoingUnresolvedCall,
    OutgoingWorkspaceCallee,
    ReferenceCompletenessStatus,
    ReferenceLocationsResult,
    ReferenceSymbolScope,
    SafeDeletePlanResult,
    SolidLanguageServer,
    StaleSymbolSourceError,
    StructFieldConsumption,
    StructFieldPresence,
    StructShapeFieldNode,
    StructShapeQueryInfo,
    StructShapeResult,
    StructShapeSite,
    SymbolBody,
    SymbolMatchMode,
    SymbolQuery,
    SymbolQueryAllSelector,
    SymbolQueryCompletenessStatus,
    SymbolQueryNamePathSelector,
    SymbolQueryPathSegment,
    SymbolQueryQualifiedNameSelector,
    SymbolQueryResult,
    SymbolQuerySelector,
    SymbolSourceRevision,
    UnresolvedReferenceCandidate,
    UnresolvedSuperclassInfo,
    WorkspaceEditPlan,
)
from solidlsp.ls_config import LanguageServerConfig
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.ls_utils import PathUtils, TextUtils
from solidlsp.lsp_protocol_handler.lsp_constants import LSPConstants
from solidlsp.lsp_protocol_handler.lsp_types import DocumentSymbol, LSPErrorCodes, SymbolInformation
from solidlsp.lsp_protocol_handler.server import LSPError
from solidlsp.settings import SolidLSPSettings

log = logging.getLogger(__name__)

# Environment variable for MATLAB installation path
MATLAB_PATH_ENV_VAR = "MATLAB_PATH"


class MatlabLanguageServer(SolidLanguageServer):
    """
    MATLAB-specific instantiation of :class:`SolidLanguageServer` targeting the maintained
    MATLAB Language Server protocol (``experimental.matlabAnalysisProtocol`` v3).

    Requirements:
        - MATLAB R2021b or later installed on the system
        - Node.js installed on PATH
        - ``ls_specific_settings["matlab"]["server_script"]`` configured to the built server entry script

    Supported entries in ``ls_specific_settings["matlab"]``:
        - ``server_script`` (required): Absolute path to the maintained MATLAB Language Server script
          (e.g. ``/path/to/MATLAB-language-server/out/index.js``; leading ``~`` is expanded).
        - ``matlab_path`` (optional): Path to MATLAB installation directory (overrides ``MATLAB_PATH``
          and auto-detection; leading ``~`` is expanded).
        - ``index_workspace`` (optional, default ``True``): Boolean controlling MATLAB workspace
          indexing for cross-file analysis and mutation operations.
    """

    @dataclass(frozen=True)
    class _MatlabAnalysisProtocolSession:
        """Validated maintained MATLAB analysis protocol session."""

        PROTOCOL_KEY: ClassVar[str] = "matlabAnalysisProtocol"
        PROTOCOL_VERSION: ClassVar[int] = 3

        version: int
        index_workspace: bool

        @classmethod
        def client_experimental_capabilities(cls) -> dict[str, dict[str, int]]:
            return {cls.PROTOCOL_KEY: {"version": cls.PROTOCOL_VERSION}}

        @classmethod
        def from_initialize_response(
            cls,
            init_response: object,
            *,
            index_workspace: bool,
        ) -> "MatlabLanguageServer._MatlabAnalysisProtocolSession":
            # validate local session flag
            if type(index_workspace) is not bool:
                raise ValueError(f"ls_specific_settings.matlab.index_workspace must be a boolean; got {index_workspace!r}")

            # validate top-level LSP initialize result shape
            if not isinstance(init_response, dict):
                raise SolidLSPException(f"Invalid MATLAB initialize response: expected object, got {type(init_response).__name__}.")
            init_dict = cast(dict[str, Any], init_response)
            raw_capabilities = init_dict.get("capabilities")
            if not isinstance(raw_capabilities, dict):
                raise SolidLSPException("Invalid MATLAB initialize response: missing 'capabilities' object.")
            capabilities = cast(dict[str, Any], raw_capabilities)

            # validate textDocumentSync (numeric Full/Incremental or TextDocumentSyncOptions object)
            sync = capabilities.get("textDocumentSync")
            sync_dict = cast(dict[str, Any], sync) if isinstance(sync, dict) else None
            valid_sync = (type(sync) is int and sync in (1, 2)) or (
                sync_dict is not None
                and type(sync_dict.get("change")) is int
                and sync_dict["change"] in (1, 2)
                and sync_dict.get("openClose") is not False
            )
            if not valid_sync:
                raise SolidLSPException(f"MATLAB language server does not advertise valid Full or Incremental textDocumentSync: {sync!r}.")

            # validate exact experimental.matlabAnalysisProtocol v3 agreement
            raw_experimental = capabilities.get("experimental")
            if not isinstance(raw_experimental, dict) or cls.PROTOCOL_KEY not in raw_experimental:
                raise SolidLSPException(
                    f"Connected MATLAB language server does not support required experimental.{cls.PROTOCOL_KEY} "
                    f"v{cls.PROTOCOL_VERSION}. Point ls_specific_settings.matlab.server_script to a built maintained server."
                )
            experimental = cast(dict[str, Any], raw_experimental)
            raw_protocol_cap = experimental[cls.PROTOCOL_KEY]
            if not isinstance(raw_protocol_cap, dict) or set(raw_protocol_cap.keys()) != {"version"}:
                raise SolidLSPException(
                    f"Connected MATLAB language server returned malformed experimental.{cls.PROTOCOL_KEY}: {raw_protocol_cap!r}; "
                    f"expected {{'version': {cls.PROTOCOL_VERSION}}}."
                )
            protocol_cap = cast(dict[str, Any], raw_protocol_cap)
            version = protocol_cap.get("version")
            if type(version) is not int or version != cls.PROTOCOL_VERSION:
                raise SolidLSPException(
                    f"Connected MATLAB language server returned unsupported experimental.{cls.PROTOCOL_KEY} "
                    f"version {version!r}; expected exact version {cls.PROTOCOL_VERSION}."
                )

            # validate required standard LSP capabilities of the maintained contract
            if not isinstance(capabilities.get("diagnosticProvider"), dict):
                raise SolidLSPException(
                    f"Connected MATLAB language server accepted experimental.{cls.PROTOCOL_KEY} v{cls.PROTOCOL_VERSION} "
                    "but did not advertise diagnosticProvider options."
                )
            hover_cap = capabilities.get("hoverProvider")
            if hover_cap is not True and not isinstance(hover_cap, dict):
                raise SolidLSPException(
                    f"Connected MATLAB language server accepted experimental.{cls.PROTOCOL_KEY} v{cls.PROTOCOL_VERSION} "
                    "but did not advertise hoverProvider."
                )
            doc_sym_cap = capabilities.get("documentSymbolProvider")
            if doc_sym_cap is not True and not isinstance(doc_sym_cap, dict):
                raise SolidLSPException(
                    f"Connected MATLAB language server accepted experimental.{cls.PROTOCOL_KEY} v{cls.PROTOCOL_VERSION} "
                    "but did not advertise documentSymbolProvider."
                )

            return cls(version=cls.PROTOCOL_VERSION, index_workspace=index_workspace)

    @staticmethod
    def _parse_index_workspace_setting(custom_settings: SolidLSPSettings.CustomLSSettings | None) -> bool:
        """Validate and return ``index_workspace`` from MATLAB custom settings (default ``True``)."""
        if custom_settings is None:
            return True
        raw_settings = custom_settings.settings
        if not isinstance(raw_settings, dict):
            raise ValueError(f"ls_specific_settings.matlab must be a mapping; got {type(raw_settings).__name__}.")
        if "index_workspace" not in raw_settings:
            return True
        val = custom_settings.get("index_workspace")
        if type(val) is not bool:
            raise ValueError(f"ls_specific_settings.matlab.index_workspace must be a boolean; got {val!r}.")
        return val

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings):
        """
        Creates a MatlabLanguageServer instance. This class is not meant to be instantiated directly.
        Use LanguageServer.create() instead.
        """
        super().__init__(
            config,
            repository_root_path,
            None,
            "matlab",
            solidlsp_settings,
            cache_version_raw_document_symbols=3,
        )

        assert isinstance(self._dependency_provider, self.DependencyProvider)
        self._matlab_path = self._dependency_provider.get_matlab_path()

        self.server_ready = threading.Event()
        self._protocol_session: MatlabLanguageServer._MatlabAnalysisProtocolSession | None = None

    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return self.DependencyProvider(self._custom_settings, self._ls_resources_dir)

    class DependencyProvider(LanguageServerDependencyProvider):
        _ALLOWED_SETTINGS: ClassVar[frozenset[str]] = frozenset(
            {"server_script", "matlab_path", "index_workspace", "initializationOptions"}
        )
        _OBSOLETE_SETTINGS: ClassVar[frozenset[str]] = frozenset({"matlab_extension_version"})

        def __init__(self, custom_settings: SolidLSPSettings.CustomLSSettings, ls_resources_dir: str):
            super().__init__(custom_settings, ls_resources_dir)
            self._matlab_path: str | None = None

        def _validate_and_resolve_server_script(self) -> str:
            """Validate MATLAB settings and return the normalized absolute ``server_script`` path."""
            raw_settings = self._custom_settings.settings
            if not isinstance(raw_settings, dict):
                raise ValueError(f"ls_specific_settings.matlab must be a mapping; got {type(raw_settings).__name__}.")

            # reject obsolete settings before checking missing required settings
            for obsolete_key in sorted(self._OBSOLETE_SETTINGS):
                if obsolete_key in raw_settings:
                    raise ValueError(
                        f"Obsolete MATLAB setting '{obsolete_key}' is not supported. "
                        "Configure 'ls_specific_settings.matlab.server_script' to the built maintained "
                        "MATLAB Language Server entry script (e.g. out/index.js)."
                    )

            # reject unrecognized keys
            unknown_keys = sorted(set(raw_settings.keys()) - self._ALLOWED_SETTINGS)
            if unknown_keys:
                raise ValueError(
                    f"Unsupported MATLAB setting(s) in ls_specific_settings.matlab: {', '.join(unknown_keys)}. "
                    "Supported settings: server_script, matlab_path, index_workspace."
                )

            # validate optional settings eagerly
            MatlabLanguageServer._parse_index_workspace_setting(self._custom_settings)
            if "initializationOptions" in raw_settings and raw_settings["initializationOptions"] is not None:
                if not isinstance(raw_settings["initializationOptions"], dict):
                    raise ValueError(
                        "ls_specific_settings.matlab.initializationOptions must be a mapping; "
                        f"got {type(raw_settings['initializationOptions']).__name__}."
                    )
            if "matlab_path" in raw_settings and raw_settings["matlab_path"] is not None:
                raw_matlab_path = raw_settings["matlab_path"]
                if not isinstance(raw_matlab_path, str) or not raw_matlab_path.strip():
                    raise ValueError(f"ls_specific_settings.matlab.matlab_path must be a non-empty string path; got {raw_matlab_path!r}.")

            # validate required server_script path
            raw_script = self._custom_settings.get("server_script")
            if not isinstance(raw_script, str) or not raw_script.strip():
                raise ValueError(
                    "MATLAB language server requires 'ls_specific_settings.matlab.server_script' to be set to the "
                    "absolute path of the built maintained MATLAB Language Server entry script (e.g. out/index.js)."
                )
            expanded_script = os.path.expanduser(raw_script)
            if not os.path.isabs(expanded_script):
                raise ValueError(f"ls_specific_settings.matlab.server_script must be an absolute path; got relative path {raw_script!r}.")
            normalized_script = os.path.normpath(expanded_script)
            if not os.path.exists(normalized_script):
                raise ValueError(f"Configured MATLAB language server script does not exist: {normalized_script}")
            if not os.path.isfile(normalized_script):
                raise ValueError(
                    f"Configured MATLAB language server script must be a file (e.g. out/index.js), not a directory: {normalized_script}"
                )
            return normalized_script

        @staticmethod
        def _find_matlab_installation() -> str:
            """
            Find MATLAB installation path.

            Search order:
                1. MATLAB_PATH environment variable
                2. Common installation locations based on platform

            Returns:
                Path to MATLAB installation directory.

            Raises:
                RuntimeError: If MATLAB installation is not found.

            """
            # Check environment variable first
            matlab_path = os.environ.get(MATLAB_PATH_ENV_VAR)
            if matlab_path and os.path.isdir(matlab_path):
                log.info(f"Using MATLAB from environment variable {MATLAB_PATH_ENV_VAR}: {matlab_path}")
                return matlab_path

            system = platform.system()

            if system == "Darwin":  # macOS
                # Check common macOS locations
                search_patterns = [
                    "/Applications/MATLAB_*.app",
                    "/Volumes/*/Applications/MATLAB_*.app",
                    os.path.expanduser("~/Applications/MATLAB_*.app"),
                ]
                for pattern in search_patterns:
                    matches = sorted(glob.glob(pattern), reverse=True)  # Newest version first
                    for match in matches:
                        if os.path.isdir(match):
                            log.info(f"Found MATLAB installation: {match}")
                            return match

            elif system == "Windows":
                # Check common Windows locations
                search_patterns = [
                    "C:\\Program Files\\MATLAB\\R*",
                    "C:\\Program Files (x86)\\MATLAB\\R*",
                ]
                for pattern in search_patterns:
                    matches = sorted(glob.glob(pattern), reverse=True)
                    for match in matches:
                        if os.path.isdir(match):
                            log.info(f"Found MATLAB installation: {match}")
                            return match

            elif system == "Linux":
                # Check common Linux locations
                search_patterns = [
                    "/usr/local/MATLAB/R*",
                    "/opt/MATLAB/R*",
                    os.path.expanduser("~/MATLAB/R*"),
                ]
                for pattern in search_patterns:
                    matches = sorted(glob.glob(pattern), reverse=True)
                    for match in matches:
                        if os.path.isdir(match):
                            log.info(f"Found MATLAB installation: {match}")
                            return match

            raise RuntimeError(
                f"MATLAB installation not found. Set the {MATLAB_PATH_ENV_VAR} environment variable "
                "to your MATLAB installation directory (e.g., /Applications/MATLAB_R2024b.app on macOS, "
                "C:\\Program Files\\MATLAB\\R2024b on Windows, or /usr/local/MATLAB/R2024b on Linux)."
            )

        def get_matlab_path(self) -> str:
            """Get MATLAB path from settings or auto-detect."""
            if self._matlab_path is not None:
                return self._matlab_path

            raw_matlab_path = self._custom_settings.get("matlab_path")
            if raw_matlab_path is not None:
                if not isinstance(raw_matlab_path, str) or not raw_matlab_path.strip():
                    raise ValueError(f"ls_specific_settings.matlab.matlab_path must be a non-empty string path; got {raw_matlab_path!r}.")
                matlab_path = os.path.normpath(os.path.expanduser(raw_matlab_path))
            else:
                matlab_path = self._find_matlab_installation()

            # Verify MATLAB path exists
            if not os.path.isdir(matlab_path):
                raise RuntimeError(f"MATLAB installation directory does not exist: {matlab_path}")

            log.info(f"Using MATLAB installation: {matlab_path}")

            self._matlab_path = matlab_path
            return matlab_path

        def create_launch_command(self) -> list[str]:
            # validate server configuration before checking external runtime binaries
            server_script = self._validate_and_resolve_server_script()

            # verify node is installed
            node_path = shutil.which("node")
            if node_path is None:
                raise RuntimeError("Node.js is not installed or isn't in PATH. Please install Node.js and try again.")

            return [node_path, server_script, "--stdio"]

        def create_launch_command_env(self) -> dict[str, str]:
            return {
                "MATLAB_INSTALL_PATH": self.get_matlab_path(),
            }

    def _create_base_initialize_params(self) -> dict:
        """Return the initialize params for the MATLAB Language Server."""
        initialize_params = {
            "locale": "en",
            "capabilities": {
                "textDocument": {
                    "synchronization": {"didSave": True, "dynamicRegistration": True},
                    "completion": {
                        "dynamicRegistration": True,
                        "completionItem": {"snippetSupport": True},
                    },
                    "definition": {"dynamicRegistration": True},
                    "implementation": {"dynamicRegistration": True},
                    "references": {"dynamicRegistration": True},
                    "documentSymbol": {
                        "dynamicRegistration": True,
                        "hierarchicalDocumentSymbolSupport": True,
                        "symbolKind": {"valueSet": list(range(1, 27))},
                    },
                    "hover": {"dynamicRegistration": True, "contentFormat": ["markdown", "plaintext"]},
                    "signatureHelp": {"dynamicRegistration": True},
                    "codeAction": {"dynamicRegistration": True},
                    "formatting": {"dynamicRegistration": True},
                    "rename": {"dynamicRegistration": True, "prepareSupport": True},
                    "diagnostic": {"dynamicRegistration": False, "relatedDocumentSupport": False},
                    "publishDiagnostics": {"relatedInformation": True},
                },
                "workspace": {
                    "workspaceFolders": True,
                    "configuration": True,
                    "didChangeConfiguration": {"dynamicRegistration": True},
                    "didChangeWatchedFiles": {"dynamicRegistration": True},
                    "symbol": {"dynamicRegistration": True},
                    "workspaceEdit": {
                        "documentChanges": True,
                        "resourceOperations": ["delete", "rename"],
                        "failureHandling": "transactional",
                    },
                },
                "general": {
                    "staleRequestSupport": {
                        "cancel": False,
                        "retryOnContentModified": [
                            "matlab/definitionWithStatus",
                            "matlab/referencesWithStatus",
                            "matlab/implementationsWithStatus",
                            "matlab/fieldPathUsagesWithStatus",
                            "matlab/structShapeWithStatus",
                            "matlab/outgoingCallsWithStatus",
                            "matlab/querySymbols",
                            "matlab/renameWithStatus",
                            "matlab/safeDelete",
                            "matlab/validatePlanFreshness",
                            "matlab/syncAfterWorkspaceMutation",
                        ],
                    },
                },
                "experimental": self._MatlabAnalysisProtocolSession.client_experimental_capabilities(),
            },
        }
        return initialize_params

    def _require_protocol_session(self) -> _MatlabAnalysisProtocolSession:
        """Return the active validated protocol session or raise if the server is not ready."""
        if not self.server_started:
            raise SolidLSPException("Language Server not started")
        session = getattr(self, "_protocol_session", None)
        if session is None:
            raise SolidLSPException("MATLAB analysis protocol session is not ready.")
        return session

    def _is_pull_diagnostics_authoritative(self) -> bool:
        """Pull diagnostics from the maintained MATLAB server are authoritative on their own."""
        return True

    def strips_utf8_bom_in_document_positions(self) -> bool:
        """MATLAB LS strips leading UTF-8 BOMs when normalizing MATLAB source text."""
        return True

    def _is_index_workspace_enabled(self) -> bool:
        """Whether workspace indexing is enabled on the active MATLAB protocol session."""
        session = getattr(self, "_protocol_session", None)
        return session is not None and session.index_workspace

    @classmethod
    def supports_implementation_request(cls) -> bool:
        return True

    def supports_implementation_request_for_server(self) -> bool:
        """Implementation lookup requires enabled workspace indexing on the active MATLAB session."""
        return self._is_index_workspace_enabled()

    def get_unsupported_implementation_reason(self) -> str:
        if getattr(self, "_protocol_session", None) is None:
            return "MATLAB analysis protocol session is not ready."
        return "MATLAB workspace indexing (index_workspace) is disabled; find_implementations is unavailable."

    def supports_struct_shape_for_server(self) -> bool:
        """Struct shape lookup requires enabled workspace indexing on the active MATLAB session."""
        return self._is_index_workspace_enabled()

    def get_unsupported_struct_shape_reason(self) -> str:
        if getattr(self, "_protocol_session", None) is None:
            return "MATLAB analysis protocol session is not ready."
        return "MATLAB workspace indexing (index_workspace) is disabled; get_struct_shape is unavailable."

    def supports_authoritative_symbol_query(self) -> bool:
        """Whether this MATLAB server session owns authoritative symbol catalog queries."""
        return self.server_started and getattr(self, "_protocol_session", None) is not None

    def _get_ordered_ignored_paths(self) -> list[str]:
        """Return ordered repository-root-relative ignore patterns for MLS workspace discovery."""
        config = getattr(self, "config", None)
        ignored_paths = getattr(config, "ignored_paths", None) if config is not None else None
        if not ignored_paths:
            return []
        return [str(pattern) for pattern in ignored_paths]

    def supports_reference_diagnostics(self) -> bool:
        """Reference-wide diagnostics require enabled workspace indexing on the active MATLAB session."""
        return self._is_index_workspace_enabled()

    def include_file_and_section_reference_diagnostics(self) -> bool:
        """Retain MATLAB plain script (File) and %% section (Module) callers during reference diagnostics."""
        return True

    def _get_wait_time_for_cross_file_referencing(self) -> float:
        """Maintained MATLAB protocol provides explicit indexing barriers without startup sleep."""
        return 0.0

    class _MatlabDefinitionWithStatusRequest(SolidLanguageServer.DefinitionLocationRequest):
        def __init__(self, language_server: "MatlabLanguageServer", relative_file_path: str, line: int, column: int) -> None:
            super().__init__(language_server, relative_file_path, line, column, request_name="matlab/definitionWithStatus")
            self.enforce_workspace_containment = True
            self.status: DefinitionResolutionStatus = "resolved"
            self.reason: str | None = None
            self.external_target: ExternalDefinitionTarget | None = None
            self.candidates: list[DefinitionCandidate] = []

        def send_request(self) -> object | None:
            return self.language_server.server.send_request(
                "matlab/definitionWithStatus",
                {
                    "textDocument": {"uri": self.language_server._resolve_file_uri(self.relative_file_path)},
                    "position": {"line": self.line, "character": self.column},
                },
            )

        @classmethod
        def _parse_external_target(cls, value: object) -> ExternalDefinitionTarget:
            if not isinstance(value, dict):
                raise SolidLSPException("Invalid matlab/definitionWithStatus response: 'externalTarget' must be an object")
            item = cast(dict[str, Any], value)
            qualified_name = item.get("qualifiedName")
            if not isinstance(qualified_name, str) or not qualified_name:
                raise SolidLSPException(
                    f"Invalid matlab/definitionWithStatus response: externalTarget.qualifiedName must be a non-empty string in {item!r}"
                )
            uri = item.get("uri")
            if uri is not None and not isinstance(uri, str):
                raise SolidLSPException("Invalid matlab/definitionWithStatus response: externalTarget.uri must be a string")
            fs_path = item.get("fsPath")
            if fs_path is not None and not isinstance(fs_path, str):
                raise SolidLSPException("Invalid matlab/definitionWithStatus response: externalTarget.fsPath must be a string")
            kind = item.get("kind")
            if kind is not None and not isinstance(kind, str):
                raise SolidLSPException("Invalid matlab/definitionWithStatus response: externalTarget.kind must be a string")
            return ExternalDefinitionTarget(
                qualified_name=qualified_name,
                uri=uri,
                fs_path=fs_path,
                kind=kind,
            )

        @classmethod
        def _parse_candidates(cls, value: object) -> list[DefinitionCandidate]:
            if not isinstance(value, list):
                raise SolidLSPException("Invalid matlab/definitionWithStatus response: 'candidates' must be a list")
            parsed: list[DefinitionCandidate] = []
            for raw_item in value:
                if not isinstance(raw_item, dict):
                    raise SolidLSPException("Invalid matlab/definitionWithStatus response: candidate must be an object")
                item = cast(dict[str, Any], raw_item)
                label = item.get("label")
                if not isinstance(label, str) or not label:
                    raise SolidLSPException(f"Invalid matlab/definitionWithStatus response: malformed candidate {item!r}")
                uri = item.get("uri")
                if uri is not None and not isinstance(uri, str):
                    raise SolidLSPException("Invalid matlab/definitionWithStatus response: candidate.uri must be a string")
                cand_range: ls_types.Range | None = None
                if "range" in item and item["range"] is not None:
                    cand_range = MatlabLanguageServer._MatlabReferencesWithStatusRequest._validate_lsp_range(
                        item["range"], "candidates", rpc_name="matlab/definitionWithStatus"
                    )
                parsed.append(DefinitionCandidate(label=label, uri=uri, range=cand_range))
            return parsed

        def normalize_response(self, response: object | None) -> list[ls_types.Location]:
            if not isinstance(response, dict):
                raise SolidLSPException(f"Invalid matlab/definitionWithStatus response (expected object, got {type(response).__name__})")
            payload = cast(dict[str, Any], response)

            raw_locations = payload.get("locations")
            if not isinstance(raw_locations, list):
                raise SolidLSPException("Invalid matlab/definitionWithStatus response: 'locations' must be a list")

            raw_status = payload.get("status")
            if raw_status not in ("resolved", "external", "ambiguous", "unsupported", "not_found"):
                raise SolidLSPException(f"Invalid matlab/definitionWithStatus response: unsupported status {raw_status!r}")
            self.status = cast(DefinitionResolutionStatus, raw_status)

            if "reason" in payload and payload["reason"] is not None:
                raw_reason = payload["reason"]
                if not isinstance(raw_reason, str) or not raw_reason:
                    raise SolidLSPException("Invalid matlab/definitionWithStatus response: 'reason' must be a non-empty string")
                self.reason = raw_reason
            else:
                self.reason = None

            if "externalTarget" in payload and payload["externalTarget"] is not None:
                self.external_target = self._parse_external_target(payload["externalTarget"])
            else:
                self.external_target = None

            has_candidates_field = "candidates" in payload and payload["candidates"] is not None
            if has_candidates_field:
                self.candidates = self._parse_candidates(payload["candidates"])
            else:
                self.candidates = []

            # Structurally validate every raw location item regardless of status (including `external`)
            validated_items: list[dict[str, Any]] = []
            for raw_item in raw_locations:
                if not isinstance(raw_item, dict):
                    raise SolidLSPException(f"Invalid matlab/definitionWithStatus response: malformed location item {raw_item!r}")
                item = cast(dict[str, Any], raw_item)
                if not isinstance(item.get(LSPConstants.URI), str):
                    raise SolidLSPException(f"Invalid matlab/definitionWithStatus response: location uri must be a string in {item!r}")
                MatlabLanguageServer._MatlabReferencesWithStatusRequest._validate_lsp_range(
                    item.get(LSPConstants.RANGE), "locations", rpc_name="matlab/definitionWithStatus"
                )
                validated_items.append(item)

            # Enforce strict cross-field invariants (externalTarget exclusive to 'external';
            # candidates exclusive to 'ambiguous')
            if self.external_target is not None and self.status != "external":
                raise SolidLSPException(
                    f"Invalid matlab/definitionWithStatus response: '{self.status}' status cannot carry externalTarget."
                )
            if has_candidates_field and self.status != "ambiguous":
                raise SolidLSPException(f"Invalid matlab/definitionWithStatus response: '{self.status}' status cannot carry candidates.")

            if self.status == "resolved":
                if not validated_items:
                    raise SolidLSPException("Invalid matlab/definitionWithStatus response: 'resolved' status requires locations.")
            elif self.status == "external":
                if self.external_target is None or self.reason is None:
                    raise SolidLSPException(
                        "Invalid matlab/definitionWithStatus response: 'external' status requires externalTarget and non-empty reason."
                    )
            elif self.status in ("ambiguous", "unsupported"):
                if validated_items:
                    raise SolidLSPException(f"Invalid matlab/definitionWithStatus response: '{self.status}' status cannot carry locations.")
                if self.reason is None:
                    raise SolidLSPException(
                        f"Invalid matlab/definitionWithStatus response: '{self.status}' status requires a non-empty reason."
                    )
            elif self.status == "not_found":
                if validated_items:
                    raise SolidLSPException("Invalid matlab/definitionWithStatus response: 'not_found' status cannot carry locations.")

            if self.status != "resolved":
                # External/ambiguous/unsupported/not_found never return in-repo workspace locations
                return []

            ret: list[ls_types.Location] = []
            for item in validated_items:
                if location := self.convert_location_item(cast(dict[str, object], item)):
                    ret.append(location)
            return ret

    def request_definition(self, relative_file_path: str, line: int, column: int) -> list[ls_types.Location]:
        return self.request_definition_with_status(relative_file_path, line, column).locations

    def request_definition_with_status(self, relative_file_path: str, line: int, column: int) -> DefinitionLocationsResult:
        self._require_protocol_session()
        status_request = self._MatlabDefinitionWithStatusRequest(self, relative_file_path, line, column)
        locations = status_request.execute()
        dropped = list(status_request.dropped_locations)

        if status_request.status == "resolved" and not locations:
            outside_drop = next((d for d in dropped if d.reason == "outside_repository"), None)
            if outside_drop is not None:
                ext_path = outside_drop.path
                ext_label = os.path.basename(ext_path) if ext_path else outside_drop.uri
                return DefinitionLocationsResult(
                    locations=[],
                    status="external",
                    reason=f"Symbol is declared outside the repository ({ext_path or outside_drop.uri}).",
                    external_target=ExternalDefinitionTarget(
                        qualified_name=ext_label,
                        uri=outside_drop.uri,
                        fs_path=ext_path,
                    ),
                    dropped_locations=dropped,
                )
            return DefinitionLocationsResult(
                locations=[],
                status="not_found",
                reason="Definition location was filtered out (ignored or nonexistent path).",
                dropped_locations=dropped,
            )

        return DefinitionLocationsResult(
            locations=locations,
            status=status_request.status,
            reason=status_request.reason,
            external_target=status_request.external_target,
            candidates=list(status_request.candidates),
            dropped_locations=dropped,
        )

    def _get_preferred_definition(self, definitions: list[ls_types.Location]) -> ls_types.Location:
        """
        Prefer concrete external ``@ClassName/method.m`` implementations over ``@ClassName/ClassName.m``
        prototypes when multiple locations in the same ``@ClassName`` folder are returned.
        """
        if len(definitions) <= 1:
            return definitions[0]

        def _class_folder_role(loc: ls_types.Location) -> tuple[str | None, bool]:
            rel = loc.get("relativePath") or loc.get("absolutePath")
            if not rel:
                return None, False
            p = pathlib.PurePath(rel)
            parent_name = p.parent.name
            if parent_name.startswith("@") and len(parent_name) > 1:
                class_name = parent_name[1:]
                is_classdef_file = p.stem.lower() == class_name.lower()
                return str(p.parent).lower(), is_classdef_file
            return None, False

        first_folder, first_is_classdef = _class_folder_role(definitions[0])
        if first_folder is not None and first_is_classdef:
            for candidate in definitions[1:]:
                cand_folder, cand_is_classdef = _class_folder_role(candidate)
                if cand_folder == first_folder and not cand_is_classdef:
                    return candidate

        return definitions[0]

    def _should_override_defining_symbol_with_fallback(
        self,
        definition: ls_types.Location,
        symbol: ls_types.UnifiedSymbolInformation,
    ) -> bool:
        """
        Prefer the synthesized ``SymbolKind.File`` script symbol over a leading ``%%`` section
        (``SymbolKind.Module``) when the server returned the canonical file-level script sentinel
        ``(0,0)-(0,0)``.
        """
        def_path = definition.get("relativePath")
        if not def_path or not def_path.lower().endswith(".m"):
            return False
        if symbol.get("kind") != ls_types.SymbolKind.Module:
            return False
        def_range = definition["range"]
        start = def_range["start"]
        end = def_range["end"]
        return start["line"] == 0 and start["character"] == 0 and end["line"] == 0 and end["character"] == 0

    def _fallback_defining_symbol_for_location(
        self,
        definition: ls_types.Location,
        include_body: bool = False,
    ) -> ls_types.UnifiedSymbolInformation | None:
        """
        Synthesize a ``SymbolKind.File`` symbol when the server resolves a definition to the
        canonical file-level MATLAB script sentinel ``(0,0)-(0,0)``.
        """
        def_path = definition.get("relativePath")
        if not def_path or not def_path.lower().endswith(".m"):
            return None

        # Only synthesize a File symbol for canonical file-level script targets `(0,0)-(0,0)`.
        # Variable declarations in a script always have a non-empty identifier range or non-zero start.
        def_range = definition["range"]
        start = def_range["start"]
        end = def_range["end"]
        if not (start["line"] == 0 and start["character"] == 0 and end["line"] == 0 and end["character"] == 0):
            return None

        abs_path = os.path.join(self.repository_root_path, def_path)
        if not os.path.isfile(abs_path):
            return None

        with self.open_file(def_path) as fb:
            # Use LSP/SymbolBodyFactory line semantics (`split_lines()` -> LF-normalized lines,
            # NOT Python `str.splitlines()` which breaks on U+2028/U+2029/\f/\v).
            raw_lines = fb.split_lines()
            if len(raw_lines) > 1 and raw_lines[-1] == "":
                raw_lines = raw_lines[:-1]
            end_line = max(0, len(raw_lines) - 1)
            end_char = TextUtils.codepoint_col_to_utf16_col(raw_lines[-1], len(raw_lines[-1])) if raw_lines else 0
            full_range: ls_types.Range = {
                "start": {"line": 0, "character": 0},
                "end": {"line": end_line, "character": end_char},
            }
            sym_location: ls_types.Location = {
                "uri": fb.uri,
                "range": full_range,
                "absolutePath": abs_path,
                "relativePath": def_path,
            }
            script_symbol: ls_types.UnifiedSymbolInformation = {
                "name": pathlib.Path(def_path).stem,
                "kind": ls_types.SymbolKind.File,
                "location": sym_location,
                "range": full_range,
                "selectionRange": definition["range"],
                "children": [],
                "parent": None,
            }
            if include_body:
                script_symbol["body"] = self.create_symbol_body(script_symbol)
            return script_symbol

    class _MatlabReferencesWithStatusRequest(SolidLanguageServer.ReferencesLocationRequest):
        def __init__(self, language_server: "MatlabLanguageServer", relative_file_path: str, line: int, column: int) -> None:
            super().__init__(language_server, relative_file_path, line, column)
            self.request_name = "matlab/referencesWithStatus"
            self.status: ReferenceCompletenessStatus = "complete"
            self.reason: str | None = None
            self.failed_files: list[str] = []
            self.skipped_files: list[str] = []
            self.unresolved_candidates: list[UnresolvedReferenceCandidate] = []
            self.symbol_scope: ReferenceSymbolScope = "workspace"

        def send_request(self) -> object | None:
            return self.language_server.server.send_request(
                "matlab/referencesWithStatus",
                {
                    "textDocument": {"uri": self.language_server._resolve_file_uri(self.relative_file_path)},
                    "position": {"line": self.line, "character": self.column},
                    "context": {"includeDeclaration": False},
                },
            )

        @staticmethod
        def _validate_lsp_range(value: object, context: str, *, rpc_name: str = "matlab/referencesWithStatus") -> ls_types.Range:
            if not isinstance(value, dict):
                raise SolidLSPException(f"Invalid {rpc_name} response: malformed range in {context}")
            range_dict = cast(dict[str, Any], value)
            coords: list[tuple[int, int]] = []
            for endpoint in ("start", "end"):
                pos = range_dict.get(endpoint)
                if not isinstance(pos, dict):
                    raise SolidLSPException(f"Invalid {rpc_name} response: malformed range.{endpoint} in {context}")
                pos_dict = cast(dict[str, Any], pos)
                line = pos_dict.get("line")
                character = pos_dict.get("character")
                if type(line) is not int or line < 0 or type(character) is not int or character < 0:
                    raise SolidLSPException(f"Invalid {rpc_name} response: invalid range.{endpoint} coordinates in {context}")
                coords.append((line, character))
            if coords[0] > coords[1]:
                raise SolidLSPException(f"Invalid {rpc_name} response: reversed range in {context}")
            return cast(ls_types.Range, range_dict)

        @staticmethod
        def _parse_string_list(
            value: object,
            field_name: str,
            *,
            allow_none: bool = True,
            rpc_name: str = "matlab/referencesWithStatus",
        ) -> list[str]:
            if value is None:
                if allow_none:
                    return []
                raise SolidLSPException(f"Invalid {rpc_name} response: '{field_name}' must be a list of strings")
            if not isinstance(value, list):
                raise SolidLSPException(f"Invalid {rpc_name} response: '{field_name}' must be a list of strings")
            parsed: list[str] = []
            for item in value:
                if not isinstance(item, str):
                    raise SolidLSPException(f"Invalid {rpc_name} response: '{field_name}' must be a list of strings")
                parsed.append(item)
            return parsed

        @classmethod
        def _parse_unresolved_candidates(
            cls,
            value: object,
            *,
            allow_none: bool = True,
            rpc_name: str = "matlab/referencesWithStatus",
        ) -> list[UnresolvedReferenceCandidate]:
            if value is None:
                if allow_none:
                    return []
                raise SolidLSPException(f"Invalid {rpc_name} response: 'unresolvedCandidates' must be a list")
            if not isinstance(value, list):
                raise SolidLSPException(f"Invalid {rpc_name} response: 'unresolvedCandidates' must be a list")
            parsed: list[UnresolvedReferenceCandidate] = []
            for raw_item in value:
                if not isinstance(raw_item, dict):
                    raise SolidLSPException(f"Invalid {rpc_name} response: unresolved candidate must be an object")
                item = cast(dict[str, Any], raw_item)
                uri = item.get("uri")
                expression = item.get("expression")
                reason = item.get("reason")
                if not isinstance(uri, str) or not isinstance(expression, str) or not isinstance(reason, str):
                    raise SolidLSPException(f"Invalid {rpc_name} response: malformed unresolved candidate {item!r}")
                valid_range = cls._validate_lsp_range(item.get("range"), "unresolvedCandidates", rpc_name=rpc_name)
                parsed.append(
                    UnresolvedReferenceCandidate(
                        uri=uri,
                        range=valid_range,
                        expression=expression,
                        reason=reason,
                    )
                )
            return parsed

        def normalize_response(self, response: object | None) -> list[ls_types.Location]:
            if not isinstance(response, dict):
                raise SolidLSPException(f"Invalid matlab/referencesWithStatus response (expected object, got {type(response).__name__})")
            payload = cast(dict[str, Any], response)

            raw_locations = payload.get("locations")
            if not isinstance(raw_locations, list):
                raise SolidLSPException("Invalid matlab/referencesWithStatus response: 'locations' must be a list")

            raw_status = payload.get("status")
            if raw_status not in ("complete", "partial", "unsupported"):
                raise SolidLSPException(f"Invalid matlab/referencesWithStatus response: unsupported status {raw_status!r}")
            self.status = cast(ReferenceCompletenessStatus, raw_status)

            raw_symbol_scope = payload.get("symbolScope", "workspace")
            if raw_symbol_scope not in ("file", "class", "workspace"):
                raise SolidLSPException(f"Invalid matlab/referencesWithStatus response: invalid symbolScope {raw_symbol_scope!r}")
            self.symbol_scope = cast(ReferenceSymbolScope, raw_symbol_scope)

            raw_reason = payload.get("reason")
            if raw_reason is not None and not isinstance(raw_reason, str):
                raise SolidLSPException("Invalid matlab/referencesWithStatus response: 'reason' must be a string")
            self.reason = raw_reason

            raw_failed_files = self._parse_string_list(payload.get("failedFiles"), "failedFiles")
            raw_skipped_files = self._parse_string_list(payload.get("skippedFiles"), "skippedFiles")
            raw_candidates = self._parse_unresolved_candidates(payload.get("unresolvedCandidates"))

            if self.status == "complete" and (raw_reason is not None or raw_failed_files or raw_skipped_files or raw_candidates):
                raise SolidLSPException(
                    "Invalid matlab/referencesWithStatus response: 'complete' status cannot carry "
                    "reason, failedFiles, skippedFiles, or unresolvedCandidates"
                )

            ls = cast(MatlabLanguageServer, self.language_server)

            normalized_failed: list[str] = []
            seen_failed: set[str] = set()
            for raw_entry in raw_failed_files:
                _abs, rel_path, drop_reason = ls._normalize_workspace_file_uri(raw_entry, require_exists=False)
                if drop_reason is not None or rel_path is None:
                    self.dropped_locations.append(DroppedReferenceLocation(uri="", reason=drop_reason or "invalid_item"))
                    continue
                key = os.path.normcase(rel_path)
                if key not in seen_failed:
                    seen_failed.add(key)
                    normalized_failed.append(rel_path)
            self.failed_files = normalized_failed

            normalized_skipped: list[str] = []
            seen_skipped: set[str] = set()
            for raw_entry in raw_skipped_files:
                _abs, rel_path, drop_reason = ls._normalize_workspace_file_uri(raw_entry, require_exists=False)
                if drop_reason is not None or rel_path is None:
                    self.dropped_locations.append(DroppedReferenceLocation(uri="", reason=drop_reason or "invalid_item"))
                    continue
                key = os.path.normcase(rel_path)
                if key not in seen_skipped:
                    seen_skipped.add(key)
                    normalized_skipped.append(rel_path)
            self.skipped_files = normalized_skipped

            normalized_candidates: list[UnresolvedReferenceCandidate] = []
            for cand in raw_candidates:
                _abs, rel_path, drop_reason = ls._normalize_workspace_file_uri(cand.uri, require_exists=True)
                if drop_reason is not None or rel_path is None:
                    self.dropped_locations.append(DroppedReferenceLocation(uri="", reason=drop_reason or "invalid_item"))
                    continue
                normalized_candidates.append(
                    UnresolvedReferenceCandidate(
                        uri=cand.uri,
                        relative_path=rel_path,
                        range=cand.range,
                        expression=cand.expression,
                        reason=ls._sanitize_reference_reason_text(cand.reason),
                    )
                )
            self.unresolved_candidates = normalized_candidates

            ret: list[ls_types.Location] = []
            for raw_item in raw_locations:
                if not isinstance(raw_item, dict):
                    raise SolidLSPException(f"Invalid matlab/referencesWithStatus response: malformed location item {raw_item!r}")
                item = cast(dict[str, Any], raw_item)
                uri = item.get(LSPConstants.URI)
                if not isinstance(uri, str):
                    raise SolidLSPException(f"Invalid matlab/referencesWithStatus response: location uri must be a string in {item!r}")
                valid_range = self._validate_lsp_range(item.get(LSPConstants.RANGE), "locations")
                abs_path, rel_path, drop_reason = ls._normalize_workspace_file_uri(uri, require_exists=True)
                if drop_reason is not None or abs_path is None or rel_path is None:
                    dropped_uri = uri if drop_reason == "invalid_item" else ""
                    self.dropped_locations.append(DroppedReferenceLocation(uri=dropped_uri, reason=drop_reason or "invalid_item"))
                    continue
                ret.append(ls_types.Location(uri=uri, range=valid_range, absolutePath=abs_path, relativePath=rel_path))
            return ret

    def request_references(self, relative_file_path: str, line: int, column: int) -> list[ls_types.Location]:
        return self.request_references_with_status(relative_file_path, line, column).locations

    def request_references_with_status(self, relative_file_path: str, line: int, column: int) -> ReferenceLocationsResult:
        session = self._require_protocol_session()
        if not session.index_workspace:
            return ReferenceLocationsResult(
                locations=[],
                status="unsupported",
                reason="MATLAB workspace indexing (index_workspace) is disabled; cross-file reference search is unavailable.",
                symbol_scope="workspace",
            )

        request = self._MatlabReferencesWithStatusRequest(self, relative_file_path, line, column)
        locations = request.execute()
        dropped = list(request.dropped_locations)
        if dropped:
            if request.status == "unsupported":
                status: ReferenceCompletenessStatus = "unsupported"
                reason = self._sanitize_reference_reason_text(request.reason) if request.reason else None
            else:
                status = "partial"
                reason = self._reconstruct_partial_reference_reason(
                    retained_candidates=request.unresolved_candidates,
                    retained_failed_files=request.failed_files,
                    retained_skipped_files=request.skipped_files,
                    dropped_locations=dropped,
                )
        else:
            status = request.status
            reason = self._sanitize_reference_reason_text(request.reason) if request.reason else None
        return ReferenceLocationsResult(
            locations=locations,
            status=status,
            reason=reason,
            failed_files=list(request.failed_files),
            skipped_files=list(request.skipped_files),
            unresolved_candidates=list(request.unresolved_candidates),
            symbol_scope=request.symbol_scope,
            dropped_locations=dropped,
        )

    class _MatlabImplementationsWithStatusRequest(SolidLanguageServer.ImplementationLocationRequest):
        def __init__(self, language_server: "MatlabLanguageServer", relative_file_path: str, line: int, column: int) -> None:
            super().__init__(language_server, relative_file_path, line, column)
            self.request_name = "matlab/implementationsWithStatus"
            self.enforce_workspace_containment = True
            self.status: ImplementationCompletenessStatus = "complete"
            self.reason: str | None = None
            self.failed_files: list[str] = []
            self.skipped_files: list[str] = []
            self.unresolved_superclasses: list[UnresolvedSuperclassInfo] = []
            self.cycles: list[HierarchyCycleInfo] = []

        def send_request(self) -> object | None:
            return self.language_server.server.send_request(
                "matlab/implementationsWithStatus",
                {
                    "textDocument": {"uri": self.language_server._resolve_file_uri(self.relative_file_path)},
                    "position": {"line": self.line, "character": self.column},
                },
            )

        @staticmethod
        def _validate_lsp_range(value: object, context: str) -> ls_types.Range:
            if not isinstance(value, dict):
                raise SolidLSPException(f"Invalid matlab/implementationsWithStatus response: malformed range in {context}")
            range_dict = cast(dict[str, Any], value)
            coords: list[tuple[int, int]] = []
            for endpoint in ("start", "end"):
                pos = range_dict.get(endpoint)
                if not isinstance(pos, dict):
                    raise SolidLSPException(f"Invalid matlab/implementationsWithStatus response: malformed range.{endpoint} in {context}")
                pos_dict = cast(dict[str, Any], pos)
                line = pos_dict.get("line")
                character = pos_dict.get("character")
                if type(line) is not int or line < 0 or type(character) is not int or character < 0:
                    raise SolidLSPException(
                        f"Invalid matlab/implementationsWithStatus response: invalid range.{endpoint} coordinates in {context}"
                    )
                coords.append((line, character))
            if coords[0] > coords[1]:
                raise SolidLSPException(f"Invalid matlab/implementationsWithStatus response: reversed range in {context}")
            return cast(ls_types.Range, range_dict)

        @staticmethod
        def _parse_string_list(value: object, field_name: str, *, allow_none: bool = False) -> list[str]:
            if value is None:
                if allow_none:
                    return []
                raise SolidLSPException(f"Invalid matlab/implementationsWithStatus response: '{field_name}' must be a list of strings")
            if not isinstance(value, list):
                raise SolidLSPException(f"Invalid matlab/implementationsWithStatus response: '{field_name}' must be a list of strings")
            parsed: list[str] = []
            for item in value:
                if not isinstance(item, str):
                    raise SolidLSPException(f"Invalid matlab/implementationsWithStatus response: '{field_name}' must be a list of strings")
                parsed.append(item)
            return parsed

        @staticmethod
        def _parse_unresolved_superclasses(value: object) -> list[UnresolvedSuperclassInfo]:
            if not isinstance(value, list):
                raise SolidLSPException("Invalid matlab/implementationsWithStatus response: 'unresolvedSuperclasses' must be a list")
            parsed: list[UnresolvedSuperclassInfo] = []
            for raw_item in value:
                if not isinstance(raw_item, dict):
                    raise SolidLSPException("Invalid matlab/implementationsWithStatus response: unresolved superclass must be an object")
                item = cast(dict[str, Any], raw_item)
                subclass_uri = item.get("subclassUri")
                subclass_name = item.get("subclassName")
                superclass_name = item.get("superclassName")
                reason = item.get("reason")
                if (
                    not isinstance(subclass_uri, str)
                    or not isinstance(subclass_name, str)
                    or not isinstance(superclass_name, str)
                    or not isinstance(reason, str)
                ):
                    raise SolidLSPException(f"Invalid matlab/implementationsWithStatus response: malformed unresolved superclass {item!r}")
                parsed.append(
                    UnresolvedSuperclassInfo(
                        subclass_uri=subclass_uri,
                        subclass_name=subclass_name,
                        superclass_name=superclass_name,
                        reason=reason,
                    )
                )
            return parsed

        @classmethod
        def _parse_cycles(cls, value: object) -> list[HierarchyCycleInfo]:
            if not isinstance(value, list):
                raise SolidLSPException("Invalid matlab/implementationsWithStatus response: 'cycles' must be a list")
            parsed: list[HierarchyCycleInfo] = []
            for raw_item in value:
                if not isinstance(raw_item, dict):
                    raise SolidLSPException("Invalid matlab/implementationsWithStatus response: cycle entry must be an object")
                item = cast(dict[str, Any], raw_item)
                if "classes" not in item:
                    raise SolidLSPException(f"Invalid matlab/implementationsWithStatus response: missing cycle classes {item!r}")
                classes = cls._parse_string_list(item.get("classes"), "cycles.classes")
                uris = cls._parse_string_list(item.get("uris"), "cycles.uris") if "uris" in item else []
                if not classes:
                    raise SolidLSPException(f"Invalid matlab/implementationsWithStatus response: empty cycle classes {item!r}")
                parsed.append(HierarchyCycleInfo(classes=tuple(classes), uris=tuple(uris)))
            return parsed

        def normalize_response(self, response: object | None) -> list[ls_types.Location]:
            if not isinstance(response, dict):
                raise SolidLSPException(
                    f"Invalid matlab/implementationsWithStatus response (expected object, got {type(response).__name__})"
                )
            payload = cast(dict[str, Any], response)

            raw_locations = payload.get("locations")
            if not isinstance(raw_locations, list):
                raise SolidLSPException("Invalid matlab/implementationsWithStatus response: 'locations' must be a list")

            raw_status = payload.get("status")
            if raw_status not in ("complete", "partial", "unsupported"):
                raise SolidLSPException(f"Invalid matlab/implementationsWithStatus response: unsupported status {raw_status!r}")
            self.status = cast(ImplementationCompletenessStatus, raw_status)

            if "reason" in payload:
                raw_reason = payload.get("reason")
                if not isinstance(raw_reason, str) or not raw_reason:
                    raise SolidLSPException("Invalid matlab/implementationsWithStatus response: 'reason' must be a non-empty string")
                self.reason = raw_reason
            else:
                self.reason = None

            self.failed_files = self._parse_string_list(payload["failedFiles"], "failedFiles") if "failedFiles" in payload else []
            self.skipped_files = self._parse_string_list(payload["skippedFiles"], "skippedFiles") if "skippedFiles" in payload else []
            self.unresolved_superclasses = (
                self._parse_unresolved_superclasses(payload["unresolvedSuperclasses"]) if "unresolvedSuperclasses" in payload else []
            )
            self.cycles = self._parse_cycles(payload["cycles"]) if "cycles" in payload else []

            # Enforce strict cross-field invariants so contradictory server payloads never bypass warnings
            if self.status == "complete" and (self.failed_files or self.skipped_files or self.unresolved_superclasses or self.cycles):
                raise SolidLSPException(
                    "Invalid matlab/implementationsWithStatus response: 'complete' status cannot carry "
                    "failedFiles, skippedFiles, unresolvedSuperclasses, or cycles."
                )
            if self.status == "unsupported" and raw_locations:
                raise SolidLSPException("Invalid matlab/implementationsWithStatus response: 'unsupported' status cannot carry locations.")

            ret: list[ls_types.Location] = []
            for raw_item in raw_locations:
                if not isinstance(raw_item, dict):
                    raise SolidLSPException(f"Invalid matlab/implementationsWithStatus response: malformed location item {raw_item!r}")
                item = cast(dict[str, Any], raw_item)
                if not isinstance(item.get(LSPConstants.URI), str):
                    raise SolidLSPException(f"Invalid matlab/implementationsWithStatus response: location uri must be a string in {item!r}")
                self._validate_lsp_range(item.get(LSPConstants.RANGE), "locations")
                if location := self.convert_location_item(cast(dict[str, object], item)):
                    ret.append(location)
            return ret

    def request_implementation(self, relative_file_path: str, line: int, column: int) -> list[ls_types.Location]:
        return self.request_implementation_with_status(relative_file_path, line, column).locations

    def request_implementation_with_status(self, relative_file_path: str, line: int, column: int) -> ImplementationLocationsResult:
        session = self._require_protocol_session()
        if not session.index_workspace:
            return ImplementationLocationsResult(
                locations=[],
                status="unsupported",
                reason=self.get_unsupported_implementation_reason(),
            )

        request = self._MatlabImplementationsWithStatusRequest(self, relative_file_path, line, column)
        locations = request.execute()
        dropped = list(request.dropped_locations)
        status, reason = self._downgrade_for_dropped_locations(
            request.status,
            request.reason,
            dropped,
            kind_label="implementation",
        )
        return ImplementationLocationsResult(
            locations=locations,
            status=status,
            reason=reason,
            failed_files=list(request.failed_files),
            skipped_files=list(request.skipped_files),
            unresolved_superclasses=list(request.unresolved_superclasses),
            cycles=list(request.cycles),
            dropped_locations=dropped,
        )

    class _MatlabFieldPathUsagesRequest(SolidLanguageServer.SymbolLocationRequest):
        _RPC_NAME = "matlab/fieldPathUsagesWithStatus"
        _VALID_STATUSES = frozenset({"complete", "partial", "unsupported"})
        _VALID_WORKSPACE_SCOPE = "closed_world_indexed_workspace"
        _VALID_CANDIDATE_CATEGORIES = frozenset({"producer", "reader", "existence_check", "all"})
        _VALID_SYNTAX_KINDS = frozenset(
            {
                "dotted_write",
                "struct_literal",
                "setfield_literal",
                "dotted_read",
                "getfield_literal",
                "isfield_literal",
                "helper_read",
                "helper_existence_check",
                "helper_write",
            }
        )
        _VALID_MATCH_ROLES = frozenset({"exact", "ancestor_write", "descendant_write", "ancestor_access", "descendant_access"})
        _VALID_UNRESOLVED_KINDS = frozenset(
            {
                "dynamic_field_access",
                "fieldnames_introspection",
                "dynamic_rmfield",
                "dynamic_setfield_getfield",
                "non_scalar_indexing",
                "unresolved_call_edge",
                "unknown_origin_access",
                "eval_or_assignin_taint",
                "nested_shared_mutation",
                "recursive_cycle",
                "fixed_point_not_converged",
                "mutated_persistent_storage",
                "loop_carried_taint",
                "try_catch_ambiguous",
                "unsupported_syntax",
                "unbound_param",
            }
        )

        def __init__(self, language_server: "MatlabLanguageServer", relative_file_path: str, line: int, column: int) -> None:
            super().__init__(language_server, relative_file_path, line, column, request_name=self._RPC_NAME)
            self.enforce_workspace_containment = True
            self.parsed_result: FieldPathUsagesResult | None = None
            self.query_dropped: bool = False

        def send_request(self) -> object | None:
            return self.language_server.server.send_request(
                self._RPC_NAME,
                {
                    "textDocument": {"uri": self.language_server._resolve_file_uri(self.relative_file_path)},
                    "position": {"line": self.line, "character": self.column},
                },
            )

        @classmethod
        def _validate_range(cls, value: object, context: str) -> ls_types.Range:
            return MatlabLanguageServer._MatlabReferencesWithStatusRequest._validate_lsp_range(value, context, rpc_name=cls._RPC_NAME)

        @classmethod
        def _parse_string_list(cls, value: object, field_name: str, *, allow_none: bool = False) -> list[str]:
            return MatlabLanguageServer._MatlabReferencesWithStatusRequest._parse_string_list(
                value, field_name, allow_none=allow_none, rpc_name=cls._RPC_NAME
            )

        def _parse_query(self, raw_query: object) -> tuple[FieldPathQueryInfo | None, ls_types.Location | None]:
            if not isinstance(raw_query, dict):
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: 'query' must be an object")
            item = cast(dict[str, Any], raw_query)
            uri = item.get("uri")
            if not isinstance(uri, str) or not uri:
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: query.uri must be a non-empty string")
            valid_range = self._validate_range(item.get("range"), "query")
            root_variable = item.get("rootVariable")
            if not isinstance(root_variable, str) or not root_variable:
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: query.rootVariable must be a non-empty string")
            field_path = self._parse_string_list(item.get("fieldPath"), "query.fieldPath")
            if not field_path or any(not seg for seg in field_path):
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: query.fieldPath must be a non-empty list of non-empty strings")
            canonical_path = item.get("canonicalPath")
            if not isinstance(canonical_path, str) or not canonical_path:
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: query.canonicalPath must be a non-empty string")
            enclosing_scope = item.get("enclosingScope")
            if not isinstance(enclosing_scope, str):
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: query.enclosingScope must be a string")
            origins = self._parse_string_list(item.get("origins"), "query.origins")

            loc = self.convert_location_item({"uri": uri, "range": valid_range})
            if loc is None:
                self.query_dropped = True
                return None, None

            return (
                FieldPathQueryInfo(
                    uri=uri,
                    relative_path=loc.get("relativePath"),
                    range=valid_range,
                    root_variable=root_variable,
                    field_path=field_path,
                    canonical_path=canonical_path,
                    enclosing_scope=enclosing_scope,
                    origins=origins,
                ),
                loc,
            )

        def _parse_category(self, raw_category: object, field_name: str) -> tuple[FieldPathCategoryResult, list[ls_types.Location], int]:
            if not isinstance(raw_category, dict):
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: '{field_name}' must be an object")
            cat = cast(dict[str, Any], raw_category)
            raw_status = cat.get("status")
            if not isinstance(raw_status, str) or raw_status not in self._VALID_STATUSES:
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: '{field_name}.status' has unsupported value {raw_status!r}")
            status = cast(FieldPathCompletenessStatus, raw_status)
            reasons = self._parse_string_list(cat.get("reasons"), f"{field_name}.reasons", allow_none=False)
            raw_items = cat.get("items")
            if not isinstance(raw_items, list):
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: '{field_name}.items' must be a list")

            if status == "complete" and reasons:
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: '{field_name}' with status='complete' cannot carry reasons.")
            if status == "partial" and not reasons:
                raise SolidLSPException(
                    f"Invalid {self._RPC_NAME} response: '{field_name}' with status='partial' requires non-empty reasons."
                )
            if status == "unsupported" and raw_items:
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: '{field_name}' with status='unsupported' cannot carry items.")

            items: list[FieldPathOccurrence] = []
            converted_locations: list[ls_types.Location] = []
            dropped_count = 0
            for raw_item in raw_items:
                if not isinstance(raw_item, dict):
                    raise SolidLSPException(f"Invalid {self._RPC_NAME} response: malformed item in {field_name}.items")
                occ = cast(dict[str, Any], raw_item)
                uri = occ.get("uri")
                expression = occ.get("expression")
                enclosing_scope = occ.get("enclosingScope")
                syntax_kind = occ.get("syntaxKind")
                match_role = occ.get("matchRole")
                conditional = occ.get("conditional")
                if (
                    not isinstance(uri, str)
                    or not uri
                    or not isinstance(expression, str)
                    or not isinstance(enclosing_scope, str)
                    or not isinstance(syntax_kind, str)
                    or syntax_kind not in self._VALID_SYNTAX_KINDS
                    or not isinstance(match_role, str)
                    or match_role not in self._VALID_MATCH_ROLES
                    or type(conditional) is not bool
                ):
                    raise SolidLSPException(f"Invalid {self._RPC_NAME} response: malformed occurrence in {field_name}.items: {occ!r}")
                origin_label = occ.get("originLabel")
                if origin_label is not None and not isinstance(origin_label, str):
                    raise SolidLSPException(f"Invalid {self._RPC_NAME} response: {field_name}.items[].originLabel must be a string")
                via_helper = occ.get("viaHelper")
                if via_helper is not None and not isinstance(via_helper, str):
                    raise SolidLSPException(f"Invalid {self._RPC_NAME} response: {field_name}.items[].viaHelper must be a string")
                valid_range = self._validate_range(occ.get("range"), f"{field_name}.items")
                loc = self.convert_location_item({"uri": uri, "range": valid_range})
                if loc is None:
                    dropped_count += 1
                    continue
                converted_locations.append(loc)
                items.append(
                    FieldPathOccurrence(
                        uri=uri,
                        relative_path=loc.get("relativePath"),
                        range=valid_range,
                        expression=expression,
                        enclosing_scope=enclosing_scope,
                        syntax_kind=syntax_kind,
                        match_role=match_role,
                        conditional=conditional,
                        origin_label=origin_label,
                        via_helper=via_helper,
                    )
                )

            if dropped_count > 0 and status == "complete":
                status = "partial"
            if dropped_count > 0:
                reasons = [
                    *reasons,
                    f"Filtered out {dropped_count} {field_name} location(s) (outside repository, ignored, or nonexistent path).",
                ]

            return FieldPathCategoryResult(status=status, reasons=reasons, items=items), converted_locations, dropped_count

        def _parse_unresolved_candidates(
            self, raw_candidates: object
        ) -> tuple[list[FieldPathUnresolvedCandidate], list[ls_types.Location], dict[str, int]]:
            if not isinstance(raw_candidates, list):
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: 'unresolvedCandidates' must be a list")
            parsed: list[FieldPathUnresolvedCandidate] = []
            converted_locations: list[ls_types.Location] = []
            dropped_by_category: dict[str, int] = {"producer": 0, "reader": 0, "existence_check": 0}
            for raw_item in raw_candidates:
                if not isinstance(raw_item, dict):
                    raise SolidLSPException(f"Invalid {self._RPC_NAME} response: unresolved candidate must be an object")
                item = cast(dict[str, Any], raw_item)
                uri = item.get("uri")
                expression = item.get("expression")
                category = item.get("category")
                kind = item.get("kind")
                reason = item.get("reason")
                if (
                    not isinstance(uri, str)
                    or not uri
                    or not isinstance(expression, str)
                    or not isinstance(category, str)
                    or category not in self._VALID_CANDIDATE_CATEGORIES
                    or not isinstance(kind, str)
                    or kind not in self._VALID_UNRESOLVED_KINDS
                    or not isinstance(reason, str)
                    or not reason
                ):
                    raise SolidLSPException(f"Invalid {self._RPC_NAME} response: malformed unresolved candidate {item!r}")
                valid_range = self._validate_range(item.get("range"), "unresolvedCandidates")
                loc = self.convert_location_item({"uri": uri, "range": valid_range})
                if loc is None:
                    if category == "all":
                        for cat_key in dropped_by_category:
                            dropped_by_category[cat_key] += 1
                    else:
                        dropped_by_category[str(category)] += 1
                    continue
                converted_locations.append(loc)
                parsed.append(
                    FieldPathUnresolvedCandidate(
                        uri=uri,
                        relative_path=loc.get("relativePath"),
                        range=valid_range,
                        expression=expression,
                        category=category,
                        kind=kind,
                        reason=reason,
                    )
                )
            return parsed, converted_locations, dropped_by_category

        def normalize_response(self, response: object | None) -> list[ls_types.Location]:
            if not isinstance(response, dict):
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response (expected object, got {type(response).__name__})")
            payload = cast(dict[str, Any], response)

            raw_status = payload.get("status")
            if not isinstance(raw_status, str) or raw_status not in self._VALID_STATUSES:
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: unsupported status {raw_status!r}")
            status = cast(FieldPathCompletenessStatus, raw_status)

            reason: str | None = None
            if "reason" in payload and payload["reason"] is not None:
                raw_reason = payload["reason"]
                if not isinstance(raw_reason, str) or not raw_reason:
                    raise SolidLSPException(f"Invalid {self._RPC_NAME} response: 'reason' must be a non-empty string")
                reason = raw_reason

            raw_workspace_scope = payload.get("workspaceScope")
            if raw_workspace_scope != self._VALID_WORKSPACE_SCOPE:
                raise SolidLSPException(
                    f"Invalid {self._RPC_NAME} response: 'workspaceScope' must be {self._VALID_WORKSPACE_SCOPE!r}, got {raw_workspace_scope!r}"
                )
            workspace_scope: str = self._VALID_WORKSPACE_SCOPE

            if "failedFiles" not in payload or "skippedFiles" not in payload or "unresolvedCandidates" not in payload:
                raise SolidLSPException(
                    f"Invalid {self._RPC_NAME} response: 'failedFiles', 'skippedFiles', and 'unresolvedCandidates' are required."
                )
            failed_files = self._parse_string_list(payload.get("failedFiles"), "failedFiles", allow_none=False)
            skipped_files = self._parse_string_list(payload.get("skippedFiles"), "skippedFiles", allow_none=False)

            # Validate cross-field invariants before location filtering
            if status == "unsupported" and reason is None:
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: 'unsupported' status requires a non-empty reason.")
            if status == "complete" and reason is not None:
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: 'complete' status cannot carry a reason.")
            if status == "partial" and reason is None:
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: 'partial' status requires a non-empty reason.")

            query_info: FieldPathQueryInfo | None = None
            all_locations: list[ls_types.Location] = []
            if "query" in payload and payload["query"] is not None:
                query_info, query_loc = self._parse_query(payload["query"])
                if query_loc is not None:
                    all_locations.append(query_loc)
            elif status != "unsupported":
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: status={status!r} requires 'query'.")

            raw_producers = payload.get("producers")
            raw_readers = payload.get("readers")
            raw_checks = payload.get("existenceChecks")
            raw_candidates = payload.get("unresolvedCandidates")

            producers, prod_locs, prod_drops = self._parse_category(raw_producers, "producers")
            readers, read_locs, read_drops = self._parse_category(raw_readers, "readers")
            checks, check_locs, check_drops = self._parse_category(raw_checks, "existenceChecks")
            candidates, cand_locs, cand_drops = self._parse_unresolved_candidates(raw_candidates)
            all_locations.extend(prod_locs)
            all_locations.extend(read_locs)
            all_locations.extend(check_locs)
            all_locations.extend(cand_locs)

            # Enforce pre-drop server contract invariants across overall and per-category statuses
            raw_prod_status = cast(dict[str, Any], raw_producers).get("status")
            raw_read_status = cast(dict[str, Any], raw_readers).get("status")
            raw_check_status = cast(dict[str, Any], raw_checks).get("status")
            if status == "unsupported":
                if (
                    raw_prod_status != "unsupported"
                    or raw_read_status != "unsupported"
                    or raw_check_status != "unsupported"
                    or cast(dict[str, Any], raw_producers).get("items")
                    or cast(dict[str, Any], raw_readers).get("items")
                    or cast(dict[str, Any], raw_checks).get("items")
                ):
                    raise SolidLSPException(
                        f"Invalid {self._RPC_NAME} response: 'unsupported' status requires all categories to be 'unsupported' with no items."
                    )
            elif status == "complete":
                if (
                    failed_files
                    or skipped_files
                    or cast(list[Any], raw_candidates)
                    or raw_prod_status != "complete"
                    or raw_read_status != "complete"
                    or raw_check_status != "complete"
                ):
                    raise SolidLSPException(
                        f"Invalid {self._RPC_NAME} response: 'complete' status cannot carry failedFiles, skippedFiles, "
                        "unresolvedCandidates, or non-complete categories."
                    )
            elif status == "partial":
                if "unsupported" in (raw_prod_status, raw_read_status, raw_check_status):
                    raise SolidLSPException(f"Invalid {self._RPC_NAME} response: 'partial' status cannot contain 'unsupported' categories.")
                if (
                    raw_prod_status == "complete"
                    and raw_read_status == "complete"
                    and raw_check_status == "complete"
                    and not failed_files
                    and not skipped_files
                    and not cast(list[Any], raw_candidates)
                ):
                    raise SolidLSPException(
                        f"Invalid {self._RPC_NAME} response: 'partial' status requires at least one partial category, "
                        "unresolved candidate, failed file, or skipped file."
                    )

            # Apply candidate-drop downgrades to affected categories
            for cat_result, cand_key, label in (
                (producers, "producer", "producers"),
                (readers, "reader", "readers"),
                (checks, "existence_check", "existenceChecks"),
            ):
                dropped_cands = cand_drops[cand_key]
                if dropped_cands > 0:
                    if cat_result.status == "complete":
                        cat_result.status = "partial"
                    cat_result.reasons.append(
                        f"Filtered out {dropped_cands} unresolved {label} candidate(s) (outside repository, ignored, or nonexistent path)."
                    )

            total_non_query_drops = prod_drops + read_drops + check_drops + sum(cand_drops.values())
            if total_non_query_drops > 0 and status in ("complete", "partial"):
                if status == "complete":
                    status = "partial"
                drop_msg = f"Filtered out {len(self.dropped_locations)} location(s) (outside repository, ignored, or nonexistent path)."
                reason = f"{reason}; {drop_msg}" if reason else drop_msg

            self.parsed_result = FieldPathUsagesResult(
                status=status,
                reason=reason,
                workspace_scope=workspace_scope,
                query=query_info,
                producers=producers,
                readers=readers,
                existence_checks=checks,
                unresolved_candidates=candidates,
                failed_files=failed_files,
                skipped_files=skipped_files,
                dropped_locations=list(self.dropped_locations),
            )
            return all_locations

    def request_field_path_usages_with_status(self, relative_file_path: str, line: int, column: int) -> FieldPathUsagesResult:
        session = self._require_protocol_session()
        if not session.index_workspace:
            return FieldPathUsagesResult.unsupported(
                "MATLAB workspace indexing (index_workspace) is disabled; find_field_path_usages is unavailable."
            )

        request = self._MatlabFieldPathUsagesRequest(self, relative_file_path, line, column)
        request.execute()
        dropped = list(request.dropped_locations)
        if request.query_dropped:
            return FieldPathUsagesResult.unsupported(
                "Query location was filtered out (outside repository, ignored, or nonexistent path).",
                dropped_locations=dropped,
            )
        assert request.parsed_result is not None
        return request.parsed_result

    class _MatlabStructShapeRequest(SolidLanguageServer.SymbolLocationRequest):
        _RPC_NAME = "matlab/structShapeWithStatus"
        _VALID_STATUSES = frozenset({"complete", "partial", "unsupported"})
        _VALID_NODE_STATUSES = frozenset({"complete", "partial"})
        _VALID_WORKSPACE_SCOPE = "closed_world_indexed_workspace"
        _VALID_PRESENCE = frozenset({"always", "conditional", "never"})
        _VALID_CONSUMPTION = frozenset({"required", "optional", "never"})
        _VALID_CANDIDATE_CATEGORIES = frozenset({"producer", "reader", "existence_check", "all"})
        _MAX_DEPTH_CAP = 8
        _MAX_NODE_CAP = 2000

        def __init__(
            self,
            language_server: "MatlabLanguageServer",
            relative_file_path: str,
            line: int,
            column: int,
            *,
            max_depth: int = 4,
        ) -> None:
            super().__init__(language_server, relative_file_path, line, column, request_name=self._RPC_NAME)
            self.enforce_workspace_containment = True
            self.max_depth = max_depth
            self.parsed_result: StructShapeResult | None = None
            self.query_dropped: bool = False

        def send_request(self) -> object | None:
            return self.language_server.server.send_request(
                self._RPC_NAME,
                {
                    "textDocument": {"uri": self.language_server._resolve_file_uri(self.relative_file_path)},
                    "position": {"line": self.line, "character": self.column},
                    "maxDepth": self.max_depth,
                },
            )

        @classmethod
        def _validate_range(cls, value: object, context: str) -> ls_types.Range:
            return MatlabLanguageServer._MatlabReferencesWithStatusRequest._validate_lsp_range(value, context, rpc_name=cls._RPC_NAME)

        @classmethod
        def _parse_string_list(cls, value: object, field_name: str, *, allow_none: bool = False) -> list[str]:
            return MatlabLanguageServer._MatlabReferencesWithStatusRequest._parse_string_list(
                value, field_name, allow_none=allow_none, rpc_name=cls._RPC_NAME
            )

        def _convert_and_validate_location(self, uri: str, valid_range: ls_types.Range) -> ls_types.Location | None:
            ls = cast(MatlabLanguageServer, self.language_server)
            abs_path, rel_path, drop_reason = ls._normalize_workspace_file_uri(uri, require_exists=True)
            if drop_reason is not None or abs_path is None or rel_path is None:
                self.dropped_locations.append(DroppedReferenceLocation(uri="", reason=drop_reason or "invalid_item"))
                return None
            return ls_types.Location(uri=uri, range=valid_range, absolutePath=abs_path, relativePath=rel_path)

        def _parse_query(self, raw_query: object) -> tuple[StructShapeQueryInfo | None, ls_types.Location | None]:
            if not isinstance(raw_query, dict):
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: 'query' must be an object")
            item = cast(dict[str, Any], raw_query)
            uri = item.get("uri")
            if not isinstance(uri, str) or not uri:
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: query.uri must be a non-empty string")
            valid_range = self._validate_range(item.get("range"), "query")
            root_variable = item.get("rootVariable")
            if not isinstance(root_variable, str) or not root_variable:
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: query.rootVariable must be a non-empty string")
            prefix_path = self._parse_string_list(item.get("prefixPath"), "query.prefixPath")
            if any(not seg for seg in prefix_path):
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: query.prefixPath cannot contain empty segments")
            canonical_prefix = item.get("canonicalPrefix")
            expected_canonical_prefix = ".".join(prefix_path)
            if not isinstance(canonical_prefix, str) or canonical_prefix != expected_canonical_prefix:
                raise SolidLSPException(
                    f"Invalid {self._RPC_NAME} response: query.canonicalPrefix must be {expected_canonical_prefix!r}, got {canonical_prefix!r}"
                )
            enclosing_scope = item.get("enclosingScope")
            if not isinstance(enclosing_scope, str):
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: query.enclosingScope must be a string")
            origins = self._parse_string_list(item.get("origins"), "query.origins")

            loc = self._convert_and_validate_location(uri, valid_range)
            if loc is None:
                self.query_dropped = True
                return None, None

            ls = cast(MatlabLanguageServer, self.language_server)
            expected_abs = os.path.normpath(os.path.join(ls.repository_root_path, self.relative_file_path))
            actual_abs = loc.get("absolutePath")
            matches_expected = isinstance(actual_abs, str) and (ls._norm_platform_path(actual_abs) == ls._norm_platform_path(expected_abs))
            if not matches_expected and isinstance(actual_abs, str):
                try:
                    matches_expected = ls._norm_platform_path(str(pathlib.Path(actual_abs).resolve())) == ls._norm_platform_path(
                        str(pathlib.Path(expected_abs).resolve())
                    )
                except OSError:
                    matches_expected = False
            if not matches_expected:
                raise SolidLSPException(
                    f"Invalid {self._RPC_NAME} response: query URI {uri!r} does not match requested file {self.relative_file_path!r}"
                )

            return (
                StructShapeQueryInfo(
                    uri=uri,
                    relative_path=loc.get("relativePath"),
                    range=valid_range,
                    root_variable=root_variable,
                    prefix_path=prefix_path,
                    canonical_prefix=canonical_prefix,
                    enclosing_scope=enclosing_scope,
                    origins=origins,
                ),
                loc,
            )

        def _parse_sites(self, raw_sites: object, field_name: str) -> tuple[list[StructShapeSite], list[ls_types.Location], int]:
            if not isinstance(raw_sites, list):
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: '{field_name}' must be a list")
            valid_syntax_kinds = MatlabLanguageServer._MatlabFieldPathUsagesRequest._VALID_SYNTAX_KINDS
            sites: list[StructShapeSite] = []
            locs: list[ls_types.Location] = []
            dropped_count = 0
            for raw_item in raw_sites:
                if not isinstance(raw_item, dict):
                    raise SolidLSPException(f"Invalid {self._RPC_NAME} response: malformed site in {field_name}")
                occ = cast(dict[str, Any], raw_item)
                uri = occ.get("uri")
                expression = occ.get("expression")
                enclosing_scope = occ.get("enclosingScope")
                syntax_kind = occ.get("syntaxKind")
                conditional = occ.get("conditional")
                if (
                    not isinstance(uri, str)
                    or not uri
                    or not isinstance(expression, str)
                    or not isinstance(enclosing_scope, str)
                    or not isinstance(syntax_kind, str)
                    or syntax_kind not in valid_syntax_kinds
                    or type(conditional) is not bool
                ):
                    raise SolidLSPException(f"Invalid {self._RPC_NAME} response: malformed site in {field_name}: {occ!r}")
                via_helper = occ.get("viaHelper")
                if via_helper is not None and not isinstance(via_helper, str):
                    raise SolidLSPException(f"Invalid {self._RPC_NAME} response: {field_name}[].viaHelper must be a string")
                valid_range = self._validate_range(occ.get("range"), field_name)
                loc = self._convert_and_validate_location(uri, valid_range)
                if loc is None:
                    dropped_count += 1
                    continue
                locs.append(loc)
                sites.append(
                    StructShapeSite(
                        uri=uri,
                        relative_path=loc.get("relativePath"),
                        range=valid_range,
                        expression=expression,
                        enclosing_scope=enclosing_scope,
                        syntax_kind=syntax_kind,
                        conditional=conditional,
                        via_helper=via_helper,
                    )
                )
            return sites, locs, dropped_count

        def _parse_fields(
            self,
            raw_fields: object,
            *,
            expected_prefix: list[str],
            depth: int,
            max_depth: int,
            node_counter: list[int],
        ) -> tuple[dict[str, StructShapeFieldNode], list[ls_types.Location], bool, int, int]:
            if not isinstance(raw_fields, dict):
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: 'fields'/'children' must be an object")
            if raw_fields and (depth > self._MAX_DEPTH_CAP or depth > max_depth):
                raise SolidLSPException(
                    f"Invalid {self._RPC_NAME} response: field tree depth {depth} exceeds allowed limit {min(self._MAX_DEPTH_CAP, max_depth)}"
                )

            parsed: dict[str, StructShapeFieldNode] = {}
            all_locs: list[ls_types.Location] = []
            raw_any_node_partial = False
            dropped_producers_total = 0
            dropped_consumed_total = 0

            for key, raw_node in raw_fields.items():
                if not isinstance(key, str) or not key:
                    raise SolidLSPException(f"Invalid {self._RPC_NAME} response: field map key must be a non-empty string")
                node_counter[0] += 1
                if node_counter[0] > self._MAX_NODE_CAP:
                    raise SolidLSPException(f"Invalid {self._RPC_NAME} response: field node count exceeds cap ({self._MAX_NODE_CAP})")
                if not isinstance(raw_node, dict):
                    raise SolidLSPException(f"Invalid {self._RPC_NAME} response: field node {key!r} must be an object")
                node = cast(dict[str, Any], raw_node)

                expected_path_parts = [*expected_prefix, key]
                expected_path = ".".join(expected_path_parts)
                name = node.get("name")
                path_str = node.get("path")
                if not isinstance(name, str) or name != key:
                    raise SolidLSPException(f"Invalid {self._RPC_NAME} response: field node name {name!r} does not match key {key!r}")
                if not isinstance(path_str, str) or path_str != expected_path:
                    raise SolidLSPException(
                        f"Invalid {self._RPC_NAME} response: field node path {path_str!r} does not match expected {expected_path!r}"
                    )

                raw_produced = node.get("produced")
                raw_consumed = node.get("consumed")
                has_existence_check = node.get("hasExistenceCheck")
                raw_node_status = node.get("status")
                if (
                    not isinstance(raw_produced, str)
                    or raw_produced not in self._VALID_PRESENCE
                    or not isinstance(raw_consumed, str)
                    or raw_consumed not in self._VALID_CONSUMPTION
                    or type(has_existence_check) is not bool
                    or not isinstance(raw_node_status, str)
                    or raw_node_status not in self._VALID_NODE_STATUSES
                ):
                    raise SolidLSPException(f"Invalid {self._RPC_NAME} response: malformed field node metadata at {expected_path!r}")

                truncated_by_depth = False
                if "truncatedByDepth" in node and node["truncatedByDepth"] is not None:
                    raw_trunc = node["truncatedByDepth"]
                    if type(raw_trunc) is not bool:
                        raise SolidLSPException(f"Invalid {self._RPC_NAME} response: {expected_path}.truncatedByDepth must be a boolean")
                    truncated_by_depth = raw_trunc

                producer_count = node.get("producerCount")
                reader_count = node.get("readerCount")
                existence_check_count = node.get("existenceCheckCount")
                if (
                    type(producer_count) is not int
                    or producer_count < 0
                    or type(reader_count) is not int
                    or reader_count < 0
                    or type(existence_check_count) is not int
                    or existence_check_count < 0
                ):
                    raise SolidLSPException(f"Invalid {self._RPC_NAME} response: negative or non-int counts at {expected_path!r}")

                raw_producers = node.get("producers")
                raw_readers = node.get("readers")
                raw_checks = node.get("existenceChecks")
                if not isinstance(raw_producers, list) or not isinstance(raw_readers, list) or not isinstance(raw_checks, list):
                    raise SolidLSPException(f"Invalid {self._RPC_NAME} response: site arrays must be lists at {expected_path!r}")

                if len(raw_producers) > producer_count:
                    raise SolidLSPException(
                        f"Invalid {self._RPC_NAME} response: len(producers)={len(raw_producers)} > producerCount={producer_count} at {expected_path!r}"
                    )
                if len(raw_readers) > reader_count:
                    raise SolidLSPException(
                        f"Invalid {self._RPC_NAME} response: len(readers)={len(raw_readers)} > readerCount={reader_count} at {expected_path!r}"
                    )
                if len(raw_checks) > existence_check_count:
                    raise SolidLSPException(
                        f"Invalid {self._RPC_NAME} response: len(existenceChecks)={len(raw_checks)} > existenceCheckCount={existence_check_count} at {expected_path!r}"
                    )

                if raw_produced == "never" and (producer_count > 0 or len(raw_producers) > 0):
                    raise SolidLSPException(
                        f"Invalid {self._RPC_NAME} response: produced='never' forbids producers/producerCount at {expected_path!r}"
                    )
                if raw_consumed == "never" and (reader_count > 0 or len(raw_readers) > 0):
                    raise SolidLSPException(
                        f"Invalid {self._RPC_NAME} response: consumed='never' forbids readers/readerCount at {expected_path!r}"
                    )
                if not has_existence_check and (existence_check_count > 0 or len(raw_checks) > 0):
                    raise SolidLSPException(
                        f"Invalid {self._RPC_NAME} response: hasExistenceCheck=False forbids existenceChecks/existenceCheckCount at {expected_path!r}"
                    )

                producers, p_locs, p_drops = self._parse_sites(raw_producers, f"{expected_path}.producers")
                readers, r_locs, r_drops = self._parse_sites(raw_readers, f"{expected_path}.readers")
                checks, c_locs, c_drops = self._parse_sites(raw_checks, f"{expected_path}.existenceChecks")
                all_locs.extend(p_locs)
                all_locs.extend(r_locs)
                all_locs.extend(c_locs)

                children, child_locs, child_raw_partial, child_p_drops, child_c_drops = self._parse_fields(
                    node.get("children"),
                    expected_prefix=expected_path_parts,
                    depth=depth + 1,
                    max_depth=max_depth,
                    node_counter=node_counter,
                )
                all_locs.extend(child_locs)

                if raw_node_status == "partial" or child_raw_partial:
                    raw_any_node_partial = True

                subtree_p_drops = p_drops + child_p_drops
                subtree_c_drops = r_drops + c_drops + child_c_drops
                dropped_producers_total += subtree_p_drops
                dropped_consumed_total += subtree_c_drops

                effective_node_status: FieldPathCompletenessStatus = (
                    "partial" if (raw_node_status == "partial" or subtree_p_drops > 0 or subtree_c_drops > 0) else "complete"
                )
                parsed[key] = StructShapeFieldNode(
                    name=name,
                    path=path_str,
                    produced=cast(StructFieldPresence, raw_produced),
                    consumed=cast(StructFieldConsumption, raw_consumed),
                    has_existence_check=has_existence_check,
                    status=effective_node_status,
                    truncated_by_depth=truncated_by_depth,
                    producer_count=producer_count,
                    reader_count=reader_count,
                    existence_check_count=existence_check_count,
                    producers=producers,
                    readers=readers,
                    existence_checks=checks,
                    children=children,
                )

            return parsed, all_locs, raw_any_node_partial, dropped_producers_total, dropped_consumed_total

        def _parse_unresolved_candidates(
            self, raw_candidates: object
        ) -> tuple[list[FieldPathUnresolvedCandidate], list[ls_types.Location], dict[str, int]]:
            if not isinstance(raw_candidates, list):
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: 'unresolvedCandidates' must be a list")
            valid_kinds = MatlabLanguageServer._MatlabFieldPathUsagesRequest._VALID_UNRESOLVED_KINDS
            parsed: list[FieldPathUnresolvedCandidate] = []
            converted_locations: list[ls_types.Location] = []
            dropped_by_category: dict[str, int] = {"producer": 0, "reader": 0, "existence_check": 0, "all": 0}
            for raw_item in raw_candidates:
                if not isinstance(raw_item, dict):
                    raise SolidLSPException(f"Invalid {self._RPC_NAME} response: unresolved candidate must be an object")
                item = cast(dict[str, Any], raw_item)
                uri = item.get("uri")
                expression = item.get("expression")
                category = item.get("category")
                kind = item.get("kind")
                reason = item.get("reason")
                if (
                    not isinstance(uri, str)
                    or not uri
                    or not isinstance(expression, str)
                    or not isinstance(category, str)
                    or category not in self._VALID_CANDIDATE_CATEGORIES
                    or not isinstance(kind, str)
                    or kind not in valid_kinds
                    or not isinstance(reason, str)
                    or not reason
                ):
                    raise SolidLSPException(f"Invalid {self._RPC_NAME} response: malformed unresolved candidate {item!r}")
                valid_range = self._validate_range(item.get("range"), "unresolvedCandidates")
                loc = self._convert_and_validate_location(uri, valid_range)
                if loc is None:
                    dropped_by_category[str(category)] += 1
                    continue
                converted_locations.append(loc)
                parsed.append(
                    FieldPathUnresolvedCandidate(
                        uri=uri,
                        relative_path=loc.get("relativePath"),
                        range=valid_range,
                        expression=expression,
                        category=category,
                        kind=kind,
                        reason=reason,
                    )
                )
            return parsed, converted_locations, dropped_by_category

        def normalize_response(self, response: object | None) -> list[ls_types.Location]:
            if not isinstance(response, dict):
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response (expected object, got {type(response).__name__})")
            payload = cast(dict[str, Any], response)

            raw_status = payload.get("status")
            if not isinstance(raw_status, str) or raw_status not in self._VALID_STATUSES:
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: unsupported status {raw_status!r}")
            status = cast(FieldPathCompletenessStatus, raw_status)

            reason: str | None = None
            if "reason" in payload and payload["reason"] is not None:
                raw_reason = payload["reason"]
                if not isinstance(raw_reason, str) or not raw_reason:
                    raise SolidLSPException(f"Invalid {self._RPC_NAME} response: 'reason' must be a non-empty string")
                reason = raw_reason

            raw_workspace_scope = payload.get("workspaceScope")
            if raw_workspace_scope != self._VALID_WORKSPACE_SCOPE:
                raise SolidLSPException(
                    f"Invalid {self._RPC_NAME} response: 'workspaceScope' must be {self._VALID_WORKSPACE_SCOPE!r}, got {raw_workspace_scope!r}"
                )
            workspace_scope: str = self._VALID_WORKSPACE_SCOPE

            raw_produced_status = payload.get("producedStatus")
            raw_consumed_status = payload.get("consumedStatus")
            if not isinstance(raw_produced_status, str) or raw_produced_status not in self._VALID_STATUSES:
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: invalid producedStatus {raw_produced_status!r}")
            if not isinstance(raw_consumed_status, str) or raw_consumed_status not in self._VALID_STATUSES:
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: invalid consumedStatus {raw_consumed_status!r}")
            produced_status = cast(FieldPathCompletenessStatus, raw_produced_status)
            consumed_status = cast(FieldPathCompletenessStatus, raw_consumed_status)

            raw_max_depth = payload.get("maxDepth")
            if type(raw_max_depth) is not int or not (1 <= raw_max_depth <= self._MAX_DEPTH_CAP):
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: 'maxDepth' must be an int in 1..{self._MAX_DEPTH_CAP}")
            if raw_max_depth != self.max_depth:
                raise SolidLSPException(
                    f"Invalid {self._RPC_NAME} response: returned maxDepth={raw_max_depth} does not match requested maxDepth={self.max_depth}"
                )
            raw_truncated_by_depth = payload.get("truncatedByDepth")
            if type(raw_truncated_by_depth) is not bool:
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: 'truncatedByDepth' must be a boolean")
            raw_field_count = payload.get("fieldCount")
            if type(raw_field_count) is not int or not (0 <= raw_field_count <= self._MAX_NODE_CAP):
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: 'fieldCount' must be an int in 0..{self._MAX_NODE_CAP}")

            if "failedFiles" not in payload or "skippedFiles" not in payload or "unresolvedCandidates" not in payload:
                raise SolidLSPException(
                    f"Invalid {self._RPC_NAME} response: 'failedFiles', 'skippedFiles', and 'unresolvedCandidates' are required."
                )
            failed_files = self._parse_string_list(payload.get("failedFiles"), "failedFiles", allow_none=False)
            skipped_files = self._parse_string_list(payload.get("skippedFiles"), "skippedFiles", allow_none=False)

            if status == "unsupported" and reason is None:
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: 'unsupported' status requires a non-empty reason.")
            if status == "complete" and reason is not None:
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: 'complete' status cannot carry a reason.")
            if status == "partial" and reason is None:
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: 'partial' status requires a non-empty reason.")

            all_locations: list[ls_types.Location] = []
            query_info: StructShapeQueryInfo | None = None
            if "query" in payload and payload["query"] is not None:
                query_info, query_loc = self._parse_query(payload["query"])
                if query_loc is not None:
                    all_locations.append(query_loc)
            elif status != "unsupported":
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: status={status!r} requires 'query'.")

            node_counter = [0]
            fields, field_locs, raw_any_node_partial, dropped_prod_sites, dropped_cons_sites = self._parse_fields(
                payload.get("fields"),
                expected_prefix=[],
                depth=1,
                max_depth=raw_max_depth,
                node_counter=node_counter,
            )
            all_locations.extend(field_locs)

            if raw_field_count != node_counter[0]:
                raise SolidLSPException(
                    f"Invalid {self._RPC_NAME} response: fieldCount={raw_field_count} does not match actual recursive node count {node_counter[0]}."
                )

            raw_candidates = payload.get("unresolvedCandidates")
            candidates, cand_locs, cand_drops = self._parse_unresolved_candidates(raw_candidates)
            all_locations.extend(cand_locs)

            # Enforce strict pre-drop cross-field invariants
            if status == "unsupported":
                if (
                    raw_produced_status != "unsupported"
                    or raw_consumed_status != "unsupported"
                    or bool(fields)
                    or raw_field_count != 0
                    or raw_truncated_by_depth is not False
                ):
                    raise SolidLSPException(
                        f"Invalid {self._RPC_NAME} response: 'unsupported' status requires producedStatus='unsupported', "
                        "consumedStatus='unsupported', empty fields, fieldCount=0, and truncatedByDepth=False."
                    )
            elif status == "complete":
                if (
                    failed_files
                    or skipped_files
                    or cast(list[Any], raw_candidates)
                    or raw_produced_status != "complete"
                    or raw_consumed_status != "complete"
                    or raw_any_node_partial
                ):
                    raise SolidLSPException(
                        f"Invalid {self._RPC_NAME} response: 'complete' status cannot carry failedFiles, skippedFiles, "
                        "unresolvedCandidates, non-complete producedStatus/consumedStatus, or partial field nodes."
                    )
            elif status == "partial":
                if "unsupported" in (raw_produced_status, raw_consumed_status):
                    raise SolidLSPException(
                        f"Invalid {self._RPC_NAME} response: 'partial' status cannot contain 'unsupported' producedStatus/consumedStatus."
                    )
                if (
                    raw_produced_status == "complete"
                    and raw_consumed_status == "complete"
                    and not raw_any_node_partial
                    and not cast(list[Any], raw_candidates)
                    and not failed_files
                    and not skipped_files
                ):
                    raise SolidLSPException(
                        f"Invalid {self._RPC_NAME} response: 'partial' status requires at least one partial category/node, "
                        "unresolved candidate, failed file, or skipped file."
                    )

            # Category-scoped post-drop downgrades
            producer_impacted = dropped_prod_sites > 0 or cand_drops["producer"] > 0 or cand_drops["all"] > 0
            consumed_impacted = (
                dropped_cons_sites > 0 or cand_drops["reader"] > 0 or cand_drops["existence_check"] > 0 or cand_drops["all"] > 0
            )
            if producer_impacted and produced_status == "complete":
                produced_status = "partial"
            if consumed_impacted and consumed_status == "complete":
                consumed_status = "partial"

            total_non_query_drops = dropped_prod_sites + dropped_cons_sites + sum(cand_drops.values())
            if total_non_query_drops > 0:
                if status == "complete":
                    status = "partial"
                # Reconstruct a sanitized summary from retained metadata rather than forwarding raw
                # MLS free-text reasons that may quote source fragments from filtered locations.
                safe_parts: list[str] = [
                    f"Filtered out {total_non_query_drops} location(s) (outside repository, ignored, symlinked, or nonexistent path)."
                ]
                if candidates:
                    retained_kinds = sorted({c.kind for c in candidates})
                    safe_parts.append(f"Retained {len(candidates)} unresolved candidate(s) ({', '.join(retained_kinds)}).")
                if failed_files:
                    safe_parts.append(f"{len(failed_files)} workspace file(s) failed to index.")
                if skipped_files:
                    safe_parts.append(f"{len(skipped_files)} workspace file(s) were skipped due to size limits.")
                reason = " ".join(safe_parts)

            self.parsed_result = StructShapeResult(
                status=status,
                reason=reason,
                workspace_scope=workspace_scope,
                query=query_info,
                produced_status=produced_status,
                consumed_status=consumed_status,
                max_depth=raw_max_depth,
                truncated_by_depth=raw_truncated_by_depth,
                field_count=raw_field_count,
                fields=fields,
                unresolved_candidates=candidates,
                failed_files=failed_files,
                skipped_files=skipped_files,
                dropped_locations=list(self.dropped_locations),
            )
            return all_locations

    def _validate_struct_shape_query_path(self, relative_file_path: str) -> tuple[str | None, DroppedReferenceLocation | None]:
        """Validate a struct-shape query target BEFORE opening the file or sending didOpen/RPC."""
        if not isinstance(relative_file_path, str) or not relative_file_path:
            return None, DroppedReferenceLocation(uri="", reason="invalid_item")
        raw_posix = relative_file_path.replace("\\", "/")
        if os.path.isabs(relative_file_path) or ".." in pathlib.PurePosixPath(raw_posix).parts:
            return None, DroppedReferenceLocation(uri="", reason="outside_repository")

        abs_path = os.path.normpath(os.path.join(self.repository_root_path, relative_file_path))
        workspace_folders = list(getattr(self, "_abs_workspace_folders_all", None) or [self.repository_root_path])
        matched_folder = next(
            (folder for folder in workspace_folders if self._is_path_within_folder(abs_path, folder)),
            None,
        )
        if matched_folder is None:
            return None, DroppedReferenceLocation(uri="", reason="outside_repository")

        config = getattr(self, "config", None)
        is_trusted = bool(getattr(config, "is_project_trusted", False)) if config is not None else False
        if not is_trusted:
            if self._has_symlink_or_junction_on_path(matched_folder, abs_path):
                return None, DroppedReferenceLocation(uri="", reason="outside_repository")
            try:
                resolved_abs = str(pathlib.Path(abs_path).resolve())
                resolved_folder = str(pathlib.Path(matched_folder).resolve())
                if not self._is_path_within_folder(resolved_abs, resolved_folder):
                    return None, DroppedReferenceLocation(uri="", reason="outside_repository")
            except OSError:
                return None, DroppedReferenceLocation(uri="", reason="nonexistent_path")

        try:
            rel_from_root = os.path.relpath(abs_path, self.repository_root_path)
        except ValueError:
            return None, DroppedReferenceLocation(uri="", reason="outside_repository")

        if self.is_ignored_path(relative_file_path, check_path_for_ignored_dirnames=True) or (
            not rel_from_root.startswith("..") and self.is_ignored_path(rel_from_root, check_path_for_ignored_dirnames=True)
        ):
            return None, DroppedReferenceLocation(uri="", reason="ignored_path")

        if not os.path.exists(abs_path):
            return None, DroppedReferenceLocation(uri="", reason="nonexistent_path")

        return abs_path, None

    def request_struct_shape_with_status(
        self,
        relative_file_path: str,
        line: int,
        column: int,
        max_depth: int = 4,
    ) -> StructShapeResult:
        session = self._require_protocol_session()

        if type(max_depth) is not int or not (1 <= max_depth <= 8):
            raise ValueError(f"max_depth must be an integer between 1 and 8; got {max_depth!r}")

        if not session.index_workspace:
            return StructShapeResult.unsupported(self.get_unsupported_struct_shape_reason(), max_depth=max_depth)

        validated_abs_path, rejected_drop = self._validate_struct_shape_query_path(relative_file_path)
        if rejected_drop is not None or validated_abs_path is None:
            return StructShapeResult.unsupported(
                "Query location was rejected before opening (outside repository, ignored, symlinked, or nonexistent path).",
                max_depth=max_depth,
                dropped_locations=[rejected_drop] if rejected_drop is not None else [],
            )

        request = self._MatlabStructShapeRequest(self, relative_file_path, line, column, max_depth=max_depth)
        request.execute()
        dropped = list(request.dropped_locations)
        if request.query_dropped:
            return StructShapeResult.unsupported(
                "Query location was filtered out (outside repository, ignored, symlinked, or nonexistent path).",
                max_depth=max_depth,
                dropped_locations=dropped,
            )
        assert request.parsed_result is not None
        return request.parsed_result

    class _MatlabOutgoingCallsRequest(SolidLanguageServer.SymbolLocationRequest):
        _RPC_NAME = "matlab/outgoingCallsWithStatus"
        _VALID_STATUSES = frozenset({"complete", "partial", "unsupported"})
        _VALID_ANALYSIS_SCOPE = "targeted_depth_one"
        _VALID_CALLER_KINDS = frozenset(
            {"function", "local_function", "nested_function", "method", "static_method", "constructor", "script"}
        )
        _VALID_TARGET_KINDS = frozenset(
            {
                "function",
                "local_function",
                "nested_function",
                "private_function",
                "method",
                "static_method",
                "constructor",
                "class",
                "script",
                "builtin",
                "unknown",
            }
        )
        _VALID_EDGE_KINDS = frozenset(
            {
                "direct_call",
                "constructor",
                "superclass_call",
                "function_handle",
                "arguments_validator",
                "dynamic_literal_call",
            }
        )
        _VALID_UNRESOLVED_KINDS = frozenset(
            {
                "untyped_receiver",
                "indirect_handle_call",
                "dynamic_dispatch",
                "eval_taint",
                "ambiguous",
                "release_ambiguous",
                "unsupported",
                "not_found",
            }
        )

        def __init__(self, language_server: "MatlabLanguageServer", relative_file_path: str, line: int, column: int) -> None:
            super().__init__(language_server, relative_file_path, line, column, request_name=self._RPC_NAME)
            self.enforce_workspace_containment = True
            self.parsed_result: OutgoingCallsResult | None = None
            self.caller_dropped: bool = False

        def send_request(self) -> object | None:
            return self.language_server.server.send_request(
                self._RPC_NAME,
                {
                    "textDocument": {"uri": self.language_server._resolve_file_uri(self.relative_file_path)},
                    "position": {"line": self.line, "character": self.column},
                },
            )

        @classmethod
        def _validate_range(cls, value: object, context: str) -> ls_types.Range:
            return MatlabLanguageServer._MatlabReferencesWithStatusRequest._validate_lsp_range(value, context, rpc_name=cls._RPC_NAME)

        @classmethod
        def _parse_string_list(cls, value: object, field_name: str, *, allow_none: bool = False) -> list[str]:
            return MatlabLanguageServer._MatlabReferencesWithStatusRequest._parse_string_list(
                value, field_name, allow_none=allow_none, rpc_name=cls._RPC_NAME
            )

        @classmethod
        def _parse_range_list(cls, value: object, field_name: str) -> list[ls_types.Range]:
            if not isinstance(value, list) or not value:
                raise SolidLSPException(f"Invalid {cls._RPC_NAME} response: '{field_name}' must be a non-empty list of LSP ranges")
            return [cls._validate_range(r, field_name) for r in value]

        def _parse_caller(self, raw_caller: object) -> tuple[OutgoingCallerInfo | None, ls_types.Location | None]:
            if not isinstance(raw_caller, dict):
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: 'caller' must be an object")
            item = cast(dict[str, Any], raw_caller)
            uri = item.get("uri")
            name = item.get("name")
            qualified_name = item.get("qualifiedName")
            kind = item.get("kind")
            if (
                not isinstance(uri, str)
                or not uri
                or not isinstance(name, str)
                or not name
                or not isinstance(qualified_name, str)
                or not qualified_name
                or not isinstance(kind, str)
                or kind not in self._VALID_CALLER_KINDS
            ):
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: malformed caller object: {item!r}")
            valid_range = self._validate_range(item.get("range"), "caller.range")
            valid_sel_range = self._validate_range(item.get("selectionRange"), "caller.selectionRange")
            loc = self.convert_location_item({"uri": uri, "range": valid_sel_range})
            if loc is None:
                self.caller_dropped = True
                return None, None
            return (
                OutgoingCallerInfo(
                    uri=uri,
                    relative_path=loc.get("relativePath"),
                    name=name,
                    qualified_name=qualified_name,
                    kind=kind,
                    range=valid_range,
                    selection_range=valid_sel_range,
                ),
                loc,
            )

        def _parse_workspace_callees(self, raw_callees: object) -> tuple[list[OutgoingWorkspaceCallee], list[ls_types.Location], int]:
            if not isinstance(raw_callees, list):
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: 'workspaceCallees' must be a list")
            parsed: list[OutgoingWorkspaceCallee] = []
            locs: list[ls_types.Location] = []
            dropped_count = 0
            for raw_item in raw_callees:
                if not isinstance(raw_item, dict):
                    raise SolidLSPException(f"Invalid {self._RPC_NAME} response: malformed item in workspaceCallees")
                item = cast(dict[str, Any], raw_item)
                uri = item.get("uri")
                name = item.get("name")
                qualified_name = item.get("qualifiedName")
                kind = item.get("kind")
                is_virtual = item.get("isVirtualDispatch")
                if (
                    not isinstance(uri, str)
                    or not uri
                    or not isinstance(name, str)
                    or not name
                    or not isinstance(qualified_name, str)
                    or not qualified_name
                    or not isinstance(kind, str)
                    or kind not in self._VALID_TARGET_KINDS
                    or type(is_virtual) is not bool
                ):
                    raise SolidLSPException(f"Invalid {self._RPC_NAME} response: malformed workspaceCallee: {item!r}")
                edge_kinds = self._parse_string_list(item.get("edgeKinds"), "workspaceCallees[].edgeKinds")
                if not edge_kinds or any(ek not in self._VALID_EDGE_KINDS for ek in edge_kinds):
                    raise SolidLSPException(f"Invalid {self._RPC_NAME} response: invalid edgeKinds {edge_kinds!r}")
                valid_range = self._validate_range(item.get("range"), "workspaceCallees[].range")
                valid_sel = self._validate_range(item.get("selectionRange"), "workspaceCallees[].selectionRange")
                from_ranges = self._parse_range_list(item.get("fromRanges"), "workspaceCallees[].fromRanges")
                expressions = self._parse_string_list(item.get("expressions"), "workspaceCallees[].expressions")
                loc = self.convert_location_item({"uri": uri, "range": valid_sel})
                if loc is None:
                    dropped_count += 1
                    continue
                locs.append(loc)
                parsed.append(
                    OutgoingWorkspaceCallee(
                        uri=uri,
                        relative_path=loc.get("relativePath"),
                        name=name,
                        qualified_name=qualified_name,
                        kind=kind,
                        range=valid_range,
                        selection_range=valid_sel,
                        edge_kinds=edge_kinds,
                        is_virtual_dispatch=is_virtual,
                        from_ranges=from_ranges,
                        expressions=expressions,
                    )
                )
            return parsed, locs, dropped_count

        def _parse_external_callees(self, raw_externals: object) -> list[OutgoingExternalCallee]:
            if not isinstance(raw_externals, list):
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: 'externalCallees' must be a list")
            parsed: list[OutgoingExternalCallee] = []
            for raw_item in raw_externals:
                if not isinstance(raw_item, dict):
                    raise SolidLSPException(f"Invalid {self._RPC_NAME} response: malformed item in externalCallees")
                item = cast(dict[str, Any], raw_item)
                qualified_name = item.get("qualifiedName")
                kind = item.get("kind")
                is_virtual = item.get("isVirtualDispatch")
                if (
                    not isinstance(qualified_name, str)
                    or not qualified_name
                    or not isinstance(kind, str)
                    or kind not in self._VALID_TARGET_KINDS
                    or type(is_virtual) is not bool
                ):
                    raise SolidLSPException(f"Invalid {self._RPC_NAME} response: malformed externalCallee: {item!r}")
                uri = item.get("uri")
                if uri is not None and not isinstance(uri, str):
                    raise SolidLSPException(f"Invalid {self._RPC_NAME} response: externalCallees[].uri must be a string")
                fs_path = item.get("fsPath")
                if fs_path is not None and not isinstance(fs_path, str):
                    raise SolidLSPException(f"Invalid {self._RPC_NAME} response: externalCallees[].fsPath must be a string")
                edge_kinds = self._parse_string_list(item.get("edgeKinds"), "externalCallees[].edgeKinds")
                if not edge_kinds or any(ek not in self._VALID_EDGE_KINDS for ek in edge_kinds):
                    raise SolidLSPException(f"Invalid {self._RPC_NAME} response: invalid external edgeKinds {edge_kinds!r}")
                from_ranges = self._parse_range_list(item.get("fromRanges"), "externalCallees[].fromRanges")
                expressions = self._parse_string_list(item.get("expressions"), "externalCallees[].expressions")
                parsed.append(
                    OutgoingExternalCallee(
                        qualified_name=qualified_name,
                        kind=kind,
                        uri=uri,
                        fs_path=fs_path,
                        edge_kinds=edge_kinds,
                        is_virtual_dispatch=is_virtual,
                        from_ranges=from_ranges,
                        expressions=expressions,
                    )
                )
            return parsed

        def _parse_unresolved_calls(self, raw_unresolved: object) -> list[OutgoingUnresolvedCall]:
            if not isinstance(raw_unresolved, list):
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: 'unresolvedCalls' must be a list")
            parsed: list[OutgoingUnresolvedCall] = []
            for raw_item in raw_unresolved:
                if not isinstance(raw_item, dict):
                    raise SolidLSPException(f"Invalid {self._RPC_NAME} response: malformed item in unresolvedCalls")
                item = cast(dict[str, Any], raw_item)
                expression = item.get("expression")
                kind = item.get("kind")
                reason = item.get("reason")
                if (
                    not isinstance(expression, str)
                    or not expression
                    or not isinstance(kind, str)
                    or kind not in self._VALID_UNRESOLVED_KINDS
                    or not isinstance(reason, str)
                    or not reason
                ):
                    raise SolidLSPException(f"Invalid {self._RPC_NAME} response: malformed unresolvedCall: {item!r}")
                valid_range = self._validate_range(item.get("range"), "unresolvedCalls[].range")
                candidates: list[DefinitionCandidate] = []
                raw_cands = item.get("candidates")
                if raw_cands is not None:
                    if not isinstance(raw_cands, list):
                        raise SolidLSPException(f"Invalid {self._RPC_NAME} response: unresolvedCalls[].candidates must be a list")
                    for raw_cand in raw_cands:
                        if not isinstance(raw_cand, dict) or not isinstance(raw_cand.get("label"), str):
                            raise SolidLSPException(f"Invalid {self._RPC_NAME} response: malformed unresolvedCall candidate")
                        cand_uri = raw_cand.get("uri")
                        cand_range = (
                            self._validate_range(raw_cand["range"], "unresolvedCalls[].candidates[].range")
                            if raw_cand.get("range") is not None
                            else None
                        )
                        candidates.append(
                            DefinitionCandidate(
                                label=raw_cand["label"],
                                uri=cand_uri if isinstance(cand_uri, str) else None,
                                range=cand_range,
                            )
                        )
                parsed.append(
                    OutgoingUnresolvedCall(
                        range=valid_range,
                        expression=expression,
                        kind=kind,
                        reason=reason,
                        candidates=candidates,
                    )
                )
            return parsed

        def normalize_response(self, response: object | None) -> list[ls_types.Location]:
            if not isinstance(response, dict):
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: expected object, got {type(response).__name__}")
            payload = cast(dict[str, Any], response)
            raw_status = payload.get("status")
            if not isinstance(raw_status, str) or raw_status not in self._VALID_STATUSES:
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: unsupported status {raw_status!r}")
            status = cast(OutgoingCallsCompletenessStatus, raw_status)

            raw_reason = payload.get("reason")
            reason: str | None = None
            if raw_reason is not None:
                if not isinstance(raw_reason, str) or not raw_reason:
                    raise SolidLSPException(f"Invalid {self._RPC_NAME} response: 'reason' must be a non-empty string")
                reason = raw_reason

            raw_scope = payload.get("analysisScope")
            if raw_scope != self._VALID_ANALYSIS_SCOPE:
                raise SolidLSPException(
                    f"Invalid {self._RPC_NAME} response: 'analysisScope' must be {self._VALID_ANALYSIS_SCOPE!r}, got {raw_scope!r}"
                )

            if status == "unsupported" and reason is None:
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: 'unsupported' status requires a non-empty reason.")
            if status == "complete" and reason is not None:
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: 'complete' status cannot carry a reason.")
            if status == "partial" and reason is None:
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: 'partial' status requires a non-empty reason.")

            all_locations: list[ls_types.Location] = []
            caller_info: OutgoingCallerInfo | None = None
            if "caller" in payload and payload["caller"] is not None:
                caller_info, caller_loc = self._parse_caller(payload["caller"])
                if caller_loc is not None:
                    all_locations.append(caller_loc)
            elif status != "unsupported":
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: status={status!r} requires 'caller'.")

            workspace_callees, callee_locs, dropped_callees = self._parse_workspace_callees(payload.get("workspaceCallees"))
            external_callees = self._parse_external_callees(payload.get("externalCallees"))
            unresolved_calls = self._parse_unresolved_calls(payload.get("unresolvedCalls"))
            all_locations.extend(callee_locs)

            if status == "unsupported" and (workspace_callees or dropped_callees > 0 or external_callees or unresolved_calls):
                raise SolidLSPException(
                    f"Invalid {self._RPC_NAME} response: 'unsupported' status cannot carry callees or unresolved calls."
                )
            if status == "complete" and unresolved_calls:
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: 'complete' status cannot carry unresolvedCalls.")
            if status == "partial" and not unresolved_calls:
                raise SolidLSPException(f"Invalid {self._RPC_NAME} response: 'partial' status requires non-empty unresolvedCalls.")

            if dropped_callees > 0 and status in ("complete", "partial"):
                if status == "complete":
                    status = "partial"
                drop_msg = (
                    f"Filtered out {dropped_callees} workspace callee location(s) (outside repository, ignored, or nonexistent path)."
                )
                reason = f"{reason}; {drop_msg}" if reason else drop_msg

            self.parsed_result = OutgoingCallsResult(
                status=status,
                reason=reason,
                analysis_scope=self._VALID_ANALYSIS_SCOPE,
                caller=caller_info,
                workspace_callees=workspace_callees,
                external_callees=external_callees,
                unresolved_calls=unresolved_calls,
                dropped_locations=list(self.dropped_locations),
            )
            return all_locations

    def request_outgoing_calls_with_status(self, relative_file_path: str, line: int, column: int) -> OutgoingCallsResult:
        self._require_protocol_session()

        request = self._MatlabOutgoingCallsRequest(self, relative_file_path, line, column)
        request.execute()
        dropped = list(request.dropped_locations)
        if request.caller_dropped:
            return OutgoingCallsResult.unsupported(
                "Caller location was filtered out (outside repository, ignored, or nonexistent path).",
                dropped_locations=dropped,
            )
        assert request.parsed_result is not None
        return request.parsed_result

    @staticmethod
    def _norm_platform_path(path: str) -> str:
        return os.path.normcase(os.path.normpath(path.replace("\\", os.sep).replace("/", os.sep)))

    def _is_symlink_or_junction(self, path: str | pathlib.Path) -> bool:
        return is_symlink_or_junction(path)

    @classmethod
    def _has_symlink_or_junction_on_path(cls, root_abs: str, target_abs: str) -> bool:
        try:
            rel = os.path.relpath(target_abs, root_abs)
        except ValueError:
            return True
        if rel.startswith(".."):
            return True
        cur = root_abs
        if is_symlink_or_junction(cur):
            return True
        if rel == ".":
            return False
        for part in pathlib.Path(rel).parts:
            if part in ("", "."):
                continue
            cur = os.path.join(cur, part)
            if is_symlink_or_junction(cur):
                return True
        return False

    _SYMBOL_SEGMENT_OVERLOAD_RE: ClassVar[re.Pattern[str]] = re.compile(r"^(.*)\[(\d+)\]$")
    _SHA256_HEX_RE: ClassVar[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")

    def request_workspace_symbol(self, query: str) -> list[ls_types.UnifiedSymbolInformation] | None:
        """
        Refuse raw ``workspace/symbol`` requests so callers cannot bypass maintained-protocol
        readiness, ``index_workspace`` limits, or containment and trust filtering.
        Call :meth:`request_symbol_query` instead.
        """
        raise SolidLSPException(
            "MATLAB workspace symbol search requires the maintained symbol catalog protocol; "
            "call request_symbol_query() instead of request_workspace_symbol()."
        )

    @classmethod
    def _parse_selector_segment(cls, raw_segment: str, *, full_pattern: str) -> SymbolQueryPathSegment:
        if not raw_segment:
            raise ValueError(f"Invalid symbol pattern with empty segment: {full_pattern!r}")
        match = cls._SYMBOL_SEGMENT_OVERLOAD_RE.match(raw_segment)
        if match is not None:
            name, idx_str = match.group(1), match.group(2)
            if not name:
                raise ValueError(f"Invalid symbol pattern with empty name before overload index: {full_pattern!r}")
            return SymbolQueryPathSegment(name=name, overload_index=int(idx_str))
        return SymbolQueryPathSegment(name=raw_segment)

    def parse_symbol_query_selector(
        self,
        name_path_pattern: str,
        *,
        substring_matching: bool = False,
    ) -> SymbolQuerySelector:
        """
        Parse a MATLAB symbol query pattern into a typed :data:`SymbolQuerySelector`.

        Single canonical grammar:
        - Optional leading ``/`` anchors the match to the start of the qualified path or file-local path.
        - Optional trailing ``/`` is stripped.
        - If the first ``/``-delimited component contains ``.``, it is parsed as a
          :class:`SymbolQueryQualifiedNameSelector` (dotted namespace/class/member path,
          preserving opaque dotted names like ``get.Prop`` and converter methods, plus any
          subsequent ``/``-delimited local/nested segments).
        - Otherwise, all ``/``-delimited components are parsed as a
          :class:`SymbolQueryNamePathSelector`.
        """
        if not isinstance(name_path_pattern, str) or not name_path_pattern.strip():
            raise ValueError("name_path_pattern must be a non-empty string.")

        anchored = name_path_pattern.startswith("/")
        trimmed = name_path_pattern[1:] if anchored else name_path_pattern
        if trimmed.endswith("/"):
            trimmed = trimmed[:-1]
        if not trimmed:
            raise ValueError(f"Invalid empty symbol pattern: {name_path_pattern!r}")

        parts = trimmed.split("/")
        if any(not part for part in parts):
            raise ValueError(f"Invalid symbol pattern with empty segment: {name_path_pattern!r}")

        match_mode: SymbolMatchMode
        if anchored:
            match_mode = "anchored_substring" if substring_matching else "exact"
        else:
            match_mode = "substring" if substring_matching else "suffix"

        if "." in parts[0]:
            head_seg = self._parse_selector_segment(parts[0], full_pattern=name_path_pattern)
            if head_seg.name.startswith(".") or ".." in head_seg.name:
                raise ValueError(f"Invalid dotted qualified symbol pattern: {name_path_pattern!r}")
            local_segments = tuple(self._parse_selector_segment(p, full_pattern=name_path_pattern) for p in parts[1:])
            return SymbolQueryQualifiedNameSelector(
                qualified_path=head_seg.name,
                overload_index=head_seg.overload_index,
                local_segments=local_segments,
                match_mode=match_mode,
            )

        segments = tuple(self._parse_selector_segment(p, full_pattern=name_path_pattern) for p in parts)
        return SymbolQueryNamePathSelector(segments=segments, match_mode=match_mode)

    @staticmethod
    def _serialize_wire_match_mode(match_mode: SymbolMatchMode) -> str:
        if match_mode == "anchored_substring":
            return "anchoredSubstring"
        return match_mode

    @staticmethod
    def _serialize_wire_segment(seg: SymbolQueryPathSegment) -> dict[str, Any]:
        payload: dict[str, Any] = {"name": seg.name}
        if seg.overload_index is not None:
            payload["overloadIndex"] = seg.overload_index
        return payload

    @classmethod
    def _serialize_wire_selector(cls, selector: SymbolQuerySelector) -> dict[str, Any]:
        if isinstance(selector, SymbolQueryAllSelector):
            payload: dict[str, Any] = {"kind": "all"}
            if selector.top_level_only:
                payload["topLevelOnly"] = True
            return payload
        if isinstance(selector, SymbolQueryNamePathSelector):
            if not selector.segments:
                raise ValueError("SymbolQueryNamePathSelector requires at least one segment.")
            return {
                "kind": "namePath",
                "segments": [cls._serialize_wire_segment(s) for s in selector.segments],
                "matchMode": cls._serialize_wire_match_mode(selector.match_mode),
            }
        if isinstance(selector, SymbolQueryQualifiedNameSelector):
            if not selector.qualified_path:
                raise ValueError("SymbolQueryQualifiedNameSelector requires a non-empty qualified_path.")
            q_payload: dict[str, Any] = {
                "kind": "qualifiedName",
                "qualifiedPath": selector.qualified_path,
                "matchMode": cls._serialize_wire_match_mode(selector.match_mode),
            }
            if selector.overload_index is not None:
                q_payload["overloadIndex"] = selector.overload_index
            if selector.local_segments:
                q_payload["localSegments"] = [cls._serialize_wire_segment(s) for s in selector.local_segments]
            return q_payload
        raise ValueError(f"Unsupported symbol query selector type: {type(selector).__name__}")

    @staticmethod
    def _validate_symbol_query_range(raw: object, context: str) -> ls_types.Range:
        if not isinstance(raw, dict):
            raise SolidLSPException(f"Invalid matlab/querySymbols response: {context} must be an object.")
        raw_dict = cast(dict[str, Any], raw)
        start = raw_dict.get("start")
        end = raw_dict.get("end")
        if not isinstance(start, dict) or not isinstance(end, dict):
            raise SolidLSPException(f"Invalid matlab/querySymbols response: {context} missing start/end positions.")
        start_dict = cast(dict[str, Any], start)
        end_dict = cast(dict[str, Any], end)
        s_line = start_dict.get("line")
        s_char = start_dict.get("character")
        e_line = end_dict.get("line")
        e_char = end_dict.get("character")
        if (
            type(s_line) is not int
            or type(s_char) is not int
            or type(e_line) is not int
            or type(e_char) is not int
            or s_line < 0
            or s_char < 0
            or e_line < 0
            or e_char < 0
            or (e_line, e_char) < (s_line, s_char)
        ):
            raise SolidLSPException(f"Invalid matlab/querySymbols response: malformed range in {context}: {raw!r}")
        return ls_types.Range(
            start=ls_types.Position(line=s_line, character=s_char),
            end=ls_types.Position(line=e_line, character=e_char),
        )

    @staticmethod
    def _parse_string_list(raw: object, field_name: str) -> list[str]:
        if not isinstance(raw, list):
            raise SolidLSPException(f"Invalid matlab/querySymbols response: '{field_name}' must be a list.")
        items: list[str] = []
        for idx, item in enumerate(raw):
            if not isinstance(item, str) or not item:
                raise SolidLSPException(f"Invalid matlab/querySymbols response: '{field_name}[{idx}]' must be a non-empty string.")
            items.append(item)
        return items

    def _normalize_query_diagnostic_path(self, raw_entry: str, *, all_folders: list[str], is_trusted: bool) -> str:
        """Convert a server-reported failed/skipped URI into a safe repository-relative path or redact."""
        lowered = raw_entry.lower()
        if lowered.startswith("file://"):
            try:
                abs_path = PathUtils.uri_to_path(raw_entry)
            except Exception:
                return "<unresolved_path>"
        elif os.path.isabs(raw_entry):
            abs_path = raw_entry
        elif "://" in raw_entry or re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", raw_entry):
            return "<unresolved_path>"
        else:
            if ".." in pathlib.PurePath(raw_entry.replace("\\", "/")).parts:
                return "<unresolved_path>"
            return raw_entry

        matched_folder = next((folder for folder in all_folders if self._is_path_within_folder(abs_path, folder)), None)
        if matched_folder is None:
            return "<unresolved_path>"
        if not is_trusted:
            if self._has_symlink_or_junction_on_path(matched_folder, abs_path):
                return "<unresolved_path>"
            try:
                resolved_abs = str(pathlib.Path(abs_path).resolve())
                resolved_folder = str(pathlib.Path(matched_folder).resolve())
                if not self._is_path_within_folder(resolved_abs, resolved_folder):
                    return "<unresolved_path>"
            except OSError:
                return "<unresolved_path>"
        try:
            rel_path = os.path.relpath(abs_path, self.repository_root_path)
        except ValueError:
            return "<unresolved_path>"
        if rel_path.startswith(".."):
            return "<unresolved_path>"
        return rel_path

    def _validate_and_resolve_query_scope(
        self,
        query: SymbolQuery,
        *,
        all_folders: list[str],
        is_trusted: bool,
    ) -> tuple[dict[str, Any], str | None]:
        """Validate scope target existence, kind, trust containment, and ignore rules prior to RPC."""
        if query.scope_kind == "workspace":
            if query.scope_relative_path is not None:
                raise ValueError("scope_relative_path must be None when scope_kind is 'workspace'.")
            return ({"kind": "workspace"}, None)

        if not query.scope_relative_path:
            raise ValueError(f"scope_relative_path is required when scope_kind is {query.scope_kind!r}.")

        scope_abs_path = os.path.normpath(os.path.join(self.repository_root_path, query.scope_relative_path))
        if not os.path.exists(scope_abs_path):
            raise FileNotFoundError(f"Target path does not exist: {scope_abs_path}")

        if query.scope_kind == "file" and not os.path.isfile(scope_abs_path):
            raise ValueError(f"Expected file path for file-scoped symbol query, got: {query.scope_relative_path}")
        if query.scope_kind == "directory" and not os.path.isdir(scope_abs_path):
            raise ValueError(f"Expected directory path for directory-scoped symbol query, got: {query.scope_relative_path}")

        matched_folder = next((folder for folder in all_folders if self._is_path_within_folder(scope_abs_path, folder)), None)
        if matched_folder is None:
            matched_folder, scope_abs_path = self._match_workspace_folder(scope_abs_path)
        if not is_trusted:
            if matched_folder is None or self._has_symlink_or_junction_on_path(matched_folder, scope_abs_path):
                raise ValueError(f"Path {scope_abs_path} is outside of configured workspaces or traverses a symlink/junction.")
            self.PathWorkspaceStatus.from_abs_resolved_path(pathlib.Path(scope_abs_path).resolve(), self).check_within_workspace_or_raise()
        else:
            if query.scope_kind == "file":
                if matched_folder is None:
                    raise ValueError(f"Path {scope_abs_path} is outside of configured workspaces.")
            else:
                self.PathWorkspaceStatus.from_abs_resolved_path(
                    pathlib.Path(scope_abs_path).resolve(), self
                ).check_within_workspace_or_raise()

        rel_check = query.scope_relative_path
        if rel_check not in ("", "."):
            if self._is_path_within_folder(scope_abs_path, self.repository_root_path):
                try:
                    repo_rel = os.path.relpath(scope_abs_path, self.repository_root_path)
                except ValueError:
                    repo_rel = rel_check
                if repo_rel != "." and self.is_ignored_path(repo_rel, check_path_for_ignored_dirnames=True):
                    raise ValueError(f"Path is ignored: {query.scope_relative_path}")
            elif matched_folder is not None:
                try:
                    ws_rel = os.path.relpath(scope_abs_path, matched_folder)
                except ValueError:
                    ws_rel = ""
                if ws_rel and ws_rel != "." and not ws_rel.startswith(".."):
                    if self.is_ignored_path(ws_rel, check_path_for_ignored_dirnames=True, root_path=matched_folder):
                        raise ValueError(f"Path is ignored: {query.scope_relative_path}")

        scope_uri = pathlib.Path(scope_abs_path).as_uri()
        return ({"kind": query.scope_kind, "uri": scope_uri}, scope_abs_path)

    @dataclass(frozen=True, kw_only=True)
    class _DecodedSymbolQueryPayload:
        """Validated wire payload returned by ``matlab/querySymbols`` prior to project admission."""

        status: SymbolQueryCompletenessStatus
        reason: str | None
        matched_root_ids: list[str]
        symbols: list[CatalogSymbolRecord]
        symbols_by_id: dict[str, CatalogSymbolRecord]
        sources: list[SymbolSourceRevision]
        sources_by_uri: dict[str, SymbolSourceRevision]
        failed_files: list[str]
        skipped_files: list[str]

    @staticmethod
    def _compute_symbol_view_remaining_depths(
        root_ids: list[str],
        symbols_by_id: dict[str, CatalogSymbolRecord],
        *,
        max_depth: int,
        allowed_ids: set[str] | None = None,
    ) -> dict[str, int]:
        """Compute maximum remaining traversal depth per reachable symbol ID via multi-source BFS."""
        # seed multi-source frontier with every permitted matched root
        max_remaining: dict[str, int] = {}
        queue: deque[tuple[str, int]] = deque()
        for root_id in root_ids:
            if allowed_ids is not None and root_id not in allowed_ids:
                continue
            if root_id not in symbols_by_id or root_id in max_remaining:
                continue
            max_remaining[root_id] = max_depth
            queue.append((root_id, max_depth))

        # expand frontier in monotone non-increasing order of remaining depth
        while queue:
            current_id, rem = queue.popleft()
            if rem <= 0:
                continue
            rec = symbols_by_id[current_id]
            if rec.child_ids is None:
                continue
            next_rem = rem - 1
            for child_id in rec.child_ids:
                if allowed_ids is not None and child_id not in allowed_ids:
                    continue
                if child_id not in symbols_by_id or child_id in max_remaining:
                    continue
                max_remaining[child_id] = next_rem
                queue.append((child_id, next_rem))

        return max_remaining

    def _decode_symbol_query_response(
        self,
        response: object,
        *,
        query: SymbolQuery,
        query_depth: int,
    ) -> "MatlabLanguageServer._DecodedSymbolQueryPayload":
        """Validate and decode a raw ``matlab/querySymbols`` response payload."""
        # validate top-level status, echoed scope/view, lists, and completeness invariants
        if not isinstance(response, dict):
            raise SolidLSPException(f"Invalid matlab/querySymbols response: expected object, got {type(response).__name__}.")
        payload = cast(dict[str, Any], response)

        raw_status = payload.get("status")
        if raw_status not in ("complete", "partial", "unsupported"):
            raise SolidLSPException(f"Invalid matlab/querySymbols response: unsupported status {raw_status!r}.")
        status = cast(SymbolQueryCompletenessStatus, raw_status)

        raw_scope_kind = payload.get("scopeKind")
        if raw_scope_kind != query.scope_kind:
            raise SolidLSPException(
                f"Invalid matlab/querySymbols response: scopeKind {raw_scope_kind!r} does not match requested {query.scope_kind!r}."
            )
        raw_view = payload.get("view")
        if raw_view != query.view:
            raise SolidLSPException(f"Invalid matlab/querySymbols response: view {raw_view!r} does not match requested {query.view!r}.")

        raw_reason = payload.get("reason")
        if raw_reason is not None and not isinstance(raw_reason, str):
            raise SolidLSPException(f"Invalid matlab/querySymbols response: 'reason' must be a string if present, got {raw_reason!r}.")
        reason: str | None = raw_reason if isinstance(raw_reason, str) and raw_reason else None

        raw_failed = self._parse_string_list(payload.get("failedFiles"), "failedFiles")
        raw_skipped = self._parse_string_list(payload.get("skippedFiles"), "skippedFiles")
        matched_root_ids = self._parse_string_list(payload.get("matchedRootIds"), "matchedRootIds")
        if len(set(matched_root_ids)) != len(matched_root_ids):
            raise SolidLSPException("Invalid matlab/querySymbols response: duplicate IDs in 'matchedRootIds'.")

        raw_symbols = payload.get("symbols")
        if not isinstance(raw_symbols, list):
            raise SolidLSPException("Invalid matlab/querySymbols response: 'symbols' must be a list.")
        raw_sources = payload.get("sources")
        if not isinstance(raw_sources, list):
            raise SolidLSPException("Invalid matlab/querySymbols response: 'sources' must be a list.")

        if status == "complete" and (reason is not None or raw_failed or raw_skipped):
            raise SolidLSPException(
                "Invalid matlab/querySymbols response: 'complete' status must not carry a reason, failedFiles, or skippedFiles."
            )
        if status == "partial" and reason is None:
            raise SolidLSPException("Invalid matlab/querySymbols response: 'partial' status requires a non-empty reason.")
        if status == "unsupported":
            if reason is None:
                raise SolidLSPException("Invalid matlab/querySymbols response: 'unsupported' status requires a non-empty reason.")
            if matched_root_ids or raw_symbols or raw_sources:
                raise SolidLSPException(
                    "Invalid matlab/querySymbols response: 'unsupported' status must return empty matchedRootIds, symbols, and sources."
                )

        # decode and validate source revision records
        parsed_sources: list[SymbolSourceRevision] = []
        sources_by_uri: dict[str, SymbolSourceRevision] = {}
        for idx, raw_src in enumerate(raw_sources):
            if not isinstance(raw_src, dict):
                raise SolidLSPException(f"Invalid matlab/querySymbols response: sources[{idx}] must be an object.")
            src_dict = cast(dict[str, Any], raw_src)
            src_uri = src_dict.get("uri")
            lifecycle_state = src_dict.get("lifecycleState")
            open_version = src_dict.get("openVersion")
            raw_sha = src_dict.get("rawByteSha256")
            if not isinstance(src_uri, str) or not src_uri:
                raise SolidLSPException(f"Invalid matlab/querySymbols response: sources[{idx}].uri must be a non-empty string.")
            if src_uri in sources_by_uri:
                raise SolidLSPException(f"Invalid matlab/querySymbols response: duplicate source URI {src_uri!r}.")
            if lifecycle_state not in ("open", "closed"):
                raise SolidLSPException(f"Invalid matlab/querySymbols response: invalid lifecycleState {lifecycle_state!r}.")
            if open_version is not None:
                if lifecycle_state != "open" or type(open_version) is not int:
                    raise SolidLSPException(
                        f"Invalid matlab/querySymbols response: sources[{idx}].openVersion is only valid as an integer for open files."
                    )
            if raw_sha is not None:
                if not isinstance(raw_sha, str) or not self._SHA256_HEX_RE.fullmatch(raw_sha):
                    raise SolidLSPException(
                        f"Invalid matlab/querySymbols response: sources[{idx}].rawByteSha256 must be a 64-char lowercase hex digest."
                    )
            src_rec = SymbolSourceRevision(
                uri=src_uri,
                lifecycle_state=cast(Literal["open", "closed"], lifecycle_state),
                open_version=open_version,
                raw_byte_sha256=raw_sha,
            )
            parsed_sources.append(src_rec)
            sources_by_uri[src_uri] = src_rec

        # decode and validate projected symbol records
        parsed_symbols: list[CatalogSymbolRecord] = []
        symbols_by_id: dict[str, CatalogSymbolRecord] = {}
        symbol_uris: set[str] = set()
        for idx, raw_sym in enumerate(raw_symbols):
            if not isinstance(raw_sym, dict):
                raise SolidLSPException(f"Invalid matlab/querySymbols response: symbols[{idx}] must be an object.")
            sym_dict = cast(dict[str, Any], raw_sym)
            sym_id = sym_dict.get("id")
            name = sym_dict.get("name")
            raw_kind = sym_dict.get("kind")
            sym_uri = sym_dict.get("uri")
            name_path = sym_dict.get("namePath")
            container_name = sym_dict.get("containerName")
            if not isinstance(sym_id, str) or not sym_id:
                raise SolidLSPException(f"Invalid matlab/querySymbols response: symbols[{idx}].id must be a non-empty string.")
            if sym_id in symbols_by_id:
                raise SolidLSPException(f"Invalid matlab/querySymbols response: duplicate symbol id {sym_id!r}.")
            if not isinstance(name, str) or not name:
                raise SolidLSPException(f"Invalid matlab/querySymbols response: symbols[{idx}].name must be a non-empty string.")
            if type(raw_kind) is not int:
                raise SolidLSPException(f"Invalid matlab/querySymbols response: symbols[{idx}].kind must be an integer.")
            try:
                sym_kind = ls_types.SymbolKind(raw_kind)
            except ValueError as exc:
                raise SolidLSPException(
                    f"Invalid matlab/querySymbols response: symbols[{idx}].kind={raw_kind!r} is not a valid SymbolKind."
                ) from exc
            if not isinstance(sym_uri, str) or not sym_uri:
                raise SolidLSPException(f"Invalid matlab/querySymbols response: symbols[{idx}].uri must be a non-empty string.")
            if not isinstance(name_path, str) or not name_path:
                raise SolidLSPException(f"Invalid matlab/querySymbols response: symbols[{idx}].namePath must be a non-empty string.")
            if not isinstance(container_name, str):
                raise SolidLSPException(f"Invalid matlab/querySymbols response: symbols[{idx}].containerName must be a string.")

            raw_overload = sym_dict.get("overloadIndex")
            if raw_overload is not None and (type(raw_overload) is not int or raw_overload < 0):
                raise SolidLSPException(
                    f"Invalid matlab/querySymbols response: symbols[{idx}].overloadIndex must be a non-negative integer."
                )

            raw_qname = sym_dict.get("qualifiedName")
            if raw_qname is not None and (not isinstance(raw_qname, str) or not raw_qname):
                raise SolidLSPException(f"Invalid matlab/querySymbols response: symbols[{idx}].qualifiedName must be a non-empty string.")

            child_ids: tuple[str, ...] | None = None
            if "childIds" in sym_dict:
                parsed_child_ids = self._parse_string_list(sym_dict["childIds"], f"symbols[{idx}].childIds")
                if len(set(parsed_child_ids)) != len(parsed_child_ids):
                    raise SolidLSPException(f"Invalid matlab/querySymbols response: duplicate IDs in symbols[{idx}].childIds.")
                child_ids = tuple(parsed_child_ids)

            sym_range = self._validate_symbol_query_range(sym_dict.get("range"), f"symbols[{idx}].range")
            sel_range = self._validate_symbol_query_range(sym_dict.get("selectionRange"), f"symbols[{idx}].selectionRange")

            rec = CatalogSymbolRecord(
                id=sym_id,
                name=name,
                kind=sym_kind,
                uri=sym_uri,
                name_path=name_path,
                qualified_name=raw_qname,
                container_name=container_name,
                range=sym_range,
                selection_range=sel_range,
                overload_index=raw_overload,
                child_ids=child_ids,
            )
            parsed_symbols.append(rec)
            symbols_by_id[sym_id] = rec
            symbol_uris.add(sym_uri)

        # verify 1-to-1 source URI coverage, root references, and strict forest structure
        if set(sources_by_uri.keys()) != symbol_uris:
            raise SolidLSPException("Invalid matlab/querySymbols response: 'sources' URIs do not match emitted 'symbols' URIs 1-to-1.")
        for root_id in matched_root_ids:
            if root_id not in symbols_by_id:
                raise SolidLSPException(f"Invalid matlab/querySymbols response: matchedRootId {root_id!r} missing from 'symbols'.")

        parent_by_id: dict[str, str] = {}
        for rec in parsed_symbols:
            if rec.child_ids is None:
                continue
            for ref_id in rec.child_ids:
                if ref_id not in symbols_by_id:
                    raise SolidLSPException(
                        f"Invalid matlab/querySymbols response: dangling childIds entry {ref_id!r} on symbol {rec.id!r}."
                    )
                if ref_id == rec.id:
                    raise SolidLSPException(f"Invalid matlab/querySymbols response: self-loop in childIds on symbol {rec.id!r}.")
                if ref_id in parent_by_id:
                    raise SolidLSPException(
                        f"Invalid matlab/querySymbols response: symbol {ref_id!r} has multiple parents "
                        f"({parent_by_id[ref_id]!r} and {rec.id!r})."
                    )
                parent_by_id[ref_id] = rec.id

        verified_acyclic: set[str] = set()
        for sym_id in symbols_by_id:
            if sym_id in verified_acyclic:
                continue
            walk: set[str] = set()
            curr: str | None = sym_id
            while curr is not None and curr not in verified_acyclic:
                if curr in walk:
                    raise SolidLSPException(f"Invalid matlab/querySymbols response: cycle detected in 'childIds' involving {curr!r}.")
                walk.add(curr)
                curr = parent_by_id.get(curr)
            verified_acyclic.update(walk)

        # verify exact reachability within requested depth and bidirectional childIds presence
        raw_max_rem = self._compute_symbol_view_remaining_depths(
            matched_root_ids,
            symbols_by_id,
            max_depth=query_depth,
        )
        if set(raw_max_rem.keys()) != set(symbols_by_id.keys()):
            raise SolidLSPException(
                "Invalid matlab/querySymbols response: 'symbols' contains records unreachable from 'matchedRootIds' within requested depth."
            )
        for rec in parsed_symbols:
            rem = raw_max_rem[rec.id]
            if (rec.child_ids is None) != (rem == 0):
                if rem == 0:
                    raise SolidLSPException(
                        f"Invalid matlab/querySymbols response: unexpanded boundary symbol {rec.id!r} must omit 'childIds'."
                    )
                raise SolidLSPException(f"Invalid matlab/querySymbols response: expanded symbol {rec.id!r} is missing required 'childIds'.")

        return self._DecodedSymbolQueryPayload(
            status=status,
            reason=reason,
            matched_root_ids=matched_root_ids,
            symbols=parsed_symbols,
            symbols_by_id=symbols_by_id,
            sources=parsed_sources,
            sources_by_uri=sources_by_uri,
            failed_files=raw_failed,
            skipped_files=raw_skipped,
        )

    def _admit_symbol_query_sources(
        self,
        sources_by_uri: dict[str, SymbolSourceRevision],
        *,
        query: SymbolQuery,
        scope_abs_path: str | None,
        all_folders: list[str],
        indexed_folders: list[str],
        additional_folders: list[str],
        is_trusted: bool,
    ) -> tuple[dict[str, tuple[str, str]], list[DroppedReferenceLocation], bool]:
        """Apply Serena project scope, trust/symlink, and ignore admission checks to returned source URIs."""
        admitted_paths_by_uri: dict[str, tuple[str, str]] = {}
        dropped_locations: list[DroppedReferenceLocation] = []
        has_unexpected_drops = False

        norm_scope_abs = self._norm_platform_path(scope_abs_path) if scope_abs_path is not None else None
        norm_scope_dir = self._norm_platform_path(os.path.dirname(scope_abs_path)) if scope_abs_path is not None else None

        for src_uri in sources_by_uri:
            try:
                abs_path = PathUtils.uri_to_path(src_uri)
            except Exception:
                dropped_locations.append(DroppedReferenceLocation(uri=src_uri, reason="invalid_item"))
                has_unexpected_drops = True
                continue

            matched_folder: str | None = None
            if query.scope_kind == "workspace":
                matched_folder = next((folder for folder in indexed_folders if self._is_path_within_folder(abs_path, folder)), None)
                if matched_folder is None:
                    # exclude additional-only folders cleanly without downgrading completeness
                    if any(self._is_path_within_folder(abs_path, add_folder) for add_folder in additional_folders):
                        continue
                    dropped_locations.append(DroppedReferenceLocation(uri=src_uri, path=abs_path, reason="outside_repository"))
                    has_unexpected_drops = True
                    continue
            elif query.scope_kind == "directory":
                assert scope_abs_path is not None
                if not self._is_path_within_folder(abs_path, scope_abs_path):
                    dropped_locations.append(DroppedReferenceLocation(uri=src_uri, path=abs_path, reason="outside_repository"))
                    has_unexpected_drops = True
                    continue
                matched_folder = next((folder for folder in all_folders if self._is_path_within_folder(abs_path, folder)), None)
                if matched_folder is None:
                    dropped_locations.append(DroppedReferenceLocation(uri=src_uri, path=abs_path, reason="outside_repository"))
                    has_unexpected_drops = True
                    continue
            else:
                assert scope_abs_path is not None and norm_scope_abs is not None and norm_scope_dir is not None
                norm_abs = self._norm_platform_path(abs_path)
                is_exact_file = norm_abs == norm_scope_abs
                is_logical_sibling = query.view == "logical" and self._norm_platform_path(os.path.dirname(abs_path)) == norm_scope_dir
                if not is_exact_file and not is_logical_sibling:
                    dropped_locations.append(DroppedReferenceLocation(uri=src_uri, path=abs_path, reason="outside_repository"))
                    has_unexpected_drops = True
                    continue
                matched_folder = next((folder for folder in all_folders if self._is_path_within_folder(abs_path, folder)), None)
                if matched_folder is None:
                    dropped_locations.append(DroppedReferenceLocation(uri=src_uri, path=abs_path, reason="outside_repository"))
                    has_unexpected_drops = True
                    continue

            if not is_trusted:
                if self._has_symlink_or_junction_on_path(matched_folder, abs_path):
                    dropped_locations.append(DroppedReferenceLocation(uri=src_uri, path=abs_path, reason="outside_repository"))
                    has_unexpected_drops = True
                    continue
                try:
                    resolved_abs = str(pathlib.Path(abs_path).resolve())
                    resolved_folder = str(pathlib.Path(matched_folder).resolve())
                    if not self._is_path_within_folder(resolved_abs, resolved_folder):
                        dropped_locations.append(DroppedReferenceLocation(uri=src_uri, path=abs_path, reason="outside_repository"))
                        has_unexpected_drops = True
                        continue
                except OSError:
                    dropped_locations.append(DroppedReferenceLocation(uri=src_uri, path=abs_path, reason="nonexistent_path"))
                    has_unexpected_drops = True
                    continue

            try:
                rel_path = os.path.relpath(abs_path, self.repository_root_path)
            except ValueError:
                dropped_locations.append(DroppedReferenceLocation(uri=src_uri, path=abs_path, reason="outside_repository"))
                has_unexpected_drops = True
                continue

            if query.scope_kind == "workspace" and rel_path.startswith(".."):
                dropped_locations.append(DroppedReferenceLocation(uri=src_uri, path=abs_path, reason="outside_repository"))
                has_unexpected_drops = True
                continue

            if not rel_path.startswith(".."):
                if self.is_ignored_path(rel_path, check_path_for_ignored_dirnames=True):
                    dropped_locations.append(DroppedReferenceLocation(uri=src_uri, path=rel_path, reason="ignored_path"))
                    has_unexpected_drops = True
                    continue
            elif matched_folder is not None:
                try:
                    ws_rel_path = os.path.relpath(abs_path, matched_folder)
                except ValueError:
                    ws_rel_path = ""
                if ws_rel_path and not ws_rel_path.startswith(".."):
                    if self.is_ignored_path(ws_rel_path, check_path_for_ignored_dirnames=True, root_path=matched_folder):
                        dropped_locations.append(DroppedReferenceLocation(uri=src_uri, path=ws_rel_path, reason="ignored_path"))
                        has_unexpected_drops = True
                        continue

            admitted_paths_by_uri[src_uri] = (abs_path, rel_path)

        return admitted_paths_by_uri, dropped_locations, has_unexpected_drops

    def _prune_symbol_query_view(
        self,
        decoded: "MatlabLanguageServer._DecodedSymbolQueryPayload",
        admitted_paths_by_uri: dict[str, tuple[str, str]],
        *,
        query: SymbolQuery,
        query_depth: int,
        scope_abs_path: str | None,
        dropped_locations: list[DroppedReferenceLocation],
        has_unexpected_drops: bool,
    ) -> tuple[list[str], list[CatalogSymbolRecord], list[SymbolSourceRevision], bool]:
        """Prune rejected records, recompute admitted remaining depths, and align sources 1-to-1."""
        # filter matched roots to admitted sources and enforce exact physical root for file queries
        kept_ids = {rec.id for rec in decoded.symbols if rec.uri in admitted_paths_by_uri}
        norm_scope_abs = self._norm_platform_path(scope_abs_path) if scope_abs_path is not None else None
        pruned_matched_root_ids: list[str] = []
        for rid in decoded.matched_root_ids:
            if rid not in kept_ids:
                continue
            if query.scope_kind == "file" and norm_scope_abs is not None:
                root_rec = decoded.symbols_by_id[rid]
                root_abs, _ = admitted_paths_by_uri[root_rec.uri]
                if self._norm_platform_path(root_abs) != norm_scope_abs:
                    dropped_locations.append(DroppedReferenceLocation(uri=root_rec.uri, path=root_abs, reason="outside_repository"))
                    has_unexpected_drops = True
                    continue
            pruned_matched_root_ids.append(rid)

        # recompute remaining depths strictly over surviving roots and admitted nodes
        admitted_max_rem = self._compute_symbol_view_remaining_depths(
            pruned_matched_root_ids,
            decoded.symbols_by_id,
            max_depth=query_depth,
            allowed_ids=kept_ids,
        )

        # project surviving symbols and prune child lists while preserving None vs empty tuple
        pruned_symbols: list[CatalogSymbolRecord] = []
        used_uris: set[str] = set()
        for rec in decoded.symbols:
            rem = admitted_max_rem.get(rec.id)
            if rem is None:
                continue
            abs_path, rel_path = admitted_paths_by_uri[rec.uri]
            used_uris.add(rec.uri)
            pruned_child_ids: tuple[str, ...] | None = (
                tuple(cid for cid in (rec.child_ids or ()) if cid in admitted_max_rem) if rem > 0 else None
            )
            pruned_symbols.append(
                CatalogSymbolRecord(
                    id=rec.id,
                    name=rec.name,
                    kind=rec.kind,
                    uri=rec.uri,
                    relative_path=rel_path,
                    absolute_path=abs_path,
                    name_path=rec.name_path,
                    qualified_name=rec.qualified_name,
                    container_name=rec.container_name,
                    range=rec.range,
                    selection_range=rec.selection_range,
                    overload_index=rec.overload_index,
                    child_ids=pruned_child_ids,
                )
            )

        # restrict emitted source revisions 1-to-1 to surviving symbols
        pruned_sources: list[SymbolSourceRevision] = []
        for src_rec in decoded.sources:
            if src_rec.uri not in used_uris:
                continue
            abs_path, rel_path = admitted_paths_by_uri[src_rec.uri]
            pruned_sources.append(
                SymbolSourceRevision(
                    uri=src_rec.uri,
                    lifecycle_state=src_rec.lifecycle_state,
                    open_version=src_rec.open_version,
                    raw_byte_sha256=src_rec.raw_byte_sha256,
                    relative_path=rel_path,
                    absolute_path=abs_path,
                )
            )

        return pruned_matched_root_ids, pruned_symbols, pruned_sources, has_unexpected_drops

    def request_symbol_query(
        self,
        query: SymbolQuery,
        *,
        include_body: bool = False,
    ) -> SymbolQueryResult:
        """
        Execute an authoritative ``matlab/querySymbols`` request against the maintained server,
        enforcing strict wire validation and Serena's project admission policy.
        """
        _ = include_body
        session = self._require_protocol_session()
        all_folders = list(getattr(self, "_abs_workspace_folders_all", None) or [self.repository_root_path])
        indexed_folders = list(getattr(self, "_abs_workspace_folders_indexed", None) or [self.repository_root_path])
        additional_folders = list(getattr(self, "_abs_workspace_folders_additional", None) or [])
        is_trusted = bool(getattr(self.config, "is_project_trusted", False))
        query_depth = max(0, int(query.depth))

        # validate scope and gate workspace/directory queries when workspace indexing is disabled
        wire_scope, scope_abs_path = self._validate_and_resolve_query_scope(
            query,
            all_folders=all_folders,
            is_trusted=is_trusted,
        )
        if query.scope_kind in ("workspace", "directory") and not session.index_workspace:
            return SymbolQueryResult.unsupported(
                "MATLAB workspace indexing (index_workspace) is disabled; workspace and directory symbol queries are unavailable.",
                scope_kind=query.scope_kind,
                view=query.view,
            )

        # send request with single ContentModified retry
        wire_params: dict[str, Any] = {
            "scope": wire_scope,
            "selector": self._serialize_wire_selector(query.selector),
            "view": query.view,
            "depth": query_depth,
        }
        if query.include_kinds is not None:
            wire_params["includeKinds"] = [int(k) for k in query.include_kinds]
        if query.exclude_kinds is not None:
            wire_params["excludeKinds"] = [int(k) for k in query.exclude_kinds]

        response: object | None = None
        for attempt in range(2):
            try:
                response = self.server.send_request("matlab/querySymbols", wire_params)
                break
            except SolidLSPException as exc:
                if isinstance(exc.cause, LSPError) and exc.cause.code == LSPErrorCodes.ContentModified:
                    if attempt == 0:
                        continue
                    return SymbolQueryResult(
                        status="partial",
                        reason=f"matlab/querySymbols failed after ContentModified retry: {exc}",
                        scope_kind=query.scope_kind,
                        view=query.view,
                        depth=query_depth,
                    )
                if isinstance(exc.cause, TimeoutError):
                    return SymbolQueryResult(
                        status="partial",
                        reason=f"matlab/querySymbols timed out: {exc}",
                        scope_kind=query.scope_kind,
                        view=query.view,
                        depth=query_depth,
                    )
                raise
            except TimeoutError as exc:
                return SymbolQueryResult(
                    status="partial",
                    reason=f"matlab/querySymbols timed out: {exc}",
                    scope_kind=query.scope_kind,
                    view=query.view,
                    depth=query_depth,
                )

        # decode wire payload and normalize diagnostic file lists
        decoded = self._decode_symbol_query_response(response, query=query, query_depth=query_depth)
        norm_failed = [
            self._normalize_query_diagnostic_path(f, all_folders=all_folders, is_trusted=is_trusted) for f in decoded.failed_files
        ]
        norm_skipped = [
            self._normalize_query_diagnostic_path(f, all_folders=all_folders, is_trusted=is_trusted) for f in decoded.skipped_files
        ]

        if decoded.status == "unsupported":
            return SymbolQueryResult(
                status="unsupported",
                reason=decoded.reason,
                scope_kind=query.scope_kind,
                view=query.view,
                depth=query_depth,
                failed_files=norm_failed,
                skipped_files=norm_skipped,
            )

        # apply project admission and prune rejected records from the projected view
        admitted_paths_by_uri, dropped_locations, has_unexpected_drops = self._admit_symbol_query_sources(
            decoded.sources_by_uri,
            query=query,
            scope_abs_path=scope_abs_path,
            all_folders=all_folders,
            indexed_folders=indexed_folders,
            additional_folders=additional_folders,
            is_trusted=is_trusted,
        )
        pruned_matched_root_ids, pruned_symbols, pruned_sources, has_unexpected_drops = self._prune_symbol_query_view(
            decoded,
            admitted_paths_by_uri,
            query=query,
            query_depth=query_depth,
            scope_abs_path=scope_abs_path,
            dropped_locations=dropped_locations,
            has_unexpected_drops=has_unexpected_drops,
        )

        # combine server completeness status with any unexpected admission drops
        final_status: SymbolQueryCompletenessStatus = "partial" if has_unexpected_drops else decoded.status
        drop_notice = "One or more symbol query records were dropped during containment, symlink, or ignore checks."
        if has_unexpected_drops:
            final_reason: str | None = f"{decoded.reason}; {drop_notice}" if decoded.reason else drop_notice
        else:
            final_reason = decoded.reason

        return SymbolQueryResult(
            status=final_status,
            reason=final_reason,
            scope_kind=query.scope_kind,
            view=query.view,
            depth=query_depth,
            matched_root_ids=pruned_matched_root_ids,
            symbols=pruned_symbols,
            sources=pruned_sources,
            failed_files=norm_failed,
            skipped_files=norm_skipped,
            dropped_locations=dropped_locations,
            has_unexpected_drops=has_unexpected_drops,
        )

    def _find_open_buffer_by_path(self, abs_path: str) -> LSPFileBuffer | None:
        norm_target = self._norm_platform_path(abs_path)
        for fb in self.open_file_buffers.values():
            if self._norm_platform_path(str(fb.abs_path)) == norm_target:
                return fb
        return None

    def _load_verified_lines_for_symbol(
        self,
        rec: CatalogSymbolRecord,
        src: SymbolSourceRevision | None,
        lines_cache: dict[str, list[str]],
    ) -> list[str]:
        abs_path = rec.absolute_path
        if not abs_path:
            raise StaleSymbolSourceError(f"Missing absolute path for symbol {rec.name_path!r} ({rec.uri}).")
        norm_path = self._norm_platform_path(abs_path)
        cached = lines_cache.get(norm_path)
        if cached is not None:
            return cached

        open_buf = self._find_open_buffer_by_path(abs_path)
        encoding = getattr(self.config, "encoding", "utf-8") or "utf-8"

        if src is not None and src.lifecycle_state == "open":
            if open_buf is None:
                raise StaleSymbolSourceError(
                    f"Analyzed open buffer is no longer open for {rec.relative_path or abs_path}; re-query before reading body."
                )
            if src.open_version is not None and open_buf.version != src.open_version:
                raise StaleSymbolSourceError(
                    f"Open buffer version mismatch for {rec.relative_path or abs_path}: "
                    f"expected {src.open_version}, got {open_buf.version}."
                )
            text = open_buf.contents
            if src.raw_byte_sha256 is not None:
                actual_sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
                if actual_sha != src.raw_byte_sha256:
                    raise StaleSymbolSourceError(
                        f"Stale open buffer contents for {rec.relative_path or abs_path}: digest mismatch against analyzed revision."
                    )
        else:
            if open_buf is not None and open_buf.version != 0:
                raise StaleSymbolSourceError(
                    f"Closed symbol snapshot for {rec.relative_path or abs_path} is superseded by modified open buffer "
                    f"(version {open_buf.version})."
                )
            try:
                raw_bytes = pathlib.Path(abs_path).read_bytes()
            except OSError as exc:
                raise StaleSymbolSourceError(f"Failed to read source file {rec.relative_path or abs_path}: {exc}") from exc
            if src is not None and src.raw_byte_sha256 is not None:
                actual_sha = hashlib.sha256(raw_bytes).hexdigest()
                if actual_sha != src.raw_byte_sha256:
                    raise StaleSymbolSourceError(
                        f"Stale on-disk source for {rec.relative_path or abs_path}: digest mismatch against analyzed revision."
                    )
            if raw_bytes.startswith(b"\xef\xbb\xbf"):
                raw_bytes = raw_bytes[3:]
            text = raw_bytes.decode(encoding, errors="replace")

        if text.startswith("\ufeff"):
            text = text[1:]
        normalized_text = text.replace("\r\n", "\n").replace("\r", "\n")
        lines = normalized_text.split("\n")
        lines_cache[norm_path] = lines
        return lines

    @staticmethod
    def _create_symbol_body_from_lines(lines: list[str], sym_range: ls_types.Range) -> SymbolBody:
        start_line = sym_range["start"]["line"]
        start_utf16 = sym_range["start"]["character"]
        end_line = sym_range["end"]["line"]
        end_utf16 = sym_range["end"]["character"]

        if start_line < 0 or start_line >= len(lines):
            raise StaleSymbolSourceError(f"Symbol start line {start_line} is out of bounds for file with {len(lines)} lines.")
        start_col = TextUtils.utf16_col_to_codepoint_col(lines[start_line], start_utf16)

        if end_line == len(lines) and end_utf16 == 0:
            end_col = 0
        elif 0 <= end_line < len(lines):
            end_col = TextUtils.utf16_col_to_codepoint_col(lines[end_line], end_utf16)
        else:
            raise StaleSymbolSourceError(
                f"Symbol end position ({end_line}, {end_utf16}) is out of bounds for file with {len(lines)} lines."
            )
        return SymbolBody(lines, start_line, start_col, end_line, end_col)

    def materialize_symbol_query_result(
        self,
        result: SymbolQueryResult,
        *,
        include_body: bool = False,
    ) -> list[ls_types.UnifiedSymbolInformation]:
        """
        Convert an admitted :class:`SymbolQueryResult` into display-ready
        :class:`UnifiedSymbolInformation` trees while preserving physical locations,
        server-supplied ``name_path`` and ``qualified_name``, source revision metadata,
        requested per-root depth bounds, and non-reparented external logical children.
        """
        by_id: dict[str, CatalogSymbolRecord] = {rec.id: rec for rec in result.symbols}
        sources_by_uri: dict[str, SymbolSourceRevision] = {src.uri: src for src in result.sources}
        sources_by_norm_path: dict[str, SymbolSourceRevision] = {
            self._norm_platform_path(src.absolute_path): src for src in result.sources if src.absolute_path
        }
        lines_cache: dict[str, list[str]] = {}
        max_depth = max(0, int(result.depth))

        def _find_source(rec: CatalogSymbolRecord) -> SymbolSourceRevision | None:
            src = sources_by_uri.get(rec.uri)
            if src is not None:
                return src
            if rec.absolute_path:
                return sources_by_norm_path.get(self._norm_platform_path(rec.absolute_path))
            return None

        def _build_node(rec_id: str, visited: frozenset[str], remaining_depth: int) -> ls_types.UnifiedSymbolInformation:
            rec = by_id[rec_id]
            src = _find_source(rec)
            node = ls_types.UnifiedSymbolInformation(
                name=rec.name,
                kind=rec.kind,
                range=rec.range,
                selectionRange=rec.selection_range,
                location=ls_types.Location(
                    uri=rec.uri,
                    range=rec.range,
                    absolutePath=rec.absolute_path or "",
                    relativePath=rec.relative_path,
                ),
                containerName=rec.container_name,
                name_path=rec.name_path,
                children=[],
            )
            if rec.qualified_name is not None:
                node["qualified_name"] = rec.qualified_name
            if rec.overload_index is not None:
                node["overload_idx"] = rec.overload_index
            if src is not None:
                node["source_lifecycle_state"] = src.lifecycle_state
                if src.raw_byte_sha256 is not None:
                    node["source_raw_byte_sha256"] = src.raw_byte_sha256
                if src.open_version is not None:
                    node["source_open_version"] = src.open_version
            if include_body:
                lines = self._load_verified_lines_for_symbol(rec, src, lines_cache)
                node["body"] = self._create_symbol_body_from_lines(lines, rec.range)

            if remaining_depth <= 0 or rec.child_ids is None:
                return node

            rec_norm_path = self._norm_platform_path(rec.absolute_path) if rec.absolute_path else None
            for cid in rec.child_ids:
                if cid not in by_id or cid in visited:
                    continue
                child_rec = by_id[cid]
                child_node = _build_node(cid, visited | {cid}, remaining_depth - 1)
                child_norm_path = self._norm_platform_path(child_rec.absolute_path) if child_rec.absolute_path else None
                # attach parent links only within the same physical file so external logical members keep their physical identity
                if rec_norm_path is not None and child_norm_path == rec_norm_path:
                    child_node["parent"] = node
                node["children"].append(child_node)

            return node

        return [_build_node(rid, frozenset({rid}), max_depth) for rid in result.matched_root_ids if rid in by_id]

    @staticmethod
    def _validate_sha256_hex(value: object, field_name: str) -> str:
        if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
            raise SolidLSPException(f"Invalid MATLAB mutation response: '{field_name}' must be a 64-character lowercase SHA-256 hex digest")
        return value

    def _normalize_safe_delete_blocking_locations(self, raw_locations: object) -> list[ls_types.Location]:
        if not isinstance(raw_locations, list):
            raise SolidLSPException("Invalid matlab/safeDelete response: 'blockingReferences' must be a list")
        parsed: list[ls_types.Location] = []
        for raw_item in raw_locations:
            if not isinstance(raw_item, dict):
                raise SolidLSPException(f"Invalid matlab/safeDelete response: malformed blocking reference {raw_item!r}")
            item = cast(dict[str, Any], raw_item)
            uri = item.get(LSPConstants.URI)
            if not isinstance(uri, str) or not uri:
                raise SolidLSPException(
                    f"Invalid matlab/safeDelete response: blocking reference uri must be a non-empty string in {item!r}"
                )
            range_val = self._MatlabReferencesWithStatusRequest._validate_lsp_range(item.get(LSPConstants.RANGE), "blockingReferences")
            abs_path: str | None = None
            rel_path: str | None = None
            try:
                abs_path = PathUtils.uri_to_path(uri)
                rel_path = PathUtils.get_relative_path(abs_path, self.repository_root_path)
            except Exception:
                abs_path = None
                rel_path = None
            loc: dict[str, Any] = {
                "uri": uri,
                "range": range_val,
                "absolutePath": abs_path or uri,
                "relativePath": rel_path,
            }
            parsed.append(cast(ls_types.Location, loc))
        return parsed

    def _parse_safe_delete_response(
        self,
        response: object | None,
        opened_for_planning_uris: tuple[str, ...],
    ) -> SafeDeletePlanResult:
        if not isinstance(response, dict):
            raise SolidLSPException(f"Invalid matlab/safeDelete response (expected object, got {type(response).__name__})")
        payload = cast(dict[str, Any], response)

        can_delete = payload.get("canDelete")
        if type(can_delete) is not bool:
            raise SolidLSPException("Invalid matlab/safeDelete response: 'canDelete' must be a boolean")

        raw_status = payload.get("status")
        if raw_status not in ("complete", "partial", "unsupported"):
            raise SolidLSPException(f"Invalid matlab/safeDelete response: unsupported status {raw_status!r}")
        status = cast(ReferenceCompletenessStatus, raw_status)

        reason: str | None = None
        if "reason" in payload:
            raw_reason = payload.get("reason")
            if not isinstance(raw_reason, str) or not raw_reason:
                raise SolidLSPException("Invalid matlab/safeDelete response: 'reason' must be a non-empty string")
            reason = raw_reason

        failed_files = (
            self._MatlabReferencesWithStatusRequest._parse_string_list(payload["failedFiles"], "failedFiles")
            if "failedFiles" in payload
            else []
        )
        skipped_files = (
            self._MatlabReferencesWithStatusRequest._parse_string_list(payload["skippedFiles"], "skippedFiles")
            if "skippedFiles" in payload
            else []
        )
        unresolved_candidates = (
            self._MatlabReferencesWithStatusRequest._parse_unresolved_candidates(payload["unresolvedCandidates"])
            if "unresolvedCandidates" in payload
            else []
        )
        blocking_references = (
            self._normalize_safe_delete_blocking_locations(payload["blockingReferences"]) if "blockingReferences" in payload else []
        )

        if can_delete:
            if status != "complete":
                raise SolidLSPException(f"Invalid matlab/safeDelete response: canDelete=True requires status='complete', got {status!r}")
            if blocking_references or failed_files or skipped_files or unresolved_candidates:
                raise SolidLSPException(
                    "Invalid matlab/safeDelete response: canDelete=True cannot carry blockingReferences, "
                    "failedFiles, skippedFiles, or unresolvedCandidates"
                )
            raw_edit = payload.get("workspaceEdit")
            if not isinstance(raw_edit, dict) or not isinstance(raw_edit.get("documentChanges"), list) or not raw_edit["documentChanges"]:
                raise SolidLSPException(
                    "Invalid matlab/safeDelete response: canDelete=True requires workspaceEdit with non-empty documentChanges"
                )
            if "changes" in raw_edit and raw_edit["changes"] is not None:
                raise SolidLSPException(
                    "Invalid matlab/safeDelete response: workspaceEdit must use documentChanges rather than legacy changes map"
                )
            for raw_change in raw_edit["documentChanges"]:
                if not isinstance(raw_change, dict):
                    raise SolidLSPException("Invalid matlab/safeDelete response: documentChanges entries must be objects")
                kind = raw_change.get("kind")
                if kind == "delete":
                    uri_val = raw_change.get("uri")
                    if not isinstance(uri_val, str) or not uri_val:
                        raise SolidLSPException("Invalid matlab/safeDelete response: DeleteFile entry must carry non-empty uri")
                elif kind is None and "textDocument" in raw_change and "edits" in raw_change:
                    text_doc = raw_change.get("textDocument")
                    if not isinstance(text_doc, dict) or not isinstance(text_doc.get("uri"), str) or not text_doc.get("uri"):
                        raise SolidLSPException("Invalid matlab/safeDelete response: TextDocumentEdit must carry textDocument.uri")
                    if not isinstance(raw_change["edits"], list) or len(raw_change["edits"]) == 0:
                        raise SolidLSPException(
                            "Invalid matlab/safeDelete response: TextDocumentEdit inside canDelete=True must carry non-empty edits"
                        )
                else:
                    raise SolidLSPException(
                        f"Invalid matlab/safeDelete response: unsupported workspaceEdit operation kind={kind!r}; "
                        "only TextDocumentEdit and DeleteFile operations are permitted."
                    )
            raw_token = payload.get("planToken")
            if not isinstance(raw_token, dict):
                raise SolidLSPException("Invalid matlab/safeDelete response: canDelete=True requires planToken object")
            plan_id = raw_token.get("planId")
            if not isinstance(plan_id, str) or not plan_id:
                raise SolidLSPException("Invalid matlab/safeDelete response: planToken.planId must be a non-empty string")
            edit_digest = self._validate_sha256_hex(raw_token.get("editDigest"), "planToken.editDigest")
            raw_hashes = raw_token.get("touchedFileHashes")
            if not isinstance(raw_hashes, dict):
                raise SolidLSPException("Invalid matlab/safeDelete response: planToken.touchedFileHashes must be an object")
            touched_file_hashes: dict[str, str] = {}
            for uri_key, sha_val in raw_hashes.items():
                if not isinstance(uri_key, str) or not uri_key:
                    raise SolidLSPException("Invalid matlab/safeDelete response: touchedFileHashes keys must be non-empty URIs")
                touched_file_hashes[uri_key] = self._validate_sha256_hex(sha_val, f"touchedFileHashes[{uri_key}]")
            token_opened_uris = (
                tuple(
                    self._MatlabReferencesWithStatusRequest._parse_string_list(
                        raw_token["openedForPlanningUris"], "planToken.openedForPlanningUris"
                    )
                )
                if "openedForPlanningUris" in raw_token
                else ()
            )
            summary: str | None = None
            if "summary" in payload:
                if not isinstance(payload["summary"], str):
                    raise SolidLSPException("Invalid matlab/safeDelete response: 'summary' must be a string")
                summary = payload["summary"]

            plan_token = MutationPlanToken(
                plan_id=plan_id,
                edit_digest=edit_digest,
                touched_file_hashes=touched_file_hashes,
                opened_for_planning_uris=token_opened_uris,
            )
            plan = WorkspaceEditPlan(
                workspace_edit=cast(ls_types.WorkspaceEdit, raw_edit),
                plan_token=plan_token,
                opened_for_planning_uris=opened_for_planning_uris,
                summary=summary,
            )
            return SafeDeletePlanResult(can_delete=True, status="complete", plan=plan)

        # canDelete is False: enforce refusal invariants (omit workspaceEdit/planToken; reason is optional per contract)
        if "workspaceEdit" in payload or "planToken" in payload:
            raise SolidLSPException("Invalid matlab/safeDelete response: canDelete=False cannot include workspaceEdit or planToken")

        return SafeDeletePlanResult(
            can_delete=False,
            status=status,
            reason=reason,
            blocking_references=blocking_references,
            failed_files=failed_files,
            skipped_files=skipped_files,
            unresolved_candidates=unresolved_candidates,
            plan=None,
        )

    def request_safe_delete_plan(
        self,
        relative_file_path: str,
        line: int,
        column: int,
    ) -> SafeDeletePlanResult:
        """
        Requests a provably sound safe-delete plan from MATLAB Language Server (``matlab/safeDelete``).

        Never returns ``None`` so MATLAB never falls back to Serena's generic text-only ``delete_symbol()``.
        Fails closed when ``index_workspace`` is disabled.
        """
        session = self._require_protocol_session()
        if not session.index_workspace:
            return SafeDeletePlanResult(
                can_delete=False,
                status="unsupported",
                reason="MATLAB workspace indexing (index_workspace) is disabled; safe_delete_symbol is unavailable.",
            )

        target_uri = self._resolve_file_uri(relative_file_path)
        was_already_open = target_uri in self.open_file_buffers
        opened_uris: tuple[str, ...] = ()

        with self.open_file(relative_file_path) as fb:
            if not was_already_open:
                opened_uris = (fb.uri,)
            response = self.server.send_request(
                "matlab/safeDelete",
                {
                    "textDocument": {"uri": fb.uri},
                    "position": {"line": line, "character": column},
                },
            )

        return self._parse_safe_delete_response(response, opened_uris)

    def _parse_plan_token(self, raw_token: object, rpc_name: str) -> MutationPlanToken:
        if not isinstance(raw_token, dict):
            raise SolidLSPException(f"Invalid {rpc_name} response: planToken must be an object")
        token_dict = cast(dict[str, Any], raw_token)
        plan_id = token_dict.get("planId")
        if not isinstance(plan_id, str) or not plan_id:
            raise SolidLSPException(f"Invalid {rpc_name} response: planToken.planId must be a non-empty string")
        edit_digest = self._validate_sha256_hex(token_dict.get("editDigest"), "planToken.editDigest")
        raw_hashes = token_dict.get("touchedFileHashes")
        if not isinstance(raw_hashes, dict):
            raise SolidLSPException(f"Invalid {rpc_name} response: planToken.touchedFileHashes must be an object")
        touched_file_hashes: dict[str, str] = {}
        for uri_key, sha_val in raw_hashes.items():
            if not isinstance(uri_key, str) or not uri_key:
                raise SolidLSPException(f"Invalid {rpc_name} response: touchedFileHashes keys must be non-empty URIs")
            touched_file_hashes[uri_key] = self._validate_sha256_hex(sha_val, f"touchedFileHashes[{uri_key}]")
        token_opened_uris = (
            tuple(
                self._MatlabReferencesWithStatusRequest._parse_string_list(
                    token_dict["openedForPlanningUris"],
                    "planToken.openedForPlanningUris",
                    allow_none=False,
                    rpc_name=rpc_name,
                )
            )
            if "openedForPlanningUris" in token_dict
            else ()
        )
        return MutationPlanToken(
            plan_id=plan_id,
            edit_digest=edit_digest,
            touched_file_hashes=touched_file_hashes,
            opened_for_planning_uris=token_opened_uris,
        )

    def _parse_rename_collisions(self, value: object) -> list[dict[str, Any]]:
        if not isinstance(value, list):
            raise SolidLSPException("Invalid matlab/renameWithStatus response: 'collisions' must be a list")
        parsed: list[dict[str, Any]] = []
        for raw_item in value:
            if not isinstance(raw_item, dict):
                raise SolidLSPException(f"Invalid matlab/renameWithStatus response: collision entry must be an object, got {raw_item!r}")
            item = cast(dict[str, Any], raw_item)
            uri = item.get("uri")
            kind = item.get("kind")
            message = item.get("message")
            if not isinstance(uri, str) or not uri or not isinstance(kind, str) or not kind or not isinstance(message, str) or not message:
                raise SolidLSPException(f"Invalid matlab/renameWithStatus response: malformed collision entry {item!r}")
            valid_range: ls_types.Range | None = None
            if "range" in item:
                valid_range = self._MatlabReferencesWithStatusRequest._validate_lsp_range(
                    item.get("range"), "collisions", rpc_name="matlab/renameWithStatus"
                )
            parsed.append({"uri": uri, "kind": kind, "message": message, "range": valid_range})
        return parsed

    def _parse_rename_with_status_response(
        self,
        response: object | None,
        opened_for_planning_uris: tuple[str, ...],
    ) -> WorkspaceEditPlan:
        rpc_name = "matlab/renameWithStatus"
        if not isinstance(response, dict):
            raise SolidLSPException(f"Invalid {rpc_name} response (expected object, got {type(response).__name__})")
        payload = cast(dict[str, Any], response)

        raw_status = payload.get("status")
        if raw_status not in ("complete", "partial", "unsupported", "rejected"):
            raise SolidLSPException(f"Invalid {rpc_name} response: unsupported status {raw_status!r}")
        status = str(raw_status)

        reason: str | None = None
        if "reason" in payload:
            raw_reason = payload.get("reason")
            if not isinstance(raw_reason, str) or not raw_reason:
                raise SolidLSPException(f"Invalid {rpc_name} response: 'reason' must be a non-empty string")
            reason = raw_reason

        summary: str | None = None
        if "summary" in payload:
            if not isinstance(payload["summary"], str):
                raise SolidLSPException(f"Invalid {rpc_name} response: 'summary' must be a string")
            summary = payload["summary"]

        failed_files = (
            self._MatlabReferencesWithStatusRequest._parse_string_list(
                payload["failedFiles"], "failedFiles", allow_none=False, rpc_name=rpc_name
            )
            if "failedFiles" in payload
            else []
        )
        skipped_files = (
            self._MatlabReferencesWithStatusRequest._parse_string_list(
                payload["skippedFiles"], "skippedFiles", allow_none=False, rpc_name=rpc_name
            )
            if "skippedFiles" in payload
            else []
        )
        unresolved_candidates = (
            self._MatlabReferencesWithStatusRequest._parse_unresolved_candidates(
                payload["unresolvedCandidates"], allow_none=False, rpc_name=rpc_name
            )
            if "unresolvedCandidates" in payload
            else []
        )
        collisions = self._parse_rename_collisions(payload["collisions"]) if "collisions" in payload else []

        if status == "complete":
            if reason is not None or collisions or failed_files or skipped_files or unresolved_candidates:
                raise SolidLSPException(
                    f"Invalid {rpc_name} response: status='complete' cannot carry "
                    "reason, collisions, failedFiles, skippedFiles, or unresolvedCandidates"
                )
            raw_edit = payload.get("workspaceEdit")
            if not isinstance(raw_edit, dict) or not isinstance(raw_edit.get("documentChanges"), list) or not raw_edit["documentChanges"]:
                raise SolidLSPException(
                    f"Invalid {rpc_name} response: status='complete' requires workspaceEdit with non-empty documentChanges"
                )
            if "changes" in raw_edit:
                raise SolidLSPException(
                    f"Invalid {rpc_name} response: workspaceEdit must use documentChanges rather than legacy changes map"
                )
            for raw_change in raw_edit["documentChanges"]:
                if not isinstance(raw_change, dict):
                    raise SolidLSPException(f"Invalid {rpc_name} response: documentChanges entries must be objects")
                has_kind = "kind" in raw_change
                has_text_doc_fields = "textDocument" in raw_change or "edits" in raw_change
                has_resource_fields = (
                    has_kind or "oldUri" in raw_change or "newUri" in raw_change or "uri" in raw_change or "options" in raw_change
                )
                if has_text_doc_fields and has_resource_fields:
                    raise SolidLSPException(
                        f"Invalid {rpc_name} response: documentChanges entry cannot mix TextDocumentEdit and resource-operation fields"
                    )
                if has_kind:
                    kind = raw_change.get("kind")
                    if kind != "rename":
                        raise SolidLSPException(
                            f"Invalid {rpc_name} response: unsupported workspaceEdit operation kind={kind!r}; "
                            "only TextDocumentEdit and RenameFile operations are permitted."
                        )
                    if "uri" in raw_change:
                        raise SolidLSPException(f"Invalid {rpc_name} response: RenameFile entry cannot include 'uri'")
                    old_uri = raw_change.get("oldUri")
                    new_uri = raw_change.get("newUri")
                    if not isinstance(old_uri, str) or not old_uri or not isinstance(new_uri, str) or not new_uri:
                        raise SolidLSPException(f"Invalid {rpc_name} response: RenameFile entry must carry non-empty oldUri and newUri")
                    if "options" in raw_change:
                        opts = raw_change["options"]
                        if not isinstance(opts, dict):
                            raise SolidLSPException(f"Invalid {rpc_name} response: RenameFile.options must be an object")
                        for opt_key in ("overwrite", "ignoreIfExists"):
                            if opt_key in opts and type(opts[opt_key]) is not bool:
                                raise SolidLSPException(f"Invalid {rpc_name} response: RenameFile.options.{opt_key} must be a boolean")
                elif "textDocument" in raw_change and "edits" in raw_change and not has_resource_fields:
                    text_doc = raw_change.get("textDocument")
                    if not isinstance(text_doc, dict) or not isinstance(text_doc.get("uri"), str) or not text_doc.get("uri"):
                        raise SolidLSPException(f"Invalid {rpc_name} response: TextDocumentEdit must carry textDocument.uri")
                    if "version" not in text_doc:
                        raise SolidLSPException(f"Invalid {rpc_name} response: TextDocumentEdit.textDocument must include 'version'")
                    doc_version = text_doc["version"]
                    if doc_version is not None and type(doc_version) is not int:
                        raise SolidLSPException(
                            f"Invalid {rpc_name} response: TextDocumentEdit.textDocument.version must be an int or null"
                        )
                    edits_list = raw_change.get("edits")
                    if not isinstance(edits_list, list) or len(edits_list) == 0:
                        raise SolidLSPException(f"Invalid {rpc_name} response: TextDocumentEdit must carry non-empty edits")
                    for raw_text_edit in edits_list:
                        if not isinstance(raw_text_edit, dict) or not isinstance(raw_text_edit.get("newText"), str):
                            raise SolidLSPException(f"Invalid {rpc_name} response: TextEdit must be an object with string newText")
                        self._MatlabReferencesWithStatusRequest._validate_lsp_range(
                            raw_text_edit.get("range"), "documentChanges.edits", rpc_name=rpc_name
                        )
                else:
                    raise SolidLSPException(
                        f"Invalid {rpc_name} response: unsupported workspaceEdit entry; "
                        "only TextDocumentEdit and RenameFile operations are permitted."
                    )

            plan_token = self._parse_plan_token(payload.get("planToken"), rpc_name)

            return WorkspaceEditPlan(
                workspace_edit=cast(ls_types.WorkspaceEdit, raw_edit),
                plan_token=plan_token,
                opened_for_planning_uris=opened_for_planning_uris,
                summary=summary,
            )

        # Non-complete statuses ('rejected', 'partial', 'unsupported'): enforce strict refusal invariants
        if "workspaceEdit" in payload or "planToken" in payload or "summary" in payload:
            raise SolidLSPException(f"Invalid {rpc_name} response: status={status!r} cannot include workspaceEdit, planToken, or summary")
        if reason is None:
            raise SolidLSPException(f"Invalid {rpc_name} response: status={status!r} requires a non-empty 'reason'")

        detail_parts: list[str] = [reason]
        if collisions:
            formatted_collisions: list[str] = []
            for col in collisions[:5]:
                col_uri = col["uri"]
                col_label = col_uri
                try:
                    abs_p = PathUtils.uri_to_path(col_uri)
                    rel_p = PathUtils.get_relative_path(abs_p, self.repository_root_path)
                    col_label = rel_p or abs_p
                except Exception:
                    col_label = col_uri
                col_range = col.get("range")
                loc_str = f"{col_label}:{col_range['start']['line'] + 1}" if col_range is not None else col_label
                formatted_collisions.append(f"[{col['kind']}] {loc_str}: {col['message']}")
            detail_parts.append("collisions: " + "; ".join(formatted_collisions))
        if failed_files:
            detail_parts.append(f"failed files: {', '.join(failed_files[:5])}")
        if skipped_files:
            detail_parts.append(f"skipped files: {', '.join(skipped_files[:5])}")
        if unresolved_candidates:
            first_cand = unresolved_candidates[0]
            detail_parts.append(f"unresolved candidate ({first_cand.expression}): {first_cand.reason}")

        raise SolidLSPException(f"Cannot safely rename MATLAB symbol ({status}): {'; '.join(detail_parts)}")

    def request_rename_symbol_plan(
        self,
        relative_file_path: str,
        line: int,
        column: int,
        new_name: str,
    ) -> WorkspaceEditPlan:
        """
        Requests a validated, cross-file MATLAB rename plan via ``matlab/renameWithStatus``.

        Fails closed when ``index_workspace`` is disabled, never falling back to file-local
        ``textDocument/rename``.
        """
        session = self._require_protocol_session()
        if not session.index_workspace:
            raise SolidLSPException("MATLAB workspace indexing (index_workspace) is disabled; rename_symbol is unavailable.")

        target_uri = self._resolve_file_uri(relative_file_path)
        was_already_open = target_uri in self.open_file_buffers
        opened_uris: tuple[str, ...] = ()

        with self.open_file(relative_file_path) as fb:
            if not was_already_open:
                opened_uris = (fb.uri,)
            response = self.server.send_request(
                "matlab/renameWithStatus",
                {
                    "textDocument": {"uri": fb.uri},
                    "position": {"line": line, "character": column},
                    "newName": new_name,
                },
            )

        return self._parse_rename_with_status_response(response, opened_uris)

    def request_rename_symbol_edit(
        self,
        relative_file_path: str,
        line: int,
        column: int,
        new_name: str,
    ) -> ls_types.WorkspaceEdit:
        """
        Refuses tokenless raw-edit MATLAB rename requests so callers can never bypass
        server-side freshness validation (`matlab/validatePlanFreshness`) or touched-file
        SHA-256 verification. Call :meth:`request_rename_symbol_plan` instead.
        """
        raise SolidLSPException(
            "MATLAB rename requires a freshness-sealed WorkspaceEditPlan; "
            "call request_rename_symbol_plan() instead of request_rename_symbol_edit()."
        )

    def validate_plan_freshness(
        self,
        plan: WorkspaceEditPlan,
        closed_planning_uris: list[str],
    ) -> FreshnessResult:
        """Seals a MATLAB mutation plan via ``matlab/validatePlanFreshness`` after planning buffers close."""
        if plan.plan_token is None:
            return FreshnessResult(fresh=True)
        self._require_protocol_session()

        response = self.server.send_request(
            "matlab/validatePlanFreshness",
            {
                "planId": plan.plan_token.plan_id,
                "editDigest": plan.plan_token.edit_digest,
                "closedPlanningUris": list(closed_planning_uris),
            },
        )
        if not isinstance(response, dict):
            raise SolidLSPException(f"Invalid matlab/validatePlanFreshness response (expected object, got {type(response).__name__})")
        payload = cast(dict[str, Any], response)
        fresh = payload.get("fresh")
        if type(fresh) is not bool:
            raise SolidLSPException("Invalid matlab/validatePlanFreshness response: 'fresh' must be a boolean")

        # Parse ALL fields before branching so contradictory combinations never authorize mutation
        reason: str | None = None
        if "reason" in payload:
            raw_reason = payload.get("reason")
            if not isinstance(raw_reason, str) or not raw_reason:
                raise SolidLSPException("Invalid matlab/validatePlanFreshness response: 'reason' must be a non-empty string")
            reason = raw_reason
        stale_uris = (
            self._MatlabReferencesWithStatusRequest._parse_string_list(payload["staleUris"], "staleUris") if "staleUris" in payload else []
        )
        has_sealed_id = "sealedPlanId" in payload
        sealed_id = payload.get("sealedPlanId")

        if fresh:
            if not isinstance(sealed_id, str) or sealed_id != plan.plan_token.plan_id:
                raise SolidLSPException(
                    f"Invalid matlab/validatePlanFreshness response: expected sealedPlanId={plan.plan_token.plan_id!r}, got {sealed_id!r}"
                )
            if stale_uris or reason is not None:
                raise SolidLSPException("Invalid matlab/validatePlanFreshness response: fresh=True cannot carry staleUris or reason")
            return FreshnessResult(fresh=True, sealed_plan_id=sealed_id)

        if has_sealed_id:
            raise SolidLSPException("Invalid matlab/validatePlanFreshness response: fresh=False cannot carry sealedPlanId")
        if reason is None:
            raise SolidLSPException("Invalid matlab/validatePlanFreshness response: fresh=False requires a non-empty 'reason'")
        return FreshnessResult(fresh=False, reason=reason, stale_uris=stale_uris)

    def sync_after_workspace_mutation(self, changed_uris: list[str]) -> MutationSyncResult:
        """Awaits MATLAB LS post-mutation `rehash` and indexing convergence via ``matlab/syncAfterWorkspaceMutation``."""
        self._require_protocol_session()

        response = self.server.send_request(
            "matlab/syncAfterWorkspaceMutation",
            {"changedUris": list(changed_uris)},
        )
        if not isinstance(response, dict):
            raise SolidLSPException(f"Invalid matlab/syncAfterWorkspaceMutation response (expected object, got {type(response).__name__})")
        payload = cast(dict[str, Any], response)
        synced = payload.get("synced")
        if type(synced) is not bool:
            raise SolidLSPException("Invalid matlab/syncAfterWorkspaceMutation response: 'synced' must be a boolean")

        workspace_epoch = payload.get("workspaceEpoch")
        if workspace_epoch is not None and type(workspace_epoch) is not int:
            raise SolidLSPException("Invalid matlab/syncAfterWorkspaceMutation response: 'workspaceEpoch' must be an int")
        path_epoch = payload.get("pathEpoch")
        if path_epoch is not None and type(path_epoch) is not int:
            raise SolidLSPException("Invalid matlab/syncAfterWorkspaceMutation response: 'pathEpoch' must be an int")
        failed_uris = (
            self._MatlabReferencesWithStatusRequest._parse_string_list(payload["failedUris"], "failedUris")
            if "failedUris" in payload
            else []
        )
        reason: str | None = None
        if "reason" in payload:
            raw_reason = payload.get("reason")
            if not isinstance(raw_reason, str) or not raw_reason:
                raise SolidLSPException("Invalid matlab/syncAfterWorkspaceMutation response: 'reason' must be a non-empty string")
            reason = raw_reason

        if synced:
            if failed_uris or reason is not None:
                raise SolidLSPException("Invalid matlab/syncAfterWorkspaceMutation response: synced=True cannot carry failedUris or reason")
        else:
            if reason is None:
                raise SolidLSPException("Invalid matlab/syncAfterWorkspaceMutation response: synced=False requires a non-empty 'reason'")

        return MutationSyncResult(
            synced=synced,
            workspace_epoch=workspace_epoch,
            path_epoch=path_epoch,
            failed_uris=failed_uris,
            reason=reason,
        )

    def stop(self, shutdown_timeout: float = 2.0) -> None:
        """Stop the MATLAB language server process and clear protocol readiness."""
        try:
            super().stop(shutdown_timeout=shutdown_timeout)
        finally:
            self._protocol_session = None
            self.server_ready.clear()

    def _start_server(self) -> None:
        """Start the MATLAB Language Server, validate protocol v3, and wait for readiness."""
        self._protocol_session = None
        index_workspace = self._parse_index_workspace_setting(getattr(self, "_custom_settings", None))

        def execute_client_command_handler(params: dict) -> list:
            return []

        def workspace_folders_handler(params: dict) -> list:
            """Handle workspace/workspaceFolders request from the server."""
            return [
                {"uri": pathlib.Path(path).as_uri(), "name": os.path.basename(os.path.normpath(path))}
                for path in self._abs_workspace_folders_all
            ]

        def workspace_configuration_handler(params: dict) -> list:
            """Handle workspace/configuration request from the server."""
            items = params.get("items", [])
            result = []
            for item in items:
                section = item.get("section", "")
                if section == "MATLAB":
                    result.append(
                        {
                            "installPath": self._matlab_path,
                            "matlabConnectionTiming": "onStart",
                            "indexWorkspace": self._is_index_workspace_enabled(),
                            "ignoredPaths": self._get_ordered_ignored_paths(),
                            "ignoredPathsBaseUri": pathlib.Path(self.repository_root_path).resolve().as_uri(),
                        }
                    )
                else:
                    result.append({})
            return result

        def do_nothing(params: dict) -> None:
            return

        def window_log_message(msg: dict) -> None:
            log.info(f"LSP: window/logMessage: {msg}")
            if self._protocol_session is None:
                return
            message_text = msg.get("message", "")
            # wait for MVM attachment before marking the MATLAB session ready
            if "mvm attach success" in message_text.lower() or "adding workspace folder" in message_text.lower():
                log.info("MATLAB language server ready signal detected (MVM attached)")
                self.server_ready.set()

        self.server.on_request("client/registerCapability", do_nothing)
        self.server.on_notification("window/logMessage", window_log_message)
        self.server.on_request("workspace/executeClientCommand", execute_client_command_handler)
        self.server.on_request("workspace/workspaceFolders", workspace_folders_handler)
        self.server.on_request("workspace/configuration", workspace_configuration_handler)
        self.server.on_notification("$/progress", do_nothing)
        self.server.on_notification("textDocument/publishDiagnostics", do_nothing)

        try:
            log.info("Starting MATLAB server process")
            self.server.start()
            initialize_params = self._create_initialize_params()

            log.info("Sending initialize request from LSP client to LSP server and awaiting response")
            init_response = self.server.send.initialize(initialize_params)
            log.debug(f"Received initialize response from MATLAB server: {init_response}")

            # validate single maintained analysis protocol before marking session ready
            session = self._MatlabAnalysisProtocolSession.from_initialize_response(
                init_response,
                index_workspace=index_workspace,
            )
            self._protocol_session = session
            log.info(
                "MATLAB server accepted %s v%s (indexWorkspace=%s)",
                session.PROTOCOL_KEY,
                session.version,
                session.index_workspace,
            )

            self.server.notify.initialized({})

            # wait for MATLAB MVM readiness with bounded timeout
            log.info("Waiting for MATLAB language server to be ready (this may take up to 60 seconds)...")
            if not self.server_ready.wait(timeout=60.0):
                log.info("Timeout waiting for MATLAB server ready signal, proceeding anyway")
                self.server_ready.set()
            else:
                log.info("MATLAB server initialization complete")
        except Exception:
            self._protocol_session = None
            self.server_ready.clear()
            raise

    def is_ignored_dirname(self, dirname: str) -> bool:
        """Define MATLAB-specific directories to ignore."""
        return super().is_ignored_dirname(dirname) or dirname in [
            "slprj",  # Simulink project files
            "codegen",  # Code generation output
            "sldemo_cache",  # Simulink demo cache
            "helperFiles",  # Common helper file directories
        ]

    def _request_raw_document_symbols(
        self, relative_file_path: str, file_data: LSPFileBuffer | None
    ) -> list[SymbolInformation] | list[DocumentSymbol] | None:
        """
        Override to normalize MATLAB symbol names.

        The MATLAB LSP sometimes returns symbol names as lists instead of strings,
        particularly for script sections (cell mode markers like %%). This method
        normalizes the names to strings for compatibility with the unified symbol format.
        """
        symbols = super()._request_raw_document_symbols(relative_file_path, file_data)

        if symbols is None or len(symbols) == 0:
            return symbols

        self._normalize_matlab_symbols(symbols)
        return symbols

    def _normalize_matlab_symbols(self, symbols: list[SymbolInformation] | list[DocumentSymbol]) -> None:
        """
        Normalize MATLAB symbol names in-place.

        MATLAB LSP returns section names as lists like ["Section Name"] instead of
        strings. This converts them to plain strings.
        """
        for symbol in symbols:
            # MATLAB LSP returns names as lists for script sections, violating LSP spec
            # Cast to Any to handle runtime type that differs from spec
            name: Any = symbol.get("name")
            if isinstance(name, list):
                symbol["name"] = name[0] if name else ""
                log.debug("Normalized MATLAB symbol name from list to string")

            # Recursively normalize children if present
            children: Any = symbol.get("children")
            if children and isinstance(children, list):
                self._normalize_matlab_symbols(children)
