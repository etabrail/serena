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

from solidlsp import ls_types
from solidlsp.ls import (
    HierarchyCycleInfo,
    ImplementationCompletenessStatus,
    ImplementationLocationsResult,
    LanguageServerDependencyProvider,
    LSPFileBuffer,
    ReferenceCompletenessStatus,
    ReferenceLocationsResult,
    ReferenceSymbolScope,
    SolidLanguageServer,
    UnresolvedReferenceCandidate,
    UnresolvedSuperclassInfo,
)
from solidlsp.ls_config import LanguageServerConfig
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.ls_utils import FileUtils
from solidlsp.lsp_protocol_handler.lsp_constants import LSPConstants
from solidlsp.lsp_protocol_handler.lsp_types import DocumentSymbol, SymbolInformation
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
        )

        assert isinstance(self._dependency_provider, self.DependencyProvider)
        self._matlab_path = self._dependency_provider.get_matlab_path()

        self.server_ready = threading.Event()
        self.initialize_searcher_command_available = threading.Event()
        self._server_supports_pull_diagnostics = False
        self._server_supports_cross_file_references = False
        self._server_supports_implementations = False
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
                },
                "general": {
                    "staleRequestSupport": {
                        "cancel": False,
                        "retryOnContentModified": [
                            "textDocument/references",
                            "matlab/referencesWithStatus",
                            "textDocument/implementation",
                            "matlab/implementationsWithStatus",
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

    def _is_index_workspace_enabled(self) -> bool:
        """Whether workspace indexing is enabled on a server that supports cross-file analysis."""
        return bool(getattr(self, "_index_workspace_enabled", False))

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
        if self._supports_cross_file_references() or self._supports_implementations():
            return 0.0
        return super()._get_wait_time_for_cross_file_referencing()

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
        def _validate_lsp_range(value: object, context: str) -> ls_types.Range:
            if not isinstance(value, dict):
                raise SolidLSPException(f"Invalid matlab/referencesWithStatus response: malformed range in {context}")
            range_dict = cast(dict[str, Any], value)
            coords: list[tuple[int, int]] = []
            for endpoint in ("start", "end"):
                pos = range_dict.get(endpoint)
                if not isinstance(pos, dict):
                    raise SolidLSPException(f"Invalid matlab/referencesWithStatus response: malformed range.{endpoint} in {context}")
                pos_dict = cast(dict[str, Any], pos)
                line = pos_dict.get("line")
                character = pos_dict.get("character")
                if type(line) is not int or line < 0 or type(character) is not int or character < 0:
                    raise SolidLSPException(
                        f"Invalid matlab/referencesWithStatus response: invalid range.{endpoint} coordinates in {context}"
                    )
                coords.append((line, character))
            if coords[0] > coords[1]:
                raise SolidLSPException(f"Invalid matlab/referencesWithStatus response: reversed range in {context}")
            return cast(ls_types.Range, range_dict)

        @staticmethod
        def _parse_string_list(value: object, field_name: str) -> list[str]:
            if value is None:
                return []
            if not isinstance(value, list):
                raise SolidLSPException(f"Invalid matlab/referencesWithStatus response: '{field_name}' must be a list of strings")
            parsed: list[str] = []
            for item in value:
                if not isinstance(item, str):
                    raise SolidLSPException(f"Invalid matlab/referencesWithStatus response: '{field_name}' must be a list of strings")
                parsed.append(item)
            return parsed

        @classmethod
        def _parse_unresolved_candidates(cls, value: object) -> list[UnresolvedReferenceCandidate]:
            if value is None:
                return []
            if not isinstance(value, list):
                raise SolidLSPException("Invalid matlab/referencesWithStatus response: 'unresolvedCandidates' must be a list")
            parsed: list[UnresolvedReferenceCandidate] = []
            for raw_item in value:
                if not isinstance(raw_item, dict):
                    raise SolidLSPException("Invalid matlab/referencesWithStatus response: unresolved candidate must be an object")
                item = cast(dict[str, Any], raw_item)
                uri = item.get("uri")
                expression = item.get("expression")
                reason = item.get("reason")
                if not isinstance(uri, str) or not isinstance(expression, str) or not isinstance(reason, str):
                    raise SolidLSPException(f"Invalid matlab/referencesWithStatus response: malformed unresolved candidate {item!r}")
                valid_range = cls._validate_lsp_range(item.get("range"), "unresolvedCandidates")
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

    def _start_server(self) -> None:
        """Start the MATLAB Language Server and wait for it to be ready."""

        def register_capability_handler(params: dict) -> None:
            assert "registrations" in params
            for registration in params["registrations"]:
                if registration["method"] == "workspace/executeCommand":
                    self.initialize_searcher_command_available.set()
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
        custom_settings = getattr(self, "_custom_settings", None)
        index_workspace_setting = custom_settings.get("index_workspace", True) if custom_settings is not None else True
        self._index_workspace_enabled = (self._server_supports_cross_file_references or self._server_supports_implementations) and bool(
            index_workspace_setting
        )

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
