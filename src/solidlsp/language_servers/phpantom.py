"""
Provides PHP specific instantiation of the LanguageServer class using PHPantom.
"""
# SPDX-License-Identifier: MIT

import logging
from time import sleep

from overrides import override

from solidlsp import ls_types
from solidlsp.language_servers.release import LanguageServerDependencyProviderRelease, Release, ReleaseAsset
from solidlsp.ls import LanguageServerDependencyProvider, LSPFileBuffer
from solidlsp.ls_utils import PlatformId
from solidlsp.lsp_protocol_handler import lsp_types as protocol_lsp_types
from solidlsp.lsp_protocol_handler.lsp_types import Definition, DefinitionParams, InitializeResult, LocationLink

from .php_language_server import PhpLanguageServer

log = logging.getLogger(__name__)


class PHPantomServer(PhpLanguageServer):
    """
    Provides PHP specific instantiation of the LanguageServer class using PHPantom.

    PHPantom is an open-source PHP language server written in Rust.
    It is an experimental alternative to Intelephense, which remains the default PHP language server.

    You can pass the following entries in ls_specific_settings["php_phpantom"]:
        - ls_path: path to a pre-installed phpantom_lsp binary
        - phpantom_version: override the pinned PHPantom version downloaded by Serena
        - ignore_vendor: whether to ignore directories named "vendor" (default: true)
        - file_filter: list of additional file extensions (with leading dot) to treat as PHP
          sources, e.g. [".module", ".inc"]. Note that PHPantom's own workspace scan covers
          ``.php`` only and offers no setting to widen it (its configuration schema exposes
          ``indexing.strategy`` as the sole indexing knob), so symbols in the added extensions
          become referenceable once Serena's traversal has opened the respective files.
    """

    RELEASE = Release(
        program_name="phpantom_lsp",
        default_version="0.8.0",
        base_url="https://github.com/PHPantom-dev/phpantom_lsp/releases/download/{version}",
        assets={
            PlatformId.LINUX_x64: ReleaseAsset("phpantom_lsp-x86_64-unknown-linux-gnu.tar.gz", "phpantom_lsp"),
            PlatformId.LINUX_arm64: ReleaseAsset("phpantom_lsp-aarch64-unknown-linux-gnu.tar.gz", "phpantom_lsp"),
            PlatformId.OSX_x64: ReleaseAsset("phpantom_lsp-x86_64-apple-darwin.tar.gz", "phpantom_lsp"),
            PlatformId.OSX_arm64: ReleaseAsset("phpantom_lsp-aarch64-apple-darwin.tar.gz", "phpantom_lsp"),
            PlatformId.WIN_x64: ReleaseAsset("phpantom_lsp-x86_64-pc-windows-msvc.zip", "phpantom_lsp.exe"),
            PlatformId.WIN_arm64: ReleaseAsset("phpantom_lsp-aarch64-pc-windows-msvc.zip", "phpantom_lsp.exe"),
        },
        install_dir_name="phpantom-lsp-{version}",
        legacy_version="0.8.0",
        legacy_install_dir_name="phpantom-lsp",
        installation_hint="See https://github.com/PHPantom-dev/phpantom_lsp for more details.",
    )

    _REQUIRED_SERVER_CAPABILITIES = ("textDocumentSync", "completionProvider", "definitionProvider", "documentSymbolProvider")

    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return LanguageServerDependencyProviderRelease(
            self._custom_settings,
            self._ls_resources_dir,
            self.RELEASE,
            version_setting_key="phpantom_version",
            launch_args=("--stdio",),
            system_command="phpantom_lsp",
        )

    def _create_base_initialize_params(self) -> dict:
        """
        Returns the initialization params for the PHPantom Language Server.
        """
        # declaring client capabilities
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
                    "hover": {"dynamicRegistration": True, "contentFormat": ["markdown", "plaintext"]},
                },
                "workspace": {
                    "applyEdit": True,
                    "workspaceEdit": {
                        "documentChanges": True,
                        "resourceOperations": ["create", "rename", "delete"],
                        "failureHandling": "textOnlyTransactional",
                        "normalizesLineEndings": True,
                        "changeAnnotationSupport": {"groupsOnLabel": True},
                    },
                    "workspaceFolders": True,
                    "didChangeConfiguration": {"dynamicRegistration": True},
                    "symbol": {"dynamicRegistration": True},
                },
            },
        }
        return initialize_params

    @override
    def _process_initialize_response(self, init_response: InitializeResult) -> None:
        super()._process_initialize_response(init_response)

        capabilities = init_response["capabilities"]
        assert capabilities.get("referencesProvider"), "PHPantom did not advertise references support"

    @override
    def _send_references_request(self, relative_file_path: str, line: int, column: int) -> list[protocol_lsp_types.Location] | None:
        # waiting for cross-file index updates
        sleep(1)
        return super()._send_references_request(relative_file_path, line, column)

    @override
    def _send_definition_request(self, definition_params: DefinitionParams) -> Definition | list[LocationLink] | None:
        # waiting for cross-file index updates
        sleep(1)
        return super()._send_definition_request(definition_params)

    @override
    def request_hover(
        self,
        relative_file_path: str,
        line: int,
        column: int,
        file_buffer: LSPFileBuffer | None = None,
    ) -> ls_types.Hover | None:
        # requesting direct hover info
        hover = super().request_hover(relative_file_path, line, column, file_buffer=file_buffer)
        if hover is not None:
            return hover

        # falling back to a usage-site hover
        references = self.request_references(relative_file_path, line, column)
        for reference in references:
            ref_relative_path = reference.get("relativePath")
            if ref_relative_path is None:
                continue
            start = reference["range"]["start"]
            if ref_relative_path == relative_file_path and start["line"] == line and start["character"] == column:
                continue
            usage_hover = super().request_hover(ref_relative_path, start["line"], start["character"])
            if usage_hover is not None:
                return usage_hover

        return None
