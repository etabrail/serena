"""Regal Language Server implementation for Rego policy files."""
# SPDX-License-Identifier: MIT

import logging

from overrides import override

from solidlsp.dependency_provider import LanguageServerDependencyProvider
from solidlsp.language_servers.system_command import LanguageServerDependencyProviderSystemCommand, SystemCommand
from solidlsp.ls import SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig
from solidlsp.settings import SolidLSPSettings

log = logging.getLogger(__name__)


class RegalLanguageServer(SolidLanguageServer):
    """
    Provides Rego specific instantiation of the LanguageServer class using Regal.

    Regal is the official linter and language server for Rego (Open Policy Agent's policy language).
    See: https://github.com/StyraInc/regal
    """

    REGAL = SystemCommand(
        product_name="Regal",
        names=("regal",),
        installation_hint="Please install it from https://github.com/StyraInc/regal or via your package manager.",
    )

    _REQUIRED_SERVER_CAPABILITIES = ("textDocumentSync",)
    _IGNORED_DIRNAMES = (".regal", ".opa")

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings):
        """
        Creates a RegalLanguageServer instance.

        This class is not meant to be instantiated directly. Use LanguageServer.create() instead.

        :param config: Language server configuration
        :param repository_root_path: Path to the repository root
        :param solidlsp_settings: Settings for solidlsp
        """
        super().__init__(config, repository_root_path, "rego", solidlsp_settings)

    @override
    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return LanguageServerDependencyProviderSystemCommand(
            self._custom_settings, self._ls_resources_dir, self.REGAL, launch_args=["language-server"]
        )
