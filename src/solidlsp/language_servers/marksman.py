"""
Provides Markdown specific instantiation of the LanguageServer class using marksman.
Contains various configurations and settings specific to Markdown.
"""
# SPDX-License-Identifier: MIT

import logging
from collections.abc import Hashable

from overrides import override

from solidlsp.language_servers.release import LanguageServerDependencyProviderRelease, Release, ReleaseAsset
from solidlsp.ls import (
    DocumentSymbols,
    LanguageServerDependencyProvider,
    LSPFileBuffer,
    SolidLanguageServer,
)
from solidlsp.ls_config import LanguageServerConfig
from solidlsp.ls_types import SymbolKind, UnifiedSymbolInformation
from solidlsp.ls_utils import PlatformId
from solidlsp.settings import SolidLSPSettings

log = logging.getLogger(__name__)


class Marksman(SolidLanguageServer):
    """
    Provides Markdown specific instantiation of the LanguageServer class using marksman.

    You can pass the following entries in ``ls_specific_settings["markdown"]``:
        - marksman_version: Override the pinned Marksman release tag downloaded by
          Serena (default: the bundled Serena version).
    """

    RELEASE = Release(
        program_name="marksman",
        default_version="2024-12-18",
        base_url="https://github.com/artempyanykh/marksman/releases/download/{version}",
        assets={
            PlatformId.LINUX_x64: ReleaseAsset("marksman-linux-x64", "marksman"),
            PlatformId.LINUX_arm64: ReleaseAsset("marksman-linux-arm64", "marksman"),
            PlatformId.OSX_x64: ReleaseAsset("marksman-macos", "marksman"),
            PlatformId.OSX_arm64: ReleaseAsset("marksman-macos", "marksman"),
            PlatformId.WIN_x64: ReleaseAsset("marksman.exe", "marksman.exe"),
        },
        install_dir_name="marksman-{version}",
        legacy_version="2024-12-18",
        installation_hint="See https://github.com/artempyanykh/marksman for more details.",
    )

    _REQUIRED_SERVER_CAPABILITIES = ("textDocumentSync", "completionProvider", "definitionProvider")
    _IGNORED_DIRNAMES = ("node_modules", ".obsidian", ".vitepress", ".vuepress")

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings):
        """
        Creates a Marksman instance. This class is not meant to be instantiated directly.
        Use LanguageServer.create() instead.
        """
        super().__init__(
            config,
            repository_root_path,
            None,
            "markdown",
            solidlsp_settings,
        )

    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return LanguageServerDependencyProviderRelease(
            self._custom_settings, self._ls_resources_dir, self.RELEASE, version_setting_key="marksman_version", launch_args=("server",)
        )

    def _document_symbols_cache_fingerprint(self) -> Hashable | None:
        request_document_symbols_override_version = 1
        return request_document_symbols_override_version

    @override
    def _build_document_symbols_from_raw_symbols(self, relative_file_path: str, file_buffer: LSPFileBuffer) -> DocumentSymbols:
        # Override to remap Marksman's heading symbol kinds from String to Namespace.
        #
        # Marksman LSP returns all markdown headings (h1-h6) with SymbolKind.String (15).
        # This is problematic because String (15) >= Variable (13), so headings are
        # classified as "low-level" and filtered out of symbol overviews.
        # Remapping to Namespace (3) fixes this and is semantically appropriate
        # (headings are named sections containing other content).

        document_symbols = super()._build_document_symbols_from_raw_symbols(relative_file_path, file_buffer=file_buffer)

        # NOTE: When changing this method, also update the cache fingerprint method above

        def remap_heading_kinds(symbol: UnifiedSymbolInformation) -> None:
            if symbol["kind"] == SymbolKind.String:
                symbol["kind"] = SymbolKind.Namespace
            for child in symbol.get("children", []):
                remap_heading_kinds(child)

        for sym in document_symbols.root_symbols:
            remap_heading_kinds(sym)

        return document_symbols

    def _create_base_initialize_params(self) -> dict:
        """
        Returns the initialize params for the Marksman Language Server.
        """
        initialize_params: dict = {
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
