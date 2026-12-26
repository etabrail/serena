"""
Provides JSON specific instantiation of the LanguageServer class using vscode-json-languageserver.
Contains various configurations and settings specific to JSON files.
"""
# SPDX-License-Identifier: MIT

import logging
import os

from overrides import override

from solidlsp.language_servers.npm import LanguageServerDependencyProviderNpm, NpmInstallation, NpmPackage
from solidlsp.ls import LanguageServerDependencyProvider, SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig
from solidlsp.settings import SolidLSPSettings

log = logging.getLogger(__name__)

# Version pinning convention (see eclipse_jdtls.py for the full spec):
#   INITIAL_* — frozen forever; legacy unversioned install dir is reserved for it.
#   DEFAULT_* — bumped on upgrades; goes into a versioned subdir.
INITIAL_JSON_LANGUAGE_SERVER_VERSION = "1.3.4"
DEFAULT_JSON_LANGUAGE_SERVER_VERSION = "1.3.4"


class JsonLanguageServer(SolidLanguageServer):
    """
    Provides JSON specific instantiation of the LanguageServer class using vscode-json-languageserver.
    Contains various configurations and settings specific to JSON files.

    Note: Cross-file references are not supported for JSON (the language server only provides
    document symbols and hover). JSON is useful for getting a structured overview of JSON files
    and navigating their contents.
    """

    _EXPECTED_SERVER_CAPABILITIES = ("documentSymbolProvider",)

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings):
        """
        Creates a JsonLanguageServer instance. This class is not meant to be instantiated directly.
        Use LanguageServer.create() instead.
        """
        super().__init__(
            config,
            repository_root_path,
            None,
            "json",
            solidlsp_settings,
        )

    @override
    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        version = self._custom_settings.get("json_language_server_version", DEFAULT_JSON_LANGUAGE_SERVER_VERSION)
        # the unversioned directory is reserved for the initial version
        install_dirname = "json-lsp" if version == INITIAL_JSON_LANGUAGE_SERVER_VERSION else f"json-lsp-{version}"
        installation = NpmInstallation(
            os.path.join(self._ls_resources_dir, install_dirname),
            [NpmPackage("vscode-json-languageserver", version)],
            registry=self._custom_settings.get("npm_registry"),
        )
        return LanguageServerDependencyProviderNpm(
            self._custom_settings, self._ls_resources_dir, installation, "vscode-json-languageserver"
        )

    def _create_base_initialize_params(self) -> dict:
        """
        Returns the initialize params for the JSON Language Server.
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
                },
                "workspace": {
                    "workspaceFolders": True,
                    "didChangeConfiguration": {"dynamicRegistration": True},
                },
            },
        }
        return initialize_params
