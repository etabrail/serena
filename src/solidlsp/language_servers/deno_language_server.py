"""
Provides Deno-specific instantiation of the LanguageServer class, using the
language server built into the Deno CLI (``deno lsp``).
"""
# SPDX-License-Identifier: MIT

import logging

from overrides import override

from solidlsp.dependency_provider import LanguageServerDependencyProvider
from solidlsp.language_servers.system_command import LanguageServerDependencyProviderSystemCommand, SystemCommand
from solidlsp.ls import SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig
from solidlsp.settings import SolidLSPSettings
from solidlsp.workspace_configuration import WorkspaceConfiguration

log = logging.getLogger(__name__)


class DenoLanguageServer(SolidLanguageServer):
    """
    Deno instantiation of the LanguageServer class, backed by ``deno lsp``.

    Serves TypeScript/JavaScript in Deno projects. Unlike the plain
    typescript-language-server, ``deno lsp`` understands Deno-specific module
    resolution (``npm:`` / ``jsr:`` / ``https:`` imports) and the ``Deno.*``
    global namespace.

    This server overlaps the TypeScript server on file extensions and is therefore
    marked experimental: it is not auto-detected and must be selected explicitly via
    ``languages: [deno]`` in ``project.yml``.
    """

    DENO = SystemCommand(
        product_name="Deno",
        names=("deno",),
        installation_hint="Please install Deno (https://docs.deno.com/runtime/getting_started/installation/), "
        "which bundles the language server, and make sure that it is in your PATH.",
    )

    _REQUIRED_SERVER_CAPABILITIES = ("textDocumentSync", "definitionProvider", "documentSymbolProvider", "referencesProvider")
    # node_modules appears in Deno projects using npm compatibility; vendor/ holds
    # vendored remote dependencies. Neither should be indexed as project sources.
    _IGNORED_DIRNAMES = ("node_modules", "vendor", "dist", "build")

    @classmethod
    def supports_implementation_request(cls) -> bool:
        return True

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings):
        super().__init__(
            config,
            repository_root_path,
            "typescript",
            solidlsp_settings,
        )

    @override
    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return LanguageServerDependencyProviderSystemCommand(self._custom_settings, self._ls_resources_dir, self.DENO, launch_args=["lsp"])

    def _get_language_id_for_file(self, relative_file_path: str) -> str:
        # deno lsp relies on the correct languageId; .tsx/.jsx in particular must not
        # be sent as plain "typescript" or symbol ranges get truncated at JSX expressions.
        if relative_file_path.endswith(".tsx"):
            return "typescriptreact"
        if relative_file_path.endswith(".jsx"):
            return "javascriptreact"
        if relative_file_path.endswith((".js", ".mjs", ".cjs")):
            return "javascript"
        return "typescript"

    def _create_base_initialize_params(self) -> dict:
        return {
            "capabilities": {
                "textDocument": {"publishDiagnostics": {"relatedInformation": True}},
                "workspace": {"configuration": True},
            },
            # deno lsp reads its settings from initializationOptions; enabling the server
            # and the linter mirrors the defaults of the official VS Code Deno extension.
            "initializationOptions": {
                "enable": True,
                "lint": True,
                "unstable": False,
            },
        }

    @override
    def _create_workspace_configuration(self) -> WorkspaceConfiguration:
        # empty sections let the server proceed with its defaults
        return WorkspaceConfiguration({"deno": {}, "javascript": {}, "typescript": {}})

    @override
    def _prepare_launch(self) -> None:
        def do_nothing(params: dict) -> None:
            return

        # Deno-specific notifications emitted after config discovery; no action needed.
        self.server.on_notification("deno/didRefreshDenoConfigurationTree", do_nothing)
        self.server.on_notification("deno/didChangeDenoConfiguration", do_nothing)
