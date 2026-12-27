"""
Provides Lua specific instantiation of the LanguageServer class using lua-language-server.

You can pass the following entries in ``ls_specific_settings["lua"]``:
    - lua_language_server_version: Override the pinned lua-language-server version
      downloaded by Serena (default: the bundled Serena version).
"""
# SPDX-License-Identifier: MIT

import logging
import platform
from collections.abc import Hashable
from pathlib import Path

from overrides import override

from solidlsp.dependency_provider import LanguageServerDependencyProvider
from solidlsp.language_servers.release import LanguageServerDependencyProviderRelease, Release, ReleaseAsset
from solidlsp.ls import RawDocumentSymbol, SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig
from solidlsp.ls_types import SymbolKind
from solidlsp.ls_utils import PlatformId
from solidlsp.settings import SolidLSPSettings

log = logging.getLogger(__name__)


class LuaLanguageServer(SolidLanguageServer):
    """
    Provides Lua specific instantiation of the LanguageServer class using lua-language-server.
    """

    RELEASE = Release(
        program_name="lua-language-server",
        default_version="3.15.0",
        base_url="https://github.com/LuaLS/lua-language-server/releases/download/{version}",
        assets={
            PlatformId.LINUX_x64: ReleaseAsset("lua-language-server-{version}-linux-x64.tar.gz", "bin/lua-language-server"),
            PlatformId.LINUX_arm64: ReleaseAsset("lua-language-server-{version}-linux-arm64.tar.gz", "bin/lua-language-server"),
            PlatformId.LINUX_MUSL_x64: ReleaseAsset("lua-language-server-{version}-linux-x64.tar.gz", "bin/lua-language-server"),
            PlatformId.LINUX_MUSL_arm64: ReleaseAsset("lua-language-server-{version}-linux-arm64.tar.gz", "bin/lua-language-server"),
            PlatformId.OSX_x64: ReleaseAsset("lua-language-server-{version}-darwin-x64.tar.gz", "bin/lua-language-server"),
            PlatformId.OSX_arm64: ReleaseAsset("lua-language-server-{version}-darwin-arm64.tar.gz", "bin/lua-language-server"),
            PlatformId.WIN_x64: ReleaseAsset("lua-language-server-{version}-win32-x64.zip", "bin/lua-language-server.exe"),
        },
        install_dir_name="lua-{version}",
        legacy_version="3.15.0",
        legacy_install_dir_name="lua",
        installation_hint="See https://luals.github.io/#install for more details.",
    )

    _REQUIRED_SERVER_CAPABILITIES = ("textDocumentSync", "definitionProvider", "documentSymbolProvider", "referencesProvider")
    _IGNORED_DIRNAMES = (
        ".luarocks",  # package manager cache
        "lua_modules",  # local dependencies
        "node_modules",  # if the project has JavaScript components
        "build",
        "dist",
        ".cache",
    )

    class DependencyProvider(LanguageServerDependencyProviderRelease):
        def __init__(self, custom_settings: SolidLSPSettings.CustomLSSettings, ls_resources_dir: str) -> None:
            super().__init__(
                custom_settings,
                ls_resources_dir,
                LuaLanguageServer.RELEASE,
                version_setting_key="lua_language_server_version",
                system_command="lua-language-server",
            )

        def _find_system_executable(self) -> str | None:
            executable_in_path = super()._find_system_executable()
            if executable_in_path is not None:
                return executable_in_path

            # check common installation locations
            home = Path.home()
            common_paths = [
                home / ".local" / "bin" / "lua-language-server",
                Path("/usr/local/bin/lua-language-server"),
                Path("/opt/lua-language-server/bin/lua-language-server"),
            ]
            if platform.system() == "Windows":
                common_paths.append(home / "AppData" / "Local" / "lua-language-server" / "bin" / "lua-language-server.exe")
            return next((str(path) for path in common_paths if path.exists()), None)

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings):
        super().__init__(config, repository_root_path, None, "lua", solidlsp_settings)
        self.request_id = 0

    @override
    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return self.DependencyProvider(self._custom_settings, self._ls_resources_dir)

    @override
    def _document_symbols_cache_fingerprint(self) -> Hashable:
        normalize_symbol_name_version = 1
        return normalize_symbol_name_version

    @override
    def _normalize_symbol_name(self, symbol: RawDocumentSymbol, relative_file_path: str) -> str:
        original_name = symbol["name"]

        if symbol.get("kind") not in (SymbolKind.Function, SymbolKind.Method):
            return original_name

        if "." in original_name:
            return original_name.rsplit(".", 1)[-1]

        if ":" in original_name:
            return original_name.rsplit(":", 1)[-1]

        return original_name

    def _create_base_initialize_params(self) -> dict:
        """
        Returns the initialize params for the Lua Language Server.
        """
        initialize_params = {
            "locale": "en",
            "capabilities": {
                "textDocument": {
                    "synchronization": {"didSave": True, "dynamicRegistration": True},
                    "definition": {"dynamicRegistration": True},
                    "references": {"dynamicRegistration": True},
                    "documentSymbol": {
                        "dynamicRegistration": True,
                        "hierarchicalDocumentSymbolSupport": True,
                        "symbolKind": {"valueSet": list(range(1, 27))},
                    },
                    "completion": {
                        "dynamicRegistration": True,
                        "completionItem": {
                            "snippetSupport": True,
                            "commitCharactersSupport": True,
                            "documentationFormat": ["markdown", "plaintext"],
                            "deprecatedSupport": True,
                            "preselectSupport": True,
                        },
                    },
                    "hover": {
                        "dynamicRegistration": True,
                        "contentFormat": ["markdown", "plaintext"],
                    },
                    "signatureHelp": {
                        "dynamicRegistration": True,
                        "signatureInformation": {
                            "documentationFormat": ["markdown", "plaintext"],
                            "parameterInformation": {"labelOffsetSupport": True},
                        },
                    },
                },
                "workspace": {
                    "workspaceFolders": True,
                    "didChangeConfiguration": {"dynamicRegistration": True},
                    "configuration": True,
                    "symbol": {
                        "dynamicRegistration": True,
                        "symbolKind": {"valueSet": list(range(1, 27))},
                    },
                },
            },
            "initializationOptions": {
                # Lua Language Server specific options
                "runtime": {
                    "version": "Lua 5.4",
                    "path": ["?.lua", "?/init.lua"],
                },
                "diagnostics": {
                    "enable": True,
                    "globals": ["vim", "describe", "it", "before_each", "after_each"],  # Common globals
                },
                "workspace": {
                    "library": [],  # Can be extended with project-specific libraries
                    "checkThirdParty": False,
                    "userThirdParty": [],
                },
                "telemetry": {
                    "enable": False,
                },
                "completion": {
                    "enable": True,
                    "callSnippet": "Both",
                    "keywordSnippet": "Both",
                },
            },
        }
        return initialize_params
