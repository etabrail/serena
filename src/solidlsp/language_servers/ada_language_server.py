"""
Provides Ada / SPARK specific instantiation of the LanguageServer class using
AdaCore's Ada Language Server (ALS).

ALS handles both Ada and SPARK code transparently — SPARK is identified by
pragmas/aspects in source rather than file extension, so a single
``Language.ADA`` covers both.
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


class AdaLanguageServer(SolidLanguageServer):
    """
    Provides Ada / SPARK specific instantiation of the LanguageServer class
    using AdaCore's Ada Language Server.

    You can pass the following entries in ``ls_specific_settings["ada"]``:
        - ls_path: Absolute path to a pre-installed ``ada_language_server``
          executable. If set, Serena does not download ALS and uses this
          binary directly. Useful for users who already have ALS available
          via Alire (``alr install ada_language_server``), GNAT Studio, or
          the Ada VS Code extension.
        - als_version: Override the pinned ALS version downloaded by Serena
          (default: the bundled Serena version).
    """

    RELEASE = Release(
        program_name="ada_language_server",
        default_version="2026.2.202604091",
        base_url="https://github.com/AdaCore/ada_language_server/releases/download/{version}",
        assets={
            PlatformId.LINUX_x64: ReleaseAsset("als-{version}-linux-x64.tar.gz", "integration/vscode/ada/x64/linux/ada_language_server"),
            PlatformId.LINUX_arm64: ReleaseAsset(
                "als-{version}-linux-arm64.tar.gz", "integration/vscode/ada/arm64/linux/ada_language_server"
            ),
            PlatformId.OSX_x64: ReleaseAsset("als-{version}-darwin-x64.tar.gz", "integration/vscode/ada/x64/darwin/ada_language_server"),
            PlatformId.OSX_arm64: ReleaseAsset(
                "als-{version}-darwin-arm64.tar.gz", "integration/vscode/ada/arm64/darwin/ada_language_server"
            ),
            PlatformId.WIN_x64: ReleaseAsset("als-{version}-win32-x64.tar.gz", "integration/vscode/ada/x64/win32/ada_language_server.exe"),
        },
        install_dir_name="als-{version}",
        installation_hint="See https://github.com/AdaCore/ada_language_server for more details.",
    )

    _REQUIRED_SERVER_CAPABILITIES = ("textDocumentSync", "definitionProvider", "documentSymbolProvider", "referencesProvider")

    # GNAT default output directories — pruned during workspace traversal.
    _IGNORED_DIRNAMES = ("obj", "lib", ".obj", ".objects")

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings):
        """
        Creates an AdaLanguageServer instance. This class is not meant to be instantiated directly.
        Use LanguageServer.create() instead.
        """
        super().__init__(
            config,
            repository_root_path,
            None,
            "ada",
            solidlsp_settings,
        )

    @override
    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return LanguageServerDependencyProviderRelease(
            self._custom_settings, self._ls_resources_dir, self.RELEASE, version_setting_key="als_version"
        )

    def _create_base_initialize_params(self) -> dict:
        """Returns the initialization params for the Ada Language Server."""
        result = {
            "capabilities": {
                "workspace": {
                    "applyEdit": True,
                    "workspaceEdit": {"documentChanges": True},
                    "symbol": {"symbolKind": {"valueSet": list(range(1, 27))}},
                    "workspaceFolders": True,
                    "didChangeConfiguration": {"dynamicRegistration": True},
                },
                "textDocument": {
                    "synchronization": {"didSave": True, "dynamicRegistration": True},
                    "definition": {"dynamicRegistration": True, "linkSupport": True},
                    "references": {"dynamicRegistration": True},
                    "documentSymbol": {
                        "dynamicRegistration": True,
                        "hierarchicalDocumentSymbolSupport": True,
                        "symbolKind": {"valueSet": list(range(1, 27))},
                    },
                    "hover": {"dynamicRegistration": True, "contentFormat": ["markdown", "plaintext"]},
                    "publishDiagnostics": {"relatedInformation": True},
                },
                "general": {"positionEncodings": ["utf-16"]},
            },
            "initializationOptions": {},
            "trace": "off",
        }
        return result

    @override
    def _prepare_launch(self) -> None:
        def do_nothing(params: dict) -> None:
            return

        self.server.on_notification("window/showMessage", do_nothing)
