"""
Provides Gleam specific instantiation of the LanguageServer class.

The Gleam language server is bundled with the Gleam compiler and is started via
``gleam lsp``. No separate language-server package is required beyond the Gleam
compiler itself (https://gleam.run).
"""
# SPDX-License-Identifier: MIT

import logging
import shutil
import subprocess

from overrides import override

from solidlsp.ls import (
    LanguageServerDependencyProvider,
    LanguageServerDependencyProviderSinglePath,
    SolidLanguageServer,
)
from solidlsp.ls_config import LanguageServerConfig
from solidlsp.settings import SolidLSPSettings

log = logging.getLogger(__name__)

# Gleam LSP reports the download of a project's dependencies as work-done progress. Once dependencies
# are resolved, symbol, reference, hover and diagnostics queries are served synchronously — no further
# compile-wait or per-request retry is needed (this was verified against gleam 1.17 on Windows:
# cross-file references return immediately once the download has ended).
_DEPENDENCY_DOWNLOAD_START_GRACE = 10
"""the time, in seconds, within which the server begins to download dependencies if any are missing"""
_DEPENDENCY_DOWNLOAD_TIMEOUT = 180
"""the maximum time, in seconds, to wait for the dependencies to be downloaded"""


class GleamLanguageServer(SolidLanguageServer):
    """
    Provides Gleam specific instantiation of the LanguageServer class.

    Uses the language server bundled with the Gleam compiler (``gleam lsp``).
    Requires the ``gleam`` binary to be installed and available on PATH; see
    https://gleam.run/getting-started/installing/ for installation instructions.

    The Gleam compiler is a self-contained Rust binary — neither Erlang/OTP nor
    a separate LSP package is required for symbol, reference, hover, definition,
    or diagnostics queries. (Full project compilation to BEAM bytecode does
    require Erlang, but the LSP's analysis path does not.)
    """

    # Gleam writes compiled output and downloaded dependencies under build/.
    _IGNORED_DIRNAMES = ("build",)

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings):
        super().__init__(config, repository_root_path, None, "gleam", solidlsp_settings)

    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return self.DependencyProvider(self._custom_settings, self._ls_resources_dir)

    class DependencyProvider(LanguageServerDependencyProviderSinglePath):
        def _get_or_install_core_dependency(self) -> str:
            """
            Discover the Gleam compiler executable on PATH.

            :return: path to the ``gleam`` binary
            :raises FileNotFoundError: if ``gleam`` is neither on PATH nor provided via ``ls_path``
            """
            gleam_binary = shutil.which("gleam")
            if gleam_binary is None:
                raise FileNotFoundError(
                    "Gleam is not installed or not in PATH.\n"
                    "Please install the Gleam compiler from https://gleam.run/getting-started/installing/\n"
                    "and ensure the 'gleam' binary is available on your PATH.\n"
                    "The Gleam language server is bundled with the compiler and is started via `gleam lsp`."
                )
            return gleam_binary

        def _create_launch_command(self, core_path: str) -> list[str]:
            # `gleam lsp` runs the language server over stdio.
            return [core_path, "lsp"]

    @override
    def _supports_pull_diagnostics(self) -> bool:
        # `gleam lsp` does not implement `textDocument/diagnostic` (LSP 3.17 pull diagnostics) and
        # advertises no `diagnosticProvider` capability. Sending a pull request would hang (the server
        # neither responds nor errors), so opt out and rely on `textDocument/publishDiagnostics` (push),
        # which the base class stores via `_observe_server_notification`.
        return False

    def _create_base_initialize_params(self) -> dict:
        """
        Return the language-specific initialize params for the Gleam language server.

        ``processId``, ``rootPath``, ``rootUri`` and ``workspaceFolders`` are populated by the
        default ``InitializeParamsBuilder`` and must not be set here.
        """
        return {
            "capabilities": {
                "textDocument": {"definition": {"linkSupport": True}},
                "workspace": {"configuration": True},
            },
        }

    def _download_dependencies(self) -> None:
        """Run ``gleam deps download`` so the stdlib is available before the LSP starts.

        Gleam LSP also fetches missing dependencies on start and reports progress via
        ``$/progress``; pre-fetching keeps the readiness wait short and avoids first-request
        races on slow CI runners.
        """
        gleam_path = shutil.which("gleam")
        if gleam_path is None:
            return  # _get_or_install_core_dependency will raise a clear error when the server starts
        try:
            result = subprocess.run(
                [gleam_path, "deps", "download"],
                cwd=self.repository_root_path,
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            if result.returncode != 0:
                log.warning("gleam deps download failed (exit %s): %s", result.returncode, result.stderr[:200])
            else:
                log.info("gleam deps download completed")
        except Exception as e:
            log.warning("Failed to run gleam deps download: %s", e)

    @override
    def _prepare_launch(self) -> None:
        self._progress.expect_work()

        # Pre-fetch dependencies so the LSP's own dependency-download phase is short.
        self._download_dependencies()

    @override
    def _complete_startup(self) -> None:
        self._progress.wait_until_idle(_DEPENDENCY_DOWNLOAD_TIMEOUT, start_grace=_DEPENDENCY_DOWNLOAD_START_GRACE)
