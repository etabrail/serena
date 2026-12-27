# SPDX-License-Identifier: MIT

import logging
import subprocess

from overrides import override

from solidlsp.dependency_provider import LanguageServerDependencyProvider
from solidlsp.language_servers.system_command import LanguageServerDependencyProviderSystemCommand, SystemCommand
from solidlsp.ls import SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig
from solidlsp.lsp_protocol_handler.lsp_types import DiagnosticTag
from solidlsp.settings import SolidLSPSettings
from solidlsp.util.subprocess_util import subprocess_run

log = logging.getLogger(__name__)


class JuliaLanguageServer(SolidLanguageServer):
    """
    Language server implementation for Julia using LanguageServer.jl.
    """

    JULIA = SystemCommand(
        product_name="Julia",
        names=("julia",),
        fallback_paths=("~/.juliaup/bin/julia", "~/.julia/bin/julia", "/usr/local/bin/julia", "/usr/bin/julia"),
        installation_hint="Please install Julia from https://julialang.org/downloads/ and make sure that it is in your PATH.",
    )

    _REQUIRED_SERVER_CAPABILITIES = ("definitionProvider", "referencesProvider", "documentSymbolProvider")
    _IGNORED_DIRNAMES = (".julia", "build", "dist")

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings):
        super().__init__(config, repository_root_path, "julia", solidlsp_settings)

    @override
    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return self.DependencyProvider(
            self._custom_settings,
            self._ls_resources_dir,
            self.JULIA,
            launch_args=[
                "--startup-file=no",
                "--history-file=no",
                "-e",
                "using LanguageServer; runserver()",
                self.repository_root_path,
            ],
        )

    class DependencyProvider(LanguageServerDependencyProviderSystemCommand):
        @override
        def _get_or_install_core_dependency(self) -> str:
            julia_path = super()._get_or_install_core_dependency()
            if not self._is_language_server_installed(julia_path):
                self._install_language_server(julia_path)
            return julia_path

        @staticmethod
        def _is_language_server_installed(julia_path: str) -> bool:
            try:
                result = subprocess_run([julia_path, "-e", "using LanguageServer"], check=False, capture_output=True, text=True, timeout=10)
                return result.returncode == 0
            except subprocess.TimeoutExpired:
                return False

        @staticmethod
        def _install_language_server(julia_path: str) -> None:
            """Install LanguageServer.jl package."""
            log.info("LanguageServer.jl not found. Installing... (this may take a minute)")

            install_cmd = [julia_path, "-e", 'using Pkg; Pkg.add("LanguageServer")']

            try:
                result = subprocess_run(install_cmd, check=False, capture_output=True, text=True, timeout=300)  # 5 minutes for installation

                if result.returncode == 0:
                    log.info("LanguageServer.jl installed successfully!")
                else:
                    raise RuntimeError(f"Failed to install LanguageServer.jl: {result.stderr}")
            except subprocess.TimeoutExpired:
                raise RuntimeError(
                    "LanguageServer.jl installation timed out. Please install manually: julia -e 'using Pkg; Pkg.add(\"LanguageServer\")'"
                )

    @override
    def _supports_pull_diagnostics(self) -> bool:
        # LanguageServer.jl raises an unhandled error on textDocument/diagnostic which crashes
        # the server process. Force the published-diagnostics path instead.
        return False

    @override
    def _get_published_diagnostics_wait_timeout(self, pull_diagnostics_failed: bool) -> float:
        # LanguageServer.jl needs significant warm-up after init before it emits the first
        # publishDiagnostics: workspace/configuration round-trip + initial linter pass typically
        # land 13-15s after the file is opened in a cold LS. Module-scoped fixtures usually have
        # the cache pre-populated and return immediately, so this ceiling only kicks in for cold
        # runs (standalone test invocations, CI cold start).
        return 30.0

    def _create_base_initialize_params(self) -> dict:
        """
        Returns the initialize params for the Julia Language Server.
        """
        return {
            "capabilities": {
                # workspace.configuration MUST be true: LanguageServer.jl pulls all julia.lint.*
                # settings via workspace/configuration after initialize. Without it, the server
                # skips that codepath and runlinter stays disabled, so no diagnostics ever arrive.
                "workspace": {"configuration": True},
                "textDocument": {
                    "publishDiagnostics": {
                        "relatedInformation": True,
                        "tagSupport": {"valueSet": [DiagnosticTag.Unnecessary, DiagnosticTag.Deprecated]},
                        "codeDescriptionSupport": True,
                        "dataSupport": True,
                    },
                },
            },
        }

    @override
    def _complete_startup(self) -> None:
        # nudge the server to pull config: LanguageServer.jl only invokes request_julia_config
        # from its workspace/didChangeConfiguration handler, so without this notification the
        # server never asks us for julia.lint.run and runlinter stays disabled (no diagnostics).
        # It then applies its defaults, which include the linter, since we do not define any settings.
        self._send_workspace_configuration()
