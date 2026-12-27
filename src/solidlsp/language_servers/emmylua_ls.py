"""
Provides an experimental Lua language server implementation using the Rust-based EmmyLua Analyzer (``emmylua_ls``).

The backend is deliberately separate from the default Lua Language Server so projects can
select it explicitly with ``language: lua_emmylua``.

You can pass the following entries in ``ls_specific_settings["lua_emmylua"]``:
    - ls_path: Use a custom ``emmylua_ls`` executable instead of the managed download.
    - emmylua_ls_version: Override the pinned EmmyLua Analyzer version downloaded by Serena
      (default: the bundled Serena version). Custom versions are not checksum-verified.
"""
# SPDX-License-Identifier: MIT

import logging
import re
from collections.abc import Hashable

from overrides import override

from solidlsp.dependency_provider import LanguageServerDependencyProvider
from solidlsp.language_servers.release import LanguageServerDependencyProviderRelease, Release, ReleaseAsset
from solidlsp.ls import RawDocumentSymbol, SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig
from solidlsp.ls_types import SymbolKind
from solidlsp.ls_utils import PlatformId
from solidlsp.settings import SolidLSPSettings

log = logging.getLogger(__name__)


class EmmyLuaLanguageServer(SolidLanguageServer):
    """
    Experimental Lua language server backend using the Rust-based EmmyLua Analyzer (``emmylua_ls``).

    It is independent of the default Lua backend (``LuaLanguageServer``) and is selected
    explicitly via ``language: lua_emmylua``.
    """

    RELEASE = Release(
        program_name="emmylua_ls",
        default_version="0.25.1",
        base_url="https://github.com/EmmyLuaLs/emmylua-analyzer-rust/releases/download/{version}",
        assets={
            PlatformId.LINUX_x64: ReleaseAsset("emmylua_ls-linux-x64-glibc.2.17.tar.gz", "emmylua_ls"),
            PlatformId.LINUX_arm64: ReleaseAsset("emmylua_ls-linux-aarch64-glibc.2.17.tar.gz", "emmylua_ls"),
            PlatformId.OSX_x64: ReleaseAsset("emmylua_ls-darwin-x64.tar.gz", "emmylua_ls"),
            PlatformId.OSX_arm64: ReleaseAsset("emmylua_ls-darwin-arm64.tar.gz", "emmylua_ls"),
            PlatformId.WIN_x64: ReleaseAsset("emmylua_ls-win32-x64.zip", "emmylua_ls.exe"),
            PlatformId.WIN_arm64: ReleaseAsset("emmylua_ls-win32-arm64.zip", "emmylua_ls.exe"),
        },
        install_dir_name="emmylua_ls-{version}-{platform}",
        installation_hint="See https://github.com/EmmyLuaLs/emmylua-analyzer-rust for more details.",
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

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings):
        super().__init__(config, repository_root_path, None, "lua", solidlsp_settings)

    @override
    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return LanguageServerDependencyProviderRelease(
            self._custom_settings, self._ls_resources_dir, self.RELEASE, version_setting_key="emmylua_ls_version"
        )

    @override
    def _document_symbols_cache_fingerprint(self) -> Hashable:
        normalize_symbol_name_version = 1
        return normalize_symbol_name_version

    @override
    def _normalize_symbol_name(self, symbol: RawDocumentSymbol, relative_file_path: str) -> str:
        """
        emmylua_ls reports module members with their qualifier (e.g. ``calculator.add`` or ``Animal:speak``).
        Serena expects the bare name, since the enclosing module/class is conveyed by the symbol hierarchy.
        """
        original_name = symbol["name"]

        if symbol.get("kind") not in (SymbolKind.Function, SymbolKind.Method):
            return original_name

        # strip any qualifier, e.g. "calculator.add", "Animal:speak" or "utils.Logger:new"
        return re.split(r"[.:]", original_name)[-1] or original_name

    def _create_base_initialize_params(self) -> dict:
        """Returns the server-specific initialize params for emmylua_ls."""
        return {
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
                    "hover": {
                        "dynamicRegistration": True,
                        "contentFormat": ["markdown", "plaintext"],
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
            "initializationOptions": {},
        }
