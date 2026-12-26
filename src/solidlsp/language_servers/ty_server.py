"""
Python language server integration using Astral's ``ty``.

You can pass the following entries in ``ls_specific_settings["python_ty"]``:
    - ls_path: Override the executable used to start ``ty``.
    - ty_version: Override the pinned ``ty`` version used with ``uvx`` / ``uv x``
      (default: the bundled Serena version).
"""
# SPDX-License-Identifier: MIT

import logging

from typing_extensions import override

from solidlsp.ls import LanguageServerDependencyProvider, LanguageServerDependencyProviderUvx, SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig
from solidlsp.settings import SolidLSPSettings

log = logging.getLogger(__name__)

TY_VERSION = "0.0.25"


class TyLanguageServer(SolidLanguageServer):
    """
    Provides Python specific instantiation of the LanguageServer class using ``ty``.
    """

    _REQUIRED_SERVER_CAPABILITIES = ("textDocumentSync", "definitionProvider", "referencesProvider", "documentSymbolProvider")

    @classmethod
    def supports_type_hierarchy_request(cls) -> bool:
        return True

    @classmethod
    def supports_implementation_request(cls) -> bool:
        return True

    @override
    def supports_implementation_request_for_server(self) -> bool:
        """Check runtime ``implementationProvider`` so older ``ty`` versions report unsupported honestly."""
        if not self.server_started:
            return self.supports_implementation_request()
        advertised = self._capability_advertised("implementationProvider", "textDocument/implementation")
        if advertised is not None:
            return advertised
        return not bool(self.get_server_capabilities())

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings):
        """
        Creates a TyLanguageServer instance. This class is not meant to be instantiated directly.
        Use LanguageServer.create() instead.
        """
        super().__init__(
            config,
            repository_root_path,
            None,
            str(config.ls_id),
            solidlsp_settings,
        )

    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return LanguageServerDependencyProviderUvx(
            self._custom_settings,
            self._ls_resources_dir,
            package="ty",
            entrypoint="ty",
            default_version=TY_VERSION,
            version_setting_key="ty_version",
            extra_args=("server",),
        )

    @override
    def is_ignored_dirname(self, dirname: str) -> bool:
        return super().is_ignored_dirname(dirname) or dirname in ["venv", "__pycache__"]

    @override
    def _get_language_id_for_file(self, relative_file_path: str) -> str:
        return "python"

    def _create_base_initialize_params(self) -> dict:
        """
        Returns the initialize params for the Ty language server.
        """
        initialize_params = {
            "capabilities": {
                "workspace": {
                    "workspaceEdit": {"documentChanges": True},
                    "didChangeConfiguration": {"dynamicRegistration": True},
                    "didChangeWatchedFiles": {"dynamicRegistration": True},
                    "symbol": {
                        "dynamicRegistration": True,
                        "symbolKind": {"valueSet": list(range(1, 27))},
                    },
                },
                "textDocument": {
                    "synchronization": {
                        "dynamicRegistration": True,
                        "willSave": True,
                        "willSaveWaitUntil": True,
                        "didSave": True,
                    },
                    "hover": {"dynamicRegistration": True, "contentFormat": ["markdown", "plaintext"]},
                    "definition": {"dynamicRegistration": True, "linkSupport": True},
                    "references": {"dynamicRegistration": True},
                    "documentSymbol": {
                        "dynamicRegistration": True,
                        "symbolKind": {"valueSet": list(range(1, 27))},
                        "hierarchicalDocumentSymbolSupport": True,
                    },
                    "implementation": {"dynamicRegistration": True, "linkSupport": True},
                    "publishDiagnostics": {"relatedInformation": True},
                    "typeHierarchy": {"dynamicRegistration": True},
                },
            },
        }
        return initialize_params
