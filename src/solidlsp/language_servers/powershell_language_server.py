"""
Provides PowerShell specific instantiation of the LanguageServer class using PowerShell Editor Services.
Contains various configurations and settings specific to PowerShell scripting.

You can pass the following entries in ``ls_specific_settings["powershell"]``:
    - pses_version: Override the pinned PowerShell Editor Services version
      downloaded by Serena (default: the bundled Serena version).
    - psscriptanalyzer_version: Override the pinned PSScriptAnalyzer version
      saved into the bundled PowerShell Editor Services module path.
"""
# SPDX-License-Identifier: MIT

import logging
import shutil
import tempfile
import threading
from collections.abc import Hashable
from pathlib import Path

from overrides import override

from solidlsp.dependency_provider import LanguageServerDependencyProvider
from solidlsp.language_servers.release import LanguageServerDependencyProviderRelease, Release, ReleaseAsset
from solidlsp.language_servers.system_command import SystemCommand
from solidlsp.ls import DocumentDiagnosticsResult, LSPConstants, RawDocumentSymbol, SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig
from solidlsp.ls_types import SymbolKind
from solidlsp.ls_utils import PlatformId
from solidlsp.settings import SolidLSPSettings
from solidlsp.util.subprocess_util import subprocess_run

log = logging.getLogger(__name__)

PSSCRIPTANALYZER_VERSION = "1.25.0"


class PowerShellLanguageServer(SolidLanguageServer):
    """
    Provides PowerShell specific instantiation of the LanguageServer class using PowerShell Editor Services.
    Contains various configurations and settings specific to PowerShell scripting.
    """

    RELEASE = Release(
        program_name="PowerShell Editor Services",
        default_version="4.4.0",
        base_url="https://github.com/PowerShell/PowerShellEditorServices/releases/download/v{version}",
        assets=dict.fromkeys(PlatformId, ReleaseAsset("PowerShellEditorServices.zip", "PowerShellEditorServices/Start-EditorServices.ps1")),
        install_dir_name="powershell-{version}",
        legacy_version="4.4.0",
        legacy_install_dir_name="powershell",
        installation_hint="See https://github.com/PowerShell/PowerShellEditorServices for more details.",
    )
    PWSH = SystemCommand(
        product_name="PowerShell Core (pwsh)",
        names=("pwsh",),
        fallback_paths=(
            # Windows
            "${PROGRAMFILES}/PowerShell/7/pwsh.exe",
            "${PROGRAMFILES}/PowerShell/7-preview/pwsh.exe",
            "~/AppData/Local/Microsoft/PowerShell/pwsh.exe",
            # macOS and Linux
            "/usr/bin/pwsh",
            "/usr/local/bin/pwsh",
            "/opt/homebrew/bin/pwsh",
            "/opt/microsoft/powershell/7/pwsh",
            "~/.dotnet/tools/pwsh",
        ),
        installation_hint="Please install PowerShell 7+ from https://github.com/PowerShell/PowerShell",
    )

    _IGNORED_DIRNAMES = ("bin", "obj", ".vscode", "TestResults", "Output")

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings):
        super().__init__(config, repository_root_path, "powershell", solidlsp_settings)
        self.server_ready = threading.Event()

    @override
    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return self.DependencyProvider(self._custom_settings, self._ls_resources_dir)

    class DependencyProvider(LanguageServerDependencyProviderRelease):
        def __init__(self, custom_settings: SolidLSPSettings.CustomLSSettings, ls_resources_dir: str):
            super().__init__(custom_settings, ls_resources_dir, PowerShellLanguageServer.RELEASE, version_setting_key="pses_version")
            self._session_dir: Path | None = None
            """the temporary directory for the logs and the session details of the language server (if it was created)"""

        @staticmethod
        def _quote(value: str | Path) -> str:
            return "'" + str(value).replace("'", "''") + "'"

        @staticmethod
        def _get_modules_path(core_path: str) -> str:
            """
            :param core_path: the path of the script which starts PowerShell Editor Services
            :return: the directory in which PowerShell Editor Services looks for the modules on which it depends
            """
            return str(Path(core_path).parent)

        @override
        def _get_or_install_managed(self) -> str:
            pwsh_path = PowerShellLanguageServer.PWSH.get_path()
            core_path = super()._get_or_install_managed()
            self._install_script_analyzer(pwsh_path, self._get_modules_path(core_path))
            return core_path

        def _install_script_analyzer(self, pwsh_path: str, modules_path: str) -> None:
            version = self._custom_settings.get("psscriptanalyzer_version", PSSCRIPTANALYZER_VERSION)
            if (Path(modules_path) / "PSScriptAnalyzer" / version).exists():
                return
            log.info(f"PSScriptAnalyzer {version} not found. Installing...")
            save_command = (
                "Save-Module "
                "-Name PSScriptAnalyzer "
                f"-RequiredVersion {self._quote(version)} "
                f"-Path {self._quote(modules_path)} "
                "-Force "
                "-ErrorAction Stop"
            )
            subprocess_run([pwsh_path, "-NoLogo", "-NoProfile", "-Command", save_command], check=True, capture_output=False)

        @override
        def _create_launch_command(self, core_path: str) -> list[str]:
            pwsh_path = PowerShellLanguageServer.PWSH.get_path()
            self._session_dir = Path(tempfile.mkdtemp(prefix="solidlsp_pses_"))

            # start PowerShell Editor Services in stdio mode, which requires several parameters beyond just -Stdio.
            # The PowerShell command after -Command must be a single argument
            pses_command = (
                f"& {self._quote(core_path)} "
                f"-HostName 'SolidLSP' "
                f"-HostProfileId 'solidlsp' "
                f"-HostVersion '1.0.0' "
                f"-BundledModulesPath {self._quote(self._get_modules_path(core_path))} "
                f"-LogPath {self._quote(self._session_dir / 'pses.log')} "
                f"-LogLevel 'Information' "
                f"-SessionDetailsPath {self._quote(self._session_dir / 'session.json')} "
                f"-Stdio"
            )
            return [pwsh_path, "-NoLogo", "-NoProfile", "-Command", pses_command]

        def remove_session_dir(self) -> None:
            """
            Removes the logs and the session details of the language server.
            """
            if self._session_dir is not None:
                shutil.rmtree(self._session_dir, ignore_errors=True)

    @override
    def stop(self, shutdown_timeout: float = 2.0) -> None:
        try:
            super().stop(shutdown_timeout=shutdown_timeout)
        finally:
            if isinstance(self._dependency_provider, self.DependencyProvider):
                self._dependency_provider.remove_session_dir()

    @override
    def _document_symbols_cache_fingerprint(self) -> Hashable:
        normalize_symbol_name_version = 1
        return normalize_symbol_name_version

    @override
    def _normalize_symbol_name(self, symbol: RawDocumentSymbol, relative_file_path: str) -> str:
        original_name = symbol["name"]
        symbol_kind = symbol.get("kind")

        # normalize class declarations
        if symbol_kind == SymbolKind.Class:
            return original_name.removeprefix("class ").split("{", 1)[0].strip()

        # normalize method signatures
        if symbol_kind == SymbolKind.Method:
            return original_name.split("(", 1)[0].rsplit(None, 1)[-1]

        # normalize function declarations
        if symbol_kind == SymbolKind.Function:
            return original_name.removeprefix("function ").split("(", 1)[0].strip()

        return original_name

    def _create_base_initialize_params(self) -> dict:
        """
        Returns the initialize params for the PowerShell Editor Services.
        """
        return {
            "capabilities": {"workspace": {"configuration": True}},
        }

    @override
    def _prepare_launch(self) -> None:
        self._dynamic_capabilities: set[str] = set()

        def register_capability_handler(params: dict) -> None:
            """Handle dynamic capability registration from PSES."""
            registrations = params.get("registrations", [])
            for reg in registrations:
                method = reg.get("method", "")
                log.info(f"PSES registered dynamic capability: {method}")
                self._dynamic_capabilities.add(method)
                # Mark server ready when we get document symbol registration
                if method == "textDocument/documentSymbol":
                    self.server_ready.set()
            return

        def window_log_message(msg: dict) -> None:
            log.info(f"LSP: window/logMessage: {msg}")
            # Check for PSES ready signals
            message_text = msg.get("message", "")
            if "started" in message_text.lower() or "ready" in message_text.lower():
                log.info("PowerShell Editor Services ready signal detected")
                self.server_ready.set()

        def do_nothing(params: dict) -> None:
            return

        self.server.on_request("client/registerCapability", register_capability_handler)
        self.server.on_notification("window/logMessage", window_log_message)
        self.server.on_notification("powerShell/executionStatusChanged", do_nothing)

    @override
    def _complete_startup(self) -> None:
        # Wait for server readiness with timeout
        log.info("Waiting for PowerShell Editor Services to be ready...")
        if not self.server_ready.wait(timeout=10.0):
            # Fallback: assume server is ready after timeout
            log.info("Timeout waiting for PSES ready signal, proceeding anyway")
            self.server_ready.set()
        else:
            log.info("PowerShell Editor Services initialization complete")

    @override
    def _prepare_open_document_for_diagnostics(self, uri: str) -> None:
        self.server.notify.did_save_text_document(
            {  # ty: ignore[invalid-argument-type]  # dict built from LSPConstants keys; shape matches the TypedDict
                LSPConstants.TEXT_DOCUMENT: {
                    LSPConstants.URI: uri,
                }
            }
        )

    @override
    def request_text_document_diagnostics_with_status(
        self,
        relative_file_path: str,
        start_line: int = 0,
        end_line: int = -1,
        min_severity: int = 4,
    ) -> DocumentDiagnosticsResult:
        uri = self._validate_text_document_diagnostics_request(relative_file_path, start_line, end_line, min_severity)
        published_uri = self._get_published_diagnostics_uri(uri)
        diagnostics_before_request = self._get_published_diagnostics_generation(published_uri)

        with self.open_file(relative_file_path):
            self.server.notify.did_save_text_document(
                {  # ty: ignore[invalid-argument-type]  # dict built from LSPConstants keys; shape matches the TypedDict
                    LSPConstants.TEXT_DOCUMENT: {
                        LSPConstants.URI: uri,
                    }
                }
            )
            diagnostics = self._wait_for_relevant_published_diagnostics(
                uri=published_uri,
                after_generation=diagnostics_before_request,
                timeout=self._get_published_diagnostics_wait_timeout(True),
                allow_cached=True,
            )

            return self._create_diagnostics_result(
                diagnostics,
                relative_file_path=relative_file_path,
                published_uri=published_uri,
                diagnostics_before_request=diagnostics_before_request,
                start_line=start_line,
                end_line=end_line,
                min_severity=min_severity,
            )
