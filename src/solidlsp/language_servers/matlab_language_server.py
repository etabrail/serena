"""
MATLAB language server integration using the official MathWorks MATLAB Language Server.

Architecture:
    This module uses the MathWorks MATLAB VS Code extension (mathworks.language-matlab)
    which contains a Node.js-based language server. The extension is downloaded from the
    VS Code Marketplace and extracted locally. The language server spawns a real MATLAB
    process to provide code intelligence - it is NOT a standalone static analyzer.

    Flow: Serena -> Node.js LSP Server -> MATLAB Process -> Code Analysis

Why MATLAB installation is required:
    The language server launches an actual MATLAB session (via MatlabSession.js) to perform
    code analysis, diagnostics, and other features. Without MATLAB, the LSP cannot function.
    This is different from purely static analyzers that parse code without execution.

Requirements:
    - MATLAB R2021b or later must be installed and licensed
    - Node.js must be installed (for running the language server)
    - MATLAB path can be specified via MATLAB_PATH environment variable or auto-detected

The MATLAB language server provides:
    - Code diagnostics (publishDiagnostics)
    - Code completions (completionProvider)
    - Go to definition (definitionProvider)
    - Find references (referencesProvider)
    - Document symbols (documentSymbol)
    - Document formatting (documentFormattingProvider)
    - Function signature help (signatureHelpProvider)
    - Symbol rename (renameProvider)
"""
# SPDX-License-Identifier: MIT

import glob
import logging
import os
import pathlib
import platform
import re
import shutil
import threading
from typing import Any, cast

from serena.util.file_system import is_symlink_or_junction
from solidlsp import ls_types
from solidlsp.ls import (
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
    UnresolvedReferenceCandidate,
    UnresolvedSuperclassInfo,
    WorkspaceEditPlan,
    WorkspaceSymbolCompletenessStatus,
    WorkspaceSymbolEntry,
    WorkspaceSymbolsResult,
)
from solidlsp.ls_config import LanguageServerConfig
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.ls_utils import FileUtils, PathUtils, TextUtils
from solidlsp.lsp_protocol_handler.lsp_constants import LSPConstants
from solidlsp.lsp_protocol_handler.lsp_types import DocumentSymbol, LSPErrorCodes, SymbolInformation
from solidlsp.lsp_protocol_handler.server import LSPError
from solidlsp.settings import SolidLSPSettings

log = logging.getLogger(__name__)

# Environment variable for MATLAB installation path
MATLAB_PATH_ENV_VAR = "MATLAB_PATH"

MATLAB_EXTENSION_ALLOWED_HOSTS = ("marketplace.visualstudio.com",)

# Version pinning convention (see eclipse_jdtls.py for the full spec):
#   INITIAL_* — frozen forever; legacy unversioned install dir is reserved for it.
#   DEFAULT_* — bumped on upgrades; goes into a versioned subdir.
INITIAL_MATLAB_EXTENSION_VERSION = "1.3.9"
INITIAL_MATLAB_EXTENSION_SHA256 = "1da3add2c3a593fa0ebcdf1d15231faee8014de10f549c36915ab9d4f18390f2"
DEFAULT_MATLAB_EXTENSION_VERSION = "1.3.9"
DEFAULT_MATLAB_EXTENSION_SHA256 = "1da3add2c3a593fa0ebcdf1d15231faee8014de10f549c36915ab9d4f18390f2"


def _matlab_extension_sha(version: str) -> str | None:
    if version == INITIAL_MATLAB_EXTENSION_VERSION:
        return INITIAL_MATLAB_EXTENSION_SHA256
    if version == DEFAULT_MATLAB_EXTENSION_VERSION:
        return DEFAULT_MATLAB_EXTENSION_SHA256
    return None


def _matlab_extension_dirname(version: str) -> str:
    # legacy unversioned dir reserved for INITIAL; every other version goes into a versioned subdir
    return "matlab-extension" if version == INITIAL_MATLAB_EXTENSION_VERSION else f"matlab-extension-{version}"


class MatlabLanguageServer(SolidLanguageServer):
    """
    Provides MATLAB specific instantiation of the LanguageServer class using the official
    MathWorks MATLAB Language Server.

    The MATLAB language server requires:
        - MATLAB R2021b or later installed on the system
        - Node.js for running the language server

    The language server is automatically downloaded from the VS Code marketplace
    (MathWorks.language-matlab extension) and extracted.

    You can pass the following entries in ls_specific_settings["matlab"]:
        - matlab_path: Path to MATLAB installation (overrides MATLAB_PATH env var)
        - matlab_extension_version: Override the pinned MathWorks VS Code extension
          version downloaded by Serena (default: the bundled Serena version)
        - index_workspace: Enable/disable MATLAB workspace indexing on servers that
          advertise experimental.matlabCrossFileReferences v1 (default: True)
    """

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
            # Bumped to 3 in Wave 8a so existing raw (2, 3) and high-level (6, (2, 3)) caches invalidate
            # and purge synthetic classdef methods/properties/enumeration block pseudo-symbols.
            cache_version_raw_document_symbols=3,
        )

        assert isinstance(self._dependency_provider, self.DependencyProvider)
        self._matlab_path = self._dependency_provider.get_matlab_path()

        self.server_ready = threading.Event()
        self.initialize_searcher_command_available = threading.Event()
        self._server_supports_pull_diagnostics = False
        self._server_supports_cross_file_references = False
        self._server_supports_implementations = False
        self._server_supports_safe_delete = False
        self._server_supports_cross_file_rename = False
        self._server_supports_definition_status = False
        self._server_supports_field_paths = False
        self._server_supports_outgoing_calls = False
        self._server_supports_workspace_symbols = False
        self._static_hover_support = False
        self._dynamic_hover_registration_ids: set[str] = set()
        self._index_workspace_enabled = False

    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return self.DependencyProvider(self._custom_settings, self._ls_resources_dir)

    class DependencyProvider(LanguageServerDependencyProvider):
        def __init__(self, custom_settings: SolidLSPSettings.CustomLSSettings, ls_resources_dir: str):
            super().__init__(custom_settings, ls_resources_dir)
            self._matlab_path: str | None = None

        @classmethod
        def _download_matlab_extension(cls, url: str, target_dir: str, expected_sha256: str | None) -> bool:
            """
            Download and extract the MATLAB extension from VS Code marketplace.

            The VS Code marketplace packages extensions as .vsix files (which are ZIP archives).
            This method downloads the VSIX file and extracts it to get the language server.
            """
            try:
                log.info(f"Downloading MATLAB extension from {url}")
                os.makedirs(target_dir, exist_ok=True)
                FileUtils.download_and_extract_archive_verified(
                    url,
                    target_dir,
                    "zip",
                    expected_sha256=expected_sha256,
                    allowed_hosts=MATLAB_EXTENSION_ALLOWED_HOSTS,
                )
                log.info("MATLAB extension extracted successfully")
                return True

            except Exception as e:
                log.error(f"Error downloading/extracting MATLAB extension: {e}")
                return False

        def _find_matlab_extension(self) -> str | None:
            """
            Find MATLAB extension in various locations.

            Search order:
            1. Environment variable (MATLAB_EXTENSION_PATH)
            2. Default download location (~/.serena/ls_resources/matlab-extension)
            3. VS Code installed extensions

            Returns:
                Path to MATLAB extension directory or None if not found

            """
            # Check environment variable
            env_path = os.environ.get("MATLAB_EXTENSION_PATH")
            if env_path and os.path.exists(env_path):
                log.debug(f"Found MATLAB extension via MATLAB_EXTENSION_PATH: {env_path}")
                return env_path
            elif env_path:
                log.warning(f"MATLAB_EXTENSION_PATH set but directory not found: {env_path}")

            # Check the resolved-version download location (versioned for non-INITIAL, legacy "matlab-extension" for INITIAL)
            matlab_extension_version = self._custom_settings.get("matlab_extension_version", DEFAULT_MATLAB_EXTENSION_VERSION)
            default_path = os.path.join(self._ls_resources_dir, _matlab_extension_dirname(matlab_extension_version), "extension")
            if os.path.exists(default_path):
                log.debug(f"Found MATLAB extension in default location: {default_path}")
                return default_path

            # Search VS Code extensions, selecting the newest valid semantic version deterministically
            vscode_extensions_dir = os.path.expanduser("~/.vscode/extensions")
            if os.path.exists(vscode_extensions_dir):
                newest_extension: tuple[tuple[int, ...], str] | None = None
                for entry in os.listdir(vscode_extensions_dir):
                    match = re.fullmatch(r"mathworks\.language-matlab-(\d+\.\d+\.\d+)", entry)
                    if match is None:
                        continue
                    ext_path = os.path.join(vscode_extensions_dir, entry)
                    if os.path.isdir(ext_path):
                        version = tuple(int(part) for part in match.group(1).split("."))
                        candidate = (version, ext_path)
                        if newest_extension is None or candidate > newest_extension:
                            newest_extension = candidate
                if newest_extension is not None:
                    _, ext_path = newest_extension
                    log.debug(f"Found MATLAB extension in VS Code: {ext_path}")
                    return ext_path

            log.debug("MATLAB extension not found in any known location")
            return None

        def _download_and_install_matlab_extension(self) -> str | None:
            """
            Download and install MATLAB extension from VS Code marketplace.

            Returns:
                Path to installed extension or None if download failed

            """
            matlab_extension_version = self._custom_settings.get("matlab_extension_version", DEFAULT_MATLAB_EXTENSION_VERSION)
            matlab_extension_dir = os.path.join(self._ls_resources_dir, _matlab_extension_dirname(matlab_extension_version))
            matlab_extension_url = (
                "https://marketplace.visualstudio.com/_apis/public/gallery/publishers/MathWorks/"
                f"vsextensions/language-matlab/{matlab_extension_version}/vspackage"
            )

            log.info(f"Downloading MATLAB extension from: {matlab_extension_url}")

            if self._download_matlab_extension(matlab_extension_url, matlab_extension_dir, _matlab_extension_sha(matlab_extension_version)):
                extension_path = os.path.join(matlab_extension_dir, "extension")
                if os.path.exists(extension_path):
                    log.info("MATLAB extension downloaded and installed successfully")
                    return extension_path
                else:
                    log.error(f"Download completed but extension not found at: {extension_path}")
            else:
                log.error("Failed to download MATLAB extension from marketplace")

            return None

        @classmethod
        def _get_executable_path(cls, extension_path: str) -> str:
            """
            Get the path to the MATLAB language server executable based on platform.

            The language server is a Node.js script located in the extension's server directory.
            """
            # The MATLAB extension bundles the language server in the 'server' directory
            server_dir = os.path.join(extension_path, "server", "out")
            main_script = os.path.join(server_dir, "index.js")

            if os.path.exists(main_script):
                return main_script

            # Alternative location
            alt_script = os.path.join(extension_path, "out", "index.js")
            if os.path.exists(alt_script):
                return alt_script

            raise RuntimeError(f"MATLAB language server script not found in extension at {extension_path}")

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

            matlab_path = self._custom_settings.get("matlab_path")

            if not matlab_path:
                matlab_path = self._find_matlab_installation()  # Raises RuntimeError if not found

            # Verify MATLAB path exists
            if not os.path.isdir(matlab_path):
                raise RuntimeError(f"MATLAB installation directory does not exist: {matlab_path}")

            log.info(f"Using MATLAB installation: {matlab_path}")

            self._matlab_path = matlab_path
            return matlab_path

        def create_launch_command(self) -> list[str]:
            # Verify node is installed
            node_path = shutil.which("node")
            if node_path is None:
                raise RuntimeError("Node.js is not installed or isn't in PATH. Please install Node.js and try again.")

            # Find existing extension or download if needed
            extension_path = self._find_matlab_extension()
            if extension_path is None:
                log.info("MATLAB extension not found on disk, attempting to download...")
                extension_path = self._download_and_install_matlab_extension()

            if extension_path is None:
                raise RuntimeError(
                    "Failed to locate or download MATLAB Language Server. Please either:\n"
                    "1. Set MATLAB_EXTENSION_PATH environment variable to the MATLAB extension directory\n"
                    "2. Install the MATLAB extension in VS Code (MathWorks.language-matlab)\n"
                    "3. Ensure internet connection for automatic download"
                )

            # Get the language server script path
            server_script = self._get_executable_path(extension_path)

            if not os.path.exists(server_script):
                raise RuntimeError(f"MATLAB Language Server script not found at: {server_script}")

            # Build the command to run the language server
            # The MATLAB language server is run via Node.js with the --stdio flag
            cmd = [node_path, server_script, "--stdio"]
            return cmd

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
                            "textDocument/definition",
                            "matlab/definitionWithStatus",
                            "textDocument/references",
                            "matlab/referencesWithStatus",
                            "textDocument/implementation",
                            "matlab/implementationsWithStatus",
                            "matlab/fieldPathUsagesWithStatus",
                            "workspace/symbol",
                            "matlab/workspaceSymbolsWithStatus",
                            "textDocument/prepareRename",
                            "textDocument/rename",
                            "matlab/renameWithStatus",
                            "matlab/safeDelete",
                            "matlab/validatePlanFreshness",
                            "matlab/syncAfterWorkspaceMutation",
                        ],
                    },
                },
            },
        }
        return initialize_params

    def _supports_pull_diagnostics(self) -> bool:
        """Use pull diagnostics when negotiated via the server's diagnosticProvider capability."""
        return bool(getattr(self, "_server_supports_pull_diagnostics", False))

    def _is_pull_diagnostics_authoritative(self) -> bool:
        """A negotiated pull diagnostics report from MATLAB LS is complete on its own."""
        return self._supports_pull_diagnostics()

    def _supports_cross_file_references(self) -> bool:
        """Whether the connected MATLAB LS negotiated cross-file reference support v1."""
        return bool(getattr(self, "_server_supports_cross_file_references", False))

    def _supports_implementations(self) -> bool:
        """Whether the connected MATLAB LS negotiated implementation support v1."""
        return bool(getattr(self, "_server_supports_implementations", False))

    def strips_utf8_bom_in_document_positions(self) -> bool:
        """MATLAB LS strips leading UTF-8 BOMs when normalizing MATLAB source text."""
        return True

    def _supports_safe_delete(self) -> bool:
        """Whether the connected MATLAB LS negotiated safe-delete support v1."""
        return bool(getattr(self, "_server_supports_safe_delete", False))

    def _supports_cross_file_rename(self) -> bool:
        """Whether the connected MATLAB LS negotiated cross-file rename support v1."""
        return bool(getattr(self, "_server_supports_cross_file_rename", False))

    def _supports_definition_status(self) -> bool:
        """Whether the connected MATLAB LS negotiated semantic definition status support v1."""
        return bool(getattr(self, "_server_supports_definition_status", False))

    def _supports_field_paths(self) -> bool:
        """Whether the connected MATLAB LS negotiated struct field-path analysis support v1."""
        return bool(getattr(self, "_server_supports_field_paths", False))

    def supports_field_path_usages_for_server(self) -> bool:
        """Field-path usage lookup requires negotiated field-path support v1 and enabled workspace indexing."""
        return self._supports_field_paths() and self._is_index_workspace_enabled()

    def get_unsupported_field_paths_reason(self) -> str:
        if not self._supports_field_paths():
            return (
                "Connected MATLAB language server does not advertise struct field-path support "
                "(experimental.matlabFieldPaths v1 with supportsFieldPathStatus=true)."
            )
        if not self._is_index_workspace_enabled():
            return "MATLAB workspace indexing (index_workspace) is disabled; find_field_path_usages is unavailable."
        return "MATLAB struct field-path analysis is unavailable."

    def _supports_outgoing_calls(self) -> bool:
        """Whether the connected MATLAB LS negotiated depth-1 outgoing calls support v1."""
        return bool(getattr(self, "_server_supports_outgoing_calls", False))

    def supports_outgoing_calls_for_server(self) -> bool:
        """Outgoing-calls analysis requires negotiated matlabCallHierarchy v1 (works with or without index_workspace)."""
        return self._supports_outgoing_calls()

    def get_unsupported_outgoing_calls_reason(self) -> str:
        if not self._supports_outgoing_calls():
            return (
                "Connected MATLAB language server does not advertise outgoing-calls support "
                "(experimental.matlabCallHierarchy v1 with supportsOutgoingCallsStatus=true)."
            )
        return "MATLAB outgoing-calls analysis is unavailable."

    def _supports_workspace_symbols(self) -> bool:
        """Whether the connected MATLAB LS negotiated workspaceSymbolProvider + matlabWorkspaceSymbols v1."""
        return bool(getattr(self, "_server_supports_workspace_symbols", False))

    def supports_workspace_symbols_narrowing(self) -> bool:
        """Workspace-symbol narrowing requires negotiated matlabWorkspaceSymbols v1 and enabled workspace indexing."""
        return self._supports_workspace_symbols() and self._is_index_workspace_enabled()

    def get_unsupported_workspace_symbols_reason(self) -> str:
        if not self._supports_workspace_symbols():
            return (
                "Connected MATLAB language server does not advertise workspace-symbol support "
                "(workspaceSymbolProvider and experimental.matlabWorkspaceSymbols v1 with "
                "supportsWorkspaceSymbolStatus=true)."
            )
        if not self._is_index_workspace_enabled():
            return "MATLAB workspace indexing (index_workspace) is disabled; workspace-symbol narrowing is unavailable."
        return "MATLAB workspace-symbol narrowing is unavailable."

    def _supports_hover(self) -> bool:
        """Whether the connected MATLAB LS negotiated hover support statically or dynamically."""
        static_hover = bool(getattr(self, "_static_hover_support", False))
        dynamic_ids = getattr(self, "_dynamic_hover_registration_ids", None)
        return static_hover or bool(dynamic_ids)

    def request_hover(
        self, relative_file_path: str, line: int, column: int, file_buffer: LSPFileBuffer | None = None
    ) -> ls_types.Hover | None:
        if not self._supports_hover():
            return None
        return super().request_hover(relative_file_path, line, column, file_buffer=file_buffer)

    def _supports_mutation_protocol(self) -> bool:
        """Whether the connected MATLAB LS negotiated Wave 5/6 plan-freshness & mutation-barrier RPCs."""
        return self._supports_safe_delete() or self._supports_cross_file_rename()

    def _is_index_workspace_enabled(self) -> bool:
        """Whether workspace indexing is enabled on a server that supports cross-file analysis."""
        return bool(getattr(self, "_index_workspace_enabled", False))

    def get_unsupported_safe_delete_reason(self) -> str:
        if not self._supports_safe_delete():
            return (
                "Connected MATLAB language server does not advertise safe-delete support "
                "(experimental.matlabSafeDelete v1 with supportsDeletePlan, supportsFreshnessValidation, "
                "and supportsMutationBarrier)."
            )
        if not self._is_index_workspace_enabled():
            return "MATLAB workspace indexing (index_workspace) is disabled; safe_delete_symbol is unavailable."
        return "MATLAB safe_delete_symbol is unavailable."

    def get_unsupported_rename_reason(self) -> str:
        if not self._supports_cross_file_rename():
            return (
                "Connected MATLAB language server does not advertise cross-file rename support "
                "(renameProvider and experimental.matlabCrossFileRename v1 with "
                "supportsFileAndClassFolderRename, supportsRenameStatus, "
                "supportsFreshnessValidation, and supportsMutationBarrier)."
            )
        if not self._is_index_workspace_enabled():
            return "MATLAB workspace indexing (index_workspace) is disabled; rename_symbol is unavailable."
        return "MATLAB rename_symbol is unavailable."

    def supports_implementation_request_for_server(self) -> bool:
        """Implementation lookup requires negotiated implementation support v1 and enabled workspace indexing."""
        return self._supports_implementations() and self._is_index_workspace_enabled()

    def get_unsupported_implementation_reason(self) -> str:
        if not self._supports_implementations():
            return (
                "Connected MATLAB language server does not advertise implementation support "
                "(implementationProvider and experimental.matlabImplementations v1 with supportsImplementationStatus=true)."
            )
        if not self._is_index_workspace_enabled():
            return "MATLAB workspace indexing (index_workspace) is disabled; find_implementations is unavailable."
        return super().get_unsupported_implementation_reason()

    def _get_ordered_ignored_paths(self) -> list[str]:
        """Return ordered repository-root-relative ignore patterns for MLS workspace discovery."""
        config = getattr(self, "config", None)
        ignored_paths = getattr(config, "ignored_paths", None) if config is not None else None
        if not ignored_paths:
            return []
        return [str(pattern) for pattern in ignored_paths]

    def supports_reference_diagnostics(self) -> bool:
        """Reference-wide diagnostics require negotiated cross-file reference support with workspace indexing enabled."""
        return self._supports_cross_file_references() and self._is_index_workspace_enabled()

    def include_file_and_section_reference_diagnostics(self) -> bool:
        """Retain MATLAB plain script (File) and %% section (Module) callers during reference diagnostics."""
        return True

    def _get_wait_time_for_cross_file_referencing(self) -> float:
        """Servers with explicit cross-file indexing barriers do not require an artificial startup sleep."""
        if (
            self._supports_cross_file_references()
            or self._supports_implementations()
            or self._supports_safe_delete()
            or self._supports_cross_file_rename()
            or self._supports_field_paths()
            or self._supports_workspace_symbols()
        ):
            return 0.0
        return super()._get_wait_time_for_cross_file_referencing()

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
        if not self._supports_definition_status():
            request = self.DefinitionLocationRequest(self, relative_file_path, line, column)
            request.enforce_workspace_containment = True
            locations = request.execute()
            dropped = list(request.dropped_locations)
            if locations:
                return DefinitionLocationsResult(locations=locations, status="resolved", dropped_locations=dropped)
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
            return DefinitionLocationsResult(locations=[], status="not_found", dropped_locations=dropped)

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
        (``SymbolKind.Module``) when the negotiated Wave 7 server returned the canonical
        file-level script sentinel ``(0,0)-(0,0)``.
        """
        if not self._supports_definition_status():
            return False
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
        Synthesize a ``SymbolKind.File`` symbol when the negotiated Wave 7 server resolves
        a definition to the canonical file-level MATLAB script sentinel ``(0,0)-(0,0)``
        (including both symbol-less scripts like ``matlab/startup.m`` and scripts containing
        ``%%`` sections or local helper functions), without misclassifying stock-server
        whole-file ``(0,0)-(0,0)`` locations or variable assignments inside scripts as
        ``File`` symbols.
        """
        if not self._supports_definition_status():
            return None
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

            self.failed_files = self._parse_string_list(payload.get("failedFiles"), "failedFiles")
            self.skipped_files = self._parse_string_list(payload.get("skippedFiles"), "skippedFiles")
            self.unresolved_candidates = self._parse_unresolved_candidates(payload.get("unresolvedCandidates"))

            ret: list[ls_types.Location] = []
            for raw_item in raw_locations:
                if not isinstance(raw_item, dict):
                    raise SolidLSPException(f"Invalid matlab/referencesWithStatus response: malformed location item {raw_item!r}")
                item = cast(dict[str, Any], raw_item)
                if not isinstance(item.get(LSPConstants.URI), str):
                    raise SolidLSPException(f"Invalid matlab/referencesWithStatus response: location uri must be a string in {item!r}")
                self._validate_lsp_range(item.get(LSPConstants.RANGE), "locations")
                if location := self.convert_location_item(cast(dict[str, object], item)):
                    ret.append(location)
            return ret

    def request_references_with_status(self, relative_file_path: str, line: int, column: int) -> ReferenceLocationsResult:
        if not self._supports_cross_file_references():
            request = self.ReferencesLocationRequest(self, relative_file_path, line, column)
            locations = request.execute()
            return ReferenceLocationsResult(
                locations=locations,
                status="unsupported",
                reason=(
                    "Connected MATLAB language server does not advertise cross-file reference support "
                    "(experimental.matlabCrossFileReferences v1 with supportsReferenceStatus=true); "
                    "results may be limited to the current file or @Class folder."
                ),
                symbol_scope="file",
                dropped_locations=list(request.dropped_locations),
            )

        if not self._is_index_workspace_enabled():
            if not self.server_started:
                log.error("request_references_with_status called before Language Server started")
                raise SolidLSPException("Language Server not started")
            return ReferenceLocationsResult(
                locations=[],
                status="unsupported",
                reason="MATLAB workspace indexing (index_workspace) is disabled; cross-file reference search is unavailable.",
                symbol_scope="workspace",
            )

        request = self._MatlabReferencesWithStatusRequest(self, relative_file_path, line, column)
        locations = request.execute()
        dropped = list(request.dropped_locations)
        status, reason = self._downgrade_for_dropped_locations(request.status, request.reason, dropped)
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
        if not self._supports_implementations():
            return ImplementationLocationsResult(
                locations=[],
                status="unsupported",
                reason=self.get_unsupported_implementation_reason(),
            )

        if not self._is_index_workspace_enabled():
            if not self.server_started:
                log.error("request_implementation_with_status called before Language Server started")
                raise SolidLSPException("Language Server not started")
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
        if not self.server_started:
            log.error("request_field_path_usages_with_status called before Language Server started")
            raise SolidLSPException("Language Server not started")

        if not self._supports_field_paths():
            return FieldPathUsagesResult.unsupported(self.get_unsupported_field_paths_reason())

        if not self._is_index_workspace_enabled():
            return FieldPathUsagesResult.unsupported(self.get_unsupported_field_paths_reason())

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

        def _parse_workspace_callees(
            self, raw_callees: object
        ) -> tuple[list[OutgoingWorkspaceCallee], list[ls_types.Location], int]:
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
                drop_msg = f"Filtered out {dropped_callees} workspace callee location(s) (outside repository, ignored, or nonexistent path)."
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
        if not self.server_started:
            log.error("request_outgoing_calls_with_status called before Language Server started")
            raise SolidLSPException("Language Server not started")

        if not self._supports_outgoing_calls():
            return OutgoingCallsResult.unsupported(self.get_unsupported_outgoing_calls_reason())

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

    @classmethod
    def _is_path_within_folder(cls, abs_path: str, folder_abs: str) -> bool:
        norm_path = cls._norm_platform_path(abs_path)
        norm_folder = cls._norm_platform_path(folder_abs)
        try:
            return os.path.commonpath([norm_path, norm_folder]) == norm_folder
        except ValueError:
            return False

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

    def request_workspace_symbols_with_status(self, query: str = "") -> WorkspaceSymbolsResult:
        if not self.server_started:
            return WorkspaceSymbolsResult.unsupported("Language Server not started.")

        if not self.supports_workspace_symbols_narrowing():
            return WorkspaceSymbolsResult.unsupported(self.get_unsupported_workspace_symbols_reason())

        response: object | None = None
        last_error: Exception | None = None
        for attempt in range(2):
            try:
                response = self.server.send_request("matlab/workspaceSymbolsWithStatus", {"query": query})
                last_error = None
                break
            except SolidLSPException as exc:
                last_error = exc
                if isinstance(exc.cause, LSPError) and exc.cause.code == LSPErrorCodes.ContentModified and attempt == 0:
                    continue
                return WorkspaceSymbolsResult(
                    status="partial",
                    reason=f"matlab/workspaceSymbolsWithStatus failed: {exc}",
                )
            except Exception as exc:
                last_error = exc
                return WorkspaceSymbolsResult(
                    status="partial",
                    reason=f"matlab/workspaceSymbolsWithStatus failed: {exc}",
                )

        if last_error is not None or not isinstance(response, dict):
            return WorkspaceSymbolsResult(
                status="partial",
                reason="Malformed response from matlab/workspaceSymbolsWithStatus.",
            )

        payload = cast(dict[str, Any], response)
        raw_status = payload.get("status")
        if raw_status not in ("complete", "partial", "unsupported"):
            return WorkspaceSymbolsResult(
                status="partial",
                reason=f"Unsupported status in matlab/workspaceSymbolsWithStatus response: {raw_status!r}",
            )
        status = cast(WorkspaceSymbolCompletenessStatus, raw_status)
        reason = payload.get("reason") if isinstance(payload.get("reason"), str) else None
        workspace_scope = (
            payload.get("workspaceScope")
            if isinstance(payload.get("workspaceScope"), str)
            else "closed_world_indexed_workspace"
        )
        raw_failed = payload.get("failedFiles")
        failed_files = [str(f) for f in raw_failed] if isinstance(raw_failed, list) else []
        raw_skipped = payload.get("skippedFiles")
        skipped_files = [str(f) for f in raw_skipped] if isinstance(raw_skipped, list) else []

        if status != "complete":
            return WorkspaceSymbolsResult(
                status=status,
                reason=reason,
                workspace_scope=workspace_scope,
                failed_files=failed_files,
                skipped_files=skipped_files,
            )

        raw_symbols = payload.get("symbols")
        if not isinstance(raw_symbols, list):
            return WorkspaceSymbolsResult(
                status="partial",
                reason="Malformed 'symbols' list in matlab/workspaceSymbolsWithStatus response.",
            )

        indexed_folders = list(getattr(self, "_abs_workspace_folders_indexed", [self.repository_root_path]))
        additional_folders = list(getattr(self, "_abs_workspace_folders_additional", []))
        is_trusted = bool(getattr(self.config, "is_project_trusted", False))

        valid_entries: list[WorkspaceSymbolEntry] = []
        dropped_locations: list[DroppedReferenceLocation] = []
        has_unexpected_drops = False

        for raw_item in raw_symbols:
            if not isinstance(raw_item, dict):
                dropped_locations.append(DroppedReferenceLocation(uri="", reason="invalid_item"))
                has_unexpected_drops = True
                continue
            item = cast(dict[str, Any], raw_item)
            uri = item.get("uri")
            name = item.get("name")
            name_path = item.get("namePath")
            raw_kind = item.get("kind")
            raw_range = item.get("range")
            raw_sel_range = item.get("selectionRange")
            if (
                not isinstance(uri, str)
                or not uri
                or not isinstance(name, str)
                or not isinstance(name_path, str)
                or not isinstance(raw_kind, int)
                or not isinstance(raw_range, dict)
                or not isinstance(raw_sel_range, dict)
            ):
                dropped_locations.append(DroppedReferenceLocation(uri=str(uri or ""), reason="invalid_item"))
                has_unexpected_drops = True
                continue

            try:
                abs_path = PathUtils.uri_to_path(uri)
            except Exception:
                dropped_locations.append(DroppedReferenceLocation(uri=uri, reason="invalid_item"))
                has_unexpected_drops = True
                continue

            matched_indexed_folder = next(
                (folder for folder in indexed_folders if self._is_path_within_folder(abs_path, folder)),
                None,
            )
            if matched_indexed_folder is None:
                # Intentional scope filter: exclude ls_additional_workspace_folders-only paths cleanly
                # without downgrading completeness or triggering fallback.
                if any(self._is_path_within_folder(abs_path, add_folder) for add_folder in additional_folders):
                    continue
                dropped_locations.append(DroppedReferenceLocation(uri=uri, path=abs_path, reason="outside_repository"))
                has_unexpected_drops = True
                continue

            if not is_trusted:
                if self._has_symlink_or_junction_on_path(matched_indexed_folder, abs_path):
                    dropped_locations.append(DroppedReferenceLocation(uri=uri, path=abs_path, reason="outside_repository"))
                    has_unexpected_drops = True
                    continue
                try:
                    resolved_abs = str(pathlib.Path(abs_path).resolve())
                    resolved_folder = str(pathlib.Path(matched_indexed_folder).resolve())
                    if not self._is_path_within_folder(resolved_abs, resolved_folder):
                        dropped_locations.append(DroppedReferenceLocation(uri=uri, path=abs_path, reason="outside_repository"))
                        has_unexpected_drops = True
                        continue
                except OSError:
                    dropped_locations.append(DroppedReferenceLocation(uri=uri, path=abs_path, reason="nonexistent_path"))
                    has_unexpected_drops = True
                    continue

            try:
                rel_path = os.path.relpath(abs_path, self.repository_root_path)
            except ValueError:
                dropped_locations.append(DroppedReferenceLocation(uri=uri, path=abs_path, reason="outside_repository"))
                has_unexpected_drops = True
                continue
            if rel_path.startswith(".."):
                dropped_locations.append(DroppedReferenceLocation(uri=uri, path=abs_path, reason="outside_repository"))
                has_unexpected_drops = True
                continue

            if self.is_ignored_path(rel_path, check_path_for_ignored_dirnames=True):
                dropped_locations.append(DroppedReferenceLocation(uri=uri, path=rel_path, reason="ignored_path"))
                has_unexpected_drops = True
                continue

            try:
                sym_kind = ls_types.SymbolKind(raw_kind)
            except ValueError:
                dropped_locations.append(DroppedReferenceLocation(uri=uri, path=rel_path, reason="invalid_item"))
                has_unexpected_drops = True
                continue

            qualified_name = item.get("qualifiedName") if isinstance(item.get("qualifiedName"), str) else None
            container_name = item.get("containerName") if isinstance(item.get("containerName"), str) else ""
            valid_entries.append(
                WorkspaceSymbolEntry(
                    uri=uri,
                    relative_path=rel_path,
                    name=name,
                    name_path=name_path,
                    qualified_name=qualified_name,
                    container_name=container_name,
                    kind=sym_kind,
                    range=cast(ls_types.Range, raw_range),
                    selection_range=cast(ls_types.Range, raw_sel_range),
                    is_prototype=bool(item.get("isPrototype", False)),
                    has_concrete_sibling=bool(item.get("hasConcreteSibling", False)),
                    is_private_folder=bool(item.get("isPrivateFolder", False)),
                )
            )

        final_status: WorkspaceSymbolCompletenessStatus = "partial" if has_unexpected_drops else "complete"
        final_reason = (
            "One or more workspace symbol candidates were dropped during containment, symlink, or ignore checks."
            if has_unexpected_drops
            else reason
        )
        return WorkspaceSymbolsResult(
            status=final_status,
            reason=final_reason,
            workspace_scope=workspace_scope,
            symbols=valid_entries,
            failed_files=failed_files,
            skipped_files=skipped_files,
            dropped_locations=dropped_locations,
            has_unexpected_drops=has_unexpected_drops,
        )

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
        Requests a provably sound safe-delete plan from MATLAB Language Server (`matlab/safeDelete`).

        NEVER returns ``None`` so MATLAB never falls back to Serena's generic text-only ``delete_symbol()``.
        Fails closed on stock MathWorks LS or when ``index_workspace`` is disabled.
        """
        if not self._supports_safe_delete():
            return SafeDeletePlanResult(
                can_delete=False,
                status="unsupported",
                reason=self.get_unsupported_safe_delete_reason(),
            )
        if not self._is_index_workspace_enabled():
            if not self.server_started:
                log.error("request_safe_delete_plan called before Language Server started")
                raise SolidLSPException("Language Server not started")
            return SafeDeletePlanResult(
                can_delete=False,
                status="unsupported",
                reason=self.get_unsupported_safe_delete_reason(),
            )
        if not self.server_started:
            log.error("request_safe_delete_plan called before Language Server started")
            raise SolidLSPException("Language Server not started")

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

        Fails closed on stock MathWorks LS or when ``index_workspace`` is disabled, never falling
        back to stock file-local ``textDocument/rename``.
        """
        if not self._supports_cross_file_rename():
            raise SolidLSPException(self.get_unsupported_rename_reason())
        if not self._is_index_workspace_enabled():
            if not self.server_started:
                log.error("request_rename_symbol_plan called before Language Server started")
                raise SolidLSPException("Language Server not started")
            raise SolidLSPException(self.get_unsupported_rename_reason())
        if not self.server_started:
            log.error("request_rename_symbol_plan called before Language Server started")
            raise SolidLSPException("Language Server not started")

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
        if not self._supports_mutation_protocol():
            return FreshnessResult(
                fresh=False,
                reason="Connected MATLAB language server does not advertise mutation plan freshness validation.",
            )
        if not self.server_started:
            raise SolidLSPException("Language Server not started")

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
        if not self._supports_mutation_protocol():
            return MutationSyncResult(synced=True)
        if not self.server_started:
            raise SolidLSPException("Language Server not started")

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

    def _start_server(self) -> None:
        """Start the MATLAB Language Server and wait for it to be ready."""
        self._server_supports_field_paths = False
        self._static_hover_support = False
        self._dynamic_hover_registration_ids = set()

        def register_capability_handler(params: dict) -> None:
            assert "registrations" in params
            for registration in params["registrations"]:
                if not isinstance(registration, dict):
                    continue
                method = registration.get("method")
                if method == "workspace/executeCommand":
                    self.initialize_searcher_command_available.set()
                elif method == "textDocument/hover":
                    reg_id = registration.get("id")
                    if isinstance(reg_id, str) and reg_id:
                        self._dynamic_hover_registration_ids.add(reg_id)
            return

        def unregister_capability_handler(params: dict) -> None:
            unregistrations = params.get("unregisterations", [])
            if not isinstance(unregistrations, list):
                return
            for unregistration in unregistrations:
                if not isinstance(unregistration, dict):
                    continue
                reg_id = unregistration.get("id")
                method = unregistration.get("method")
                if isinstance(reg_id, str) and reg_id and (method is None or method == "textDocument/hover"):
                    self._dynamic_hover_registration_ids.discard(reg_id)
            return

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
                    # Return MATLAB configuration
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
            message_text = msg.get("message", "")
            # Check for MATLAB language server ready signals
            # Wait for "MVM attach success" or "Adding workspace folder" which indicates MATLAB is fully ready
            # Note: "connected to" comes earlier but the server isn't fully ready at that point
            if "mvm attach success" in message_text.lower() or "adding workspace folder" in message_text.lower():
                log.info("MATLAB language server ready signal detected (MVM attached)")
                self.server_ready.set()

        self.server.on_request("client/registerCapability", register_capability_handler)
        self.server.on_request("client/unregisterCapability", unregister_capability_handler)
        self.server.on_notification("window/logMessage", window_log_message)
        self.server.on_request("workspace/executeClientCommand", execute_client_command_handler)
        self.server.on_request("workspace/workspaceFolders", workspace_folders_handler)
        self.server.on_request("workspace/configuration", workspace_configuration_handler)
        self.server.on_notification("$/progress", do_nothing)
        self.server.on_notification("textDocument/publishDiagnostics", do_nothing)

        log.info("Starting MATLAB server process")
        self.server.start()
        initialize_params = self._create_initialize_params()

        log.info("Sending initialize request from LSP client to LSP server and awaiting response")
        init_response = self.server.send.initialize(initialize_params)
        log.debug(f"Received initialize response from MATLAB server: {init_response}")

        # Verify basic capabilities
        capabilities = init_response.get("capabilities", {})
        assert capabilities.get("textDocumentSync") in [1, 2], "Expected Full or Incremental text sync"
        self._server_supports_pull_diagnostics = bool(capabilities.get("diagnosticProvider"))
        experimental_caps = capabilities.get("experimental")
        cross_file_caps = experimental_caps.get("matlabCrossFileReferences") if isinstance(experimental_caps, dict) else None
        cross_file_version = cross_file_caps.get("version") if isinstance(cross_file_caps, dict) else None
        self._server_supports_cross_file_references = (
            isinstance(cross_file_caps, dict)
            and type(cross_file_version) is int
            and cross_file_version == 1
            and cross_file_caps.get("supportsReferenceStatus") is True
        )
        impl_provider_cap = capabilities.get("implementationProvider")
        has_impl_provider = impl_provider_cap is True or isinstance(impl_provider_cap, dict)
        impl_caps = experimental_caps.get("matlabImplementations") if isinstance(experimental_caps, dict) else None
        impl_version = impl_caps.get("version") if isinstance(impl_caps, dict) else None
        self._server_supports_implementations = (
            has_impl_provider
            and isinstance(impl_caps, dict)
            and type(impl_version) is int
            and impl_version == 1
            and impl_caps.get("supportsImplementationStatus") is True
        )
        safe_delete_caps = experimental_caps.get("matlabSafeDelete") if isinstance(experimental_caps, dict) else None
        safe_delete_version = safe_delete_caps.get("version") if isinstance(safe_delete_caps, dict) else None
        self._server_supports_safe_delete = (
            isinstance(safe_delete_caps, dict)
            and type(safe_delete_version) is int
            and safe_delete_version == 1
            and safe_delete_caps.get("supportsDeletePlan") is True
            and safe_delete_caps.get("supportsFreshnessValidation") is True
            and safe_delete_caps.get("supportsMutationBarrier") is True
        )
        rename_provider_cap = capabilities.get("renameProvider")
        has_rename_provider = rename_provider_cap is True or isinstance(rename_provider_cap, dict)
        rename_caps = experimental_caps.get("matlabCrossFileRename") if isinstance(experimental_caps, dict) else None
        rename_version = rename_caps.get("version") if isinstance(rename_caps, dict) else None
        self._server_supports_cross_file_rename = (
            has_rename_provider
            and isinstance(rename_caps, dict)
            and type(rename_version) is int
            and rename_version == 1
            and rename_caps.get("supportsFileAndClassFolderRename") is True
            and rename_caps.get("supportsRenameStatus") is True
            and rename_caps.get("supportsFreshnessValidation") is True
            and rename_caps.get("supportsMutationBarrier") is True
        )
        def_provider_cap = capabilities.get("definitionProvider")
        has_def_provider = def_provider_cap is True or isinstance(def_provider_cap, dict)
        def_caps = experimental_caps.get("matlabDefinition") if isinstance(experimental_caps, dict) else None
        def_version = def_caps.get("version") if isinstance(def_caps, dict) else None
        self._server_supports_definition_status = (
            has_def_provider
            and isinstance(def_caps, dict)
            and type(def_version) is int
            and def_version == 1
            and def_caps.get("supportsDefinitionStatus") is True
        )
        field_path_caps = experimental_caps.get("matlabFieldPaths") if isinstance(experimental_caps, dict) else None
        field_path_version = field_path_caps.get("version") if isinstance(field_path_caps, dict) else None
        self._server_supports_field_paths = (
            isinstance(field_path_caps, dict)
            and type(field_path_version) is int
            and field_path_version == 1
            and field_path_caps.get("supportsFieldPathStatus") is True
        )
        call_hierarchy_caps = experimental_caps.get("matlabCallHierarchy") if isinstance(experimental_caps, dict) else None
        call_hierarchy_version = call_hierarchy_caps.get("version") if isinstance(call_hierarchy_caps, dict) else None
        self._server_supports_outgoing_calls = (
            isinstance(call_hierarchy_caps, dict)
            and type(call_hierarchy_version) is int
            and call_hierarchy_version == 1
            and call_hierarchy_caps.get("supportsOutgoingCallsStatus") is True
        )
        ws_sym_provider = capabilities.get("workspaceSymbolProvider")
        has_ws_sym_provider = ws_sym_provider is True or isinstance(ws_sym_provider, dict)
        ws_sym_caps = experimental_caps.get("matlabWorkspaceSymbols") if isinstance(experimental_caps, dict) else None
        ws_sym_version = ws_sym_caps.get("version") if isinstance(ws_sym_caps, dict) else None
        self._server_supports_workspace_symbols = (
            has_ws_sym_provider
            and isinstance(ws_sym_caps, dict)
            and type(ws_sym_version) is int
            and ws_sym_version == 1
            and ws_sym_caps.get("supportsWorkspaceSymbolStatus") is True
        )
        hover_cap = capabilities.get("hoverProvider")
        self._static_hover_support = hover_cap is True or isinstance(hover_cap, dict)
        custom_settings = getattr(self, "_custom_settings", None)
        index_workspace_setting = custom_settings.get("index_workspace", True) if custom_settings is not None else True
        self._index_workspace_enabled = (
            self._server_supports_cross_file_references
            or self._server_supports_implementations
            or self._server_supports_safe_delete
            or self._server_supports_cross_file_rename
            or self._server_supports_field_paths
            or self._server_supports_workspace_symbols
        ) and bool(index_workspace_setting)

        # Log available capabilities
        if self._server_supports_pull_diagnostics:
            log.info("MATLAB server supports pull diagnostics")
        if self._server_supports_cross_file_references:
            log.info(
                "MATLAB server supports cross-file references v1 (indexWorkspace=%s)",
                self._index_workspace_enabled,
            )
        if self._server_supports_implementations:
            log.info(
                "MATLAB server supports implementations v1 (indexWorkspace=%s)",
                self._index_workspace_enabled,
            )
        if self._server_supports_safe_delete:
            log.info(
                "MATLAB server supports safe delete v1 (indexWorkspace=%s)",
                self._index_workspace_enabled,
            )
        if self._server_supports_cross_file_rename:
            log.info(
                "MATLAB server supports cross-file rename v1 (indexWorkspace=%s)",
                self._index_workspace_enabled,
            )
        if self._server_supports_definition_status:
            log.info("MATLAB server supports semantic definition status v1")
        if self._server_supports_field_paths:
            log.info(
                "MATLAB server supports field paths v1 (indexWorkspace=%s)",
                self._index_workspace_enabled,
            )
        if self._server_supports_workspace_symbols:
            log.info(
                "MATLAB server supports workspace symbols v1 (indexWorkspace=%s)",
                self._index_workspace_enabled,
            )
        if "completionProvider" in capabilities:
            log.info("MATLAB server supports completions")
        if "definitionProvider" in capabilities:
            log.info("MATLAB server supports go-to-definition")
        if "referencesProvider" in capabilities:
            log.info("MATLAB server supports find-references")
        if "documentSymbolProvider" in capabilities:
            log.info("MATLAB server supports document symbols")
        if "documentFormattingProvider" in capabilities:
            log.info("MATLAB server supports document formatting")
        if "renameProvider" in capabilities:
            log.info("MATLAB server supports rename")
        if self._supports_hover():
            log.info("MATLAB server supports hover")

        self.server.notify.initialized({})

        # Wait for server readiness with timeout
        # MATLAB takes longer to start than most language servers (typically 10-30 seconds)
        log.info("Waiting for MATLAB language server to be ready (this may take up to 60 seconds)...")
        if not self.server_ready.wait(timeout=60.0):
            # Fallback: assume server is ready after timeout
            log.info("Timeout waiting for MATLAB server ready signal, proceeding anyway")
            self.server_ready.set()
        else:
            log.info("MATLAB server initialization complete")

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
