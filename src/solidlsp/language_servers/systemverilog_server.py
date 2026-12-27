"""
SystemVerilog language server using verible-verilog-ls.
"""
# SPDX-License-Identifier: MIT

import logging

from solidlsp.language_servers.release import LanguageServerDependencyProviderRelease, Release, ReleaseAsset
from solidlsp.ls import LanguageServerDependencyProvider, SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig
from solidlsp.ls_utils import PlatformId
from solidlsp.settings import SolidLSPSettings

log = logging.getLogger(__name__)


class SystemVerilogLanguageServer(SolidLanguageServer):
    """
    SystemVerilog language server using verible-verilog-ls.
    Supports .sv, .svh, .v, .vh files.

    You can pass the following entries in ``ls_specific_settings["systemverilog"]``:
        - verible_version: Override the pinned Verible release version downloaded
          by Serena (default: the bundled Serena version).
    """

    RELEASE = Release(
        program_name="verible-verilog-ls",
        default_version="v0.0-4051-g9fdb4057",
        base_url="https://github.com/chipsalliance/verible/releases/download/{version}",
        assets={
            PlatformId.LINUX_x64: ReleaseAsset("verible-{version}-linux-static-x86_64.tar.gz", "verible-{version}/bin/verible-verilog-ls"),
            PlatformId.LINUX_arm64: ReleaseAsset("verible-{version}-linux-static-arm64.tar.gz", "verible-{version}/bin/verible-verilog-ls"),
            PlatformId.OSX_x64: ReleaseAsset("verible-{version}-macOS.tar.gz", "verible-{version}/bin/verible-verilog-ls"),
            PlatformId.OSX_arm64: ReleaseAsset("verible-{version}-macOS.tar.gz", "verible-{version}/bin/verible-verilog-ls"),
            PlatformId.WIN_x64: ReleaseAsset("verible-{version}-win64.zip", "verible-{version}/bin/verible-verilog-ls.exe"),
        },
        install_dir_name="verible-ls",
        installation_hint="It can be installed with `conda install -c conda-forge verible`, with `brew install verible` or from "
        "https://github.com/chipsalliance/verible/releases.",
    )

    _REQUIRED_SERVER_CAPABILITIES = ("textDocumentSync",)
    _EXPECTED_SERVER_CAPABILITIES = ("documentSymbolProvider", "definitionProvider")

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings) -> None:
        super().__init__(config, repository_root_path, None, "systemverilog", solidlsp_settings)

    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return LanguageServerDependencyProviderRelease(
            self._custom_settings,
            self._ls_resources_dir,
            self.RELEASE,
            version_setting_key="verible_version",
            system_command="verible-verilog-ls",
        )

    def _create_base_initialize_params(self) -> dict:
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
                    "references": {"dynamicRegistration": True},
                    "hover": {
                        "dynamicRegistration": True,
                        "contentFormat": ["markdown", "plaintext"],
                    },
                    "documentSymbol": {
                        "dynamicRegistration": True,
                        "hierarchicalDocumentSymbolSupport": True,
                        "symbolKind": {"valueSet": list(range(1, 27))},
                    },
                    "codeAction": {"dynamicRegistration": True},
                    "formatting": {"dynamicRegistration": True},
                    "documentHighlight": {"dynamicRegistration": True},
                    "publishDiagnostics": {"relatedInformation": True},
                },
                "workspace": {
                    "workspaceFolders": True,
                    "didChangeConfiguration": {"dynamicRegistration": True},
                },
            },
        }
        return initialize_params
