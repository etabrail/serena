"""
Provides LaTeX specific instantiation of the LanguageServer class using texlab.
texlab is downloaded as a prebuilt binary from the latex-lsp/texlab GitHub releases.
"""
# SPDX-License-Identifier: MIT

import logging

from solidlsp.dependency_provider import LanguageServerDependencyProvider
from solidlsp.language_servers.release import LanguageServerDependencyProviderRelease, Release, ReleaseAsset
from solidlsp.ls import SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig
from solidlsp.ls_utils import PlatformId
from solidlsp.settings import SolidLSPSettings

log = logging.getLogger(__name__)


class TexlabLanguageServer(SolidLanguageServer):
    """
    Provides LaTeX specific instantiation of the LanguageServer class using texlab.

    Symbol navigation maps onto LaTeX structure: document symbols are the sectioning
    hierarchy, definitions/references cover labels and citations.
    """

    RELEASE = Release(
        program_name="texlab",
        default_version="5.25.1",
        base_url="https://github.com/latex-lsp/texlab/releases/download/v{version}",
        assets={
            PlatformId.LINUX_x64: ReleaseAsset("texlab-x86_64-linux.tar.gz", "texlab"),
            PlatformId.LINUX_arm64: ReleaseAsset("texlab-aarch64-linux.tar.gz", "texlab"),
            PlatformId.OSX_x64: ReleaseAsset("texlab-x86_64-macos.tar.gz", "texlab"),
            PlatformId.OSX_arm64: ReleaseAsset("texlab-aarch64-macos.tar.gz", "texlab"),
            PlatformId.WIN_x64: ReleaseAsset("texlab-x86_64-windows.zip", "texlab.exe"),
        },
        install_dir_name="texlab-{version}",
        installation_hint="See https://github.com/latex-lsp/texlab for more details.",
    )

    _REQUIRED_SERVER_CAPABILITIES = ("textDocumentSync", "documentSymbolProvider", "definitionProvider")
    _IGNORED_DIRNAMES = ("_minted", "_build", "build", "out", "auto")

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings):
        """
        Creates a TexlabLanguageServer instance. This class is not meant to be instantiated directly.
        Use LanguageServer.create() instead.
        """
        super().__init__(
            config,
            repository_root_path,
            None,
            "latex",
            solidlsp_settings,
        )

    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return LanguageServerDependencyProviderRelease(self._custom_settings, self._ls_resources_dir, self.RELEASE)

    def _create_base_initialize_params(self) -> dict:
        """Returns the initialize params for the texlab Language Server."""
        result = {
            "locale": "en",
            "capabilities": {
                "textDocument": {
                    "synchronization": {"didSave": True, "dynamicRegistration": True},
                    "completion": {"dynamicRegistration": True, "completionItem": {"snippetSupport": True}},
                    "hover": {"dynamicRegistration": True, "contentFormat": ["markdown", "plaintext"]},
                    "definition": {"dynamicRegistration": True},
                    "references": {"dynamicRegistration": True},
                    "documentSymbol": {
                        "dynamicRegistration": True,
                        "hierarchicalDocumentSymbolSupport": True,
                        "symbolKind": {"valueSet": list(range(1, 27))},
                    },
                    "rename": {"dynamicRegistration": True},
                },
                "workspace": {"workspaceFolders": True, "didChangeConfiguration": {"dynamicRegistration": True}},
            },
        }
        return result
