"""
Provides Bash specific instantiation of the LanguageServer class using bash-language-server.
Contains various configurations and settings specific to Bash scripting.
"""
# SPDX-License-Identifier: MIT

import logging
import os
import threading

from overrides import override

from solidlsp.language_servers.npm import LanguageServerDependencyProviderNpm, NpmInstallation, NpmPackage
from solidlsp.language_servers.release import Release, ReleaseAsset
from solidlsp.ls import LanguageServerDependencyProvider, SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig
from solidlsp.ls_utils import PlatformId
from solidlsp.lsp_protocol_handler.lsp_types import InitializeResult
from solidlsp.settings import SolidLSPSettings

log = logging.getLogger(__name__)


# Version pinning convention (see eclipse_jdtls.py for the full spec):
#   INITIAL_* — frozen forever; legacy unversioned install dir is reserved for it.
#   DEFAULT_* — bumped on upgrades; goes into a versioned subdir.
INITIAL_BASH_LANGUAGE_SERVER_VERSION = "5.6.0"
DEFAULT_BASH_LANGUAGE_SERVER_VERSION = "5.6.0"


class BashLanguageServer(SolidLanguageServer):
    """
    Provides Bash specific instantiation of the LanguageServer class using bash-language-server.
    Contains various configurations and settings specific to Bash scripting.
    """

    # ShellCheck is downloaded directly from its GitHub releases, because the `shellcheck` npm wrapper downloads it lazily
    # on first invocation, which makes the first request depend on the network
    SHELLCHECK_RELEASE = Release(
        program_name="shellcheck",
        default_version="0.10.0",
        base_url="https://github.com/koalaman/shellcheck/releases/download/v{version}",
        assets={
            PlatformId.LINUX_x64: ReleaseAsset("shellcheck-v{version}.linux.x86_64.tar.xz", "shellcheck-v{version}/shellcheck"),
            PlatformId.LINUX_arm64: ReleaseAsset("shellcheck-v{version}.linux.aarch64.tar.xz", "shellcheck-v{version}/shellcheck"),
            PlatformId.OSX_x64: ReleaseAsset("shellcheck-v{version}.darwin.x86_64.tar.xz", "shellcheck-v{version}/shellcheck"),
            PlatformId.OSX_arm64: ReleaseAsset("shellcheck-v{version}.darwin.aarch64.tar.xz", "shellcheck-v{version}/shellcheck"),
            PlatformId.WIN_x64: ReleaseAsset("shellcheck-v{version}.zip", "shellcheck.exe"),
        },
        install_dir_name="shellcheck-{version}",
        legacy_version="0.10.0",
        legacy_install_dir_name="shellcheck",
        installation_hint="See https://github.com/koalaman/shellcheck for more details.",
    )

    _REQUIRED_SERVER_CAPABILITIES = ("completionProvider",)
    _EXPECTED_SERVER_CAPABILITIES = ("documentSymbolProvider",)

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings):
        """
        Creates a BashLanguageServer instance. This class is not meant to be instantiated directly.
        Use LanguageServer.create() instead.
        """
        super().__init__(
            config,
            repository_root_path,
            None,
            "bash",
            solidlsp_settings,
        )
        self.server_ready = threading.Event()

    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return self.DependencyProvider(self._custom_settings, self._ls_resources_dir)

    class DependencyProvider(LanguageServerDependencyProviderNpm):
        def __init__(self, custom_settings: SolidLSPSettings.CustomLSSettings, ls_resources_dir: str) -> None:
            version = custom_settings.get("bash_language_server_version", DEFAULT_BASH_LANGUAGE_SERVER_VERSION)
            # the unversioned directory is reserved for the initial version
            install_dirname = "bash-lsp" if version == INITIAL_BASH_LANGUAGE_SERVER_VERSION else f"bash-lsp-{version}"
            installation = NpmInstallation(
                os.path.join(ls_resources_dir, install_dirname),
                [NpmPackage("bash-language-server", version)],
                registry=custom_settings.get("npm_registry"),
            )
            super().__init__(custom_settings, ls_resources_dir, installation, "bash-language-server", launch_args=("start",))
            self._shellcheck_path: str | None = None
            """the path of the managed ShellCheck executable, if it is used"""

        @override
        def _get_or_install_core_dependency(self) -> str:
            executable_path = super()._get_or_install_core_dependency()
            release = BashLanguageServer.SHELLCHECK_RELEASE
            self._shellcheck_path = release.ensure_installed(self._installation.install_dir, release.default_version)
            return executable_path

        @override
        def create_launch_command_env(self) -> dict[str, str]:
            env = {"PATH": self._installation.bin_dir + os.pathsep + os.environ.get("PATH", "")}
            if self._shellcheck_path is not None:
                env["SHELLCHECK_PATH"] = self._shellcheck_path
            return env

    def _create_base_initialize_params(self) -> dict:
        """
        Returns the initialize params for the Bash Language Server.
        """
        initialize_params = {
            "locale": "en",
            "capabilities": {
                "textDocument": {
                    "synchronization": {"didSave": True, "dynamicRegistration": True},
                    "completion": {"dynamicRegistration": True, "completionItem": {"snippetSupport": True}},
                    "definition": {"dynamicRegistration": True},
                    "references": {"dynamicRegistration": True},
                    "documentSymbol": {
                        "dynamicRegistration": True,
                        "hierarchicalDocumentSymbolSupport": True,
                        "symbolKind": {"valueSet": list(range(1, 27))},
                    },
                    "hover": {"dynamicRegistration": True, "contentFormat": ["markdown", "plaintext"]},
                    "signatureHelp": {"dynamicRegistration": True},
                    "codeAction": {"dynamicRegistration": True},
                },
                "workspace": {
                    "workspaceFolders": True,
                    "didChangeConfiguration": {"dynamicRegistration": True},
                    "symbol": {"dynamicRegistration": True},
                },
            },
        }
        return initialize_params

    @override
    def _prepare_launch(self) -> None:
        def window_log_message(msg: dict) -> None:
            log.info(f"LSP: window/logMessage: {msg}")
            # Check for bash-language-server ready signals
            message_text = msg.get("message", "")
            if "Analyzing" in message_text or "analysis complete" in message_text.lower():
                log.info("Bash language server analysis signals detected")
                self.server_ready.set()

        self.server.on_notification("window/logMessage", window_log_message)

    @override
    def _process_initialize_response(self, init_response: InitializeResult) -> None:
        super()._process_initialize_response(init_response)

        # Enhanced capability checks for bash-language-server 5.6.0
        assert init_response["capabilities"]["textDocumentSync"] in [1, 2]  # Full or Incremental

    @override
    def _complete_startup(self) -> None:
        # Wait for server readiness with timeout
        log.info("Waiting for Bash language server to be ready...")
        if not self.server_ready.wait(timeout=3.0):
            # Fallback: assume server is ready after timeout
            # This is common. bash-language-server doesn't always send explicit ready signals. Log as info
            log.info("Timeout waiting for bash server ready signal, proceeding anyway")
            self.server_ready.set()
        else:
            log.info("Bash server initialization complete")
