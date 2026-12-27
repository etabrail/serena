"""
Provides TOML specific instantiation of the LanguageServer class using Taplo.
Contains various configurations and settings specific to TOML files.

You can pass the following entries in ``ls_specific_settings["toml"]``:
    - taplo_version: Override the pinned Taplo version downloaded by Serena
      (default: the bundled Serena version).
"""
# SPDX-License-Identifier: MIT

import logging

from overrides import override

from solidlsp.language_servers.release import LanguageServerDependencyProviderRelease, Release, ReleaseAsset
from solidlsp.ls import LanguageServerDependencyProvider, SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig
from solidlsp.ls_utils import PlatformId
from solidlsp.settings import SolidLSPSettings

log = logging.getLogger(__name__)


class TaploServer(SolidLanguageServer):
    """
    Provides TOML specific instantiation of the LanguageServer class using Taplo.
    Taplo is a TOML toolkit with LSP support for validation, formatting, and schema support.
    """

    RELEASE = Release(
        program_name="taplo",
        default_version="0.10.0",
        base_url="https://github.com/tamasfe/taplo/releases/download/{version}",
        assets={
            PlatformId.LINUX_x64: ReleaseAsset("taplo-linux-x86_64.gz", "taplo"),
            PlatformId.LINUX_arm64: ReleaseAsset("taplo-linux-aarch64.gz", "taplo"),
            PlatformId.LINUX_arm: ReleaseAsset("taplo-linux-armv7.gz", "taplo"),
            PlatformId.LINUX_MUSL_x64: ReleaseAsset("taplo-linux-x86_64.gz", "taplo"),
            PlatformId.LINUX_MUSL_arm64: ReleaseAsset("taplo-linux-aarch64.gz", "taplo"),
            PlatformId.OSX_x64: ReleaseAsset("taplo-darwin-x86_64.gz", "taplo"),
            PlatformId.OSX_arm64: ReleaseAsset("taplo-darwin-aarch64.gz", "taplo"),
            PlatformId.WIN_x64: ReleaseAsset("taplo-windows-x86_64.zip", "taplo.exe"),
            PlatformId.WIN_x86: ReleaseAsset("taplo-windows-x86.zip", "taplo.exe"),
        },
        install_dir_name="taplo-{version}",
        legacy_version="0.10.0",
        legacy_install_dir_name="taplo",
        installation_hint="It can be installed with `cargo install taplo-cli --locked`.",
    )

    _EXPECTED_SERVER_CAPABILITIES = ("documentSymbolProvider",)
    _IGNORED_DIRNAMES = ("target", ".cargo", "node_modules")

    @staticmethod
    def _determine_log_level(line: str) -> int:
        """Classify Taplo stderr output to avoid false-positive errors."""
        line_lower = line.lower()

        # Known informational messages from Taplo
        if any(
            [
                "schema" in line_lower and "not found" in line_lower,
                "warning" in line_lower,
            ]
        ):
            return logging.DEBUG

        return SolidLanguageServer._determine_log_level(line)

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings):
        """
        Creates a TaploServer instance. This class is not meant to be instantiated directly.
        Use LanguageServer.create() instead.
        """
        super().__init__(
            config,
            repository_root_path,
            None,
            "toml",
            solidlsp_settings,
        )

    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return LanguageServerDependencyProviderRelease(
            self._custom_settings,
            self._ls_resources_dir,
            self.RELEASE,
            version_setting_key="taplo_version",
            launch_args=("lsp", "stdio"),
            system_command="taplo",
        )

    def _create_base_initialize_params(self) -> dict:
        """
        Returns the initialize params for the Taplo Language Server.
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
    def is_ignored_dirname(self, dirname: str) -> bool:
        # special case, one might want to analyze toml files in .vscode
        return super().is_ignored_dirname(dirname) and not self._matches_dirname(dirname, (".vscode",))
