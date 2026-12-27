# SPDX-License-Identifier: MIT

import logging

from overrides import override

from solidlsp.dependency_provider import LanguageServerDependencyProvider
from solidlsp.language_servers.system_command import LanguageServerDependencyProviderSystemCommand, SystemCommand
from solidlsp.ls import SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig
from solidlsp.settings import SolidLSPSettings

log = logging.getLogger(__name__)


class RLanguageServer(SolidLanguageServer):
    """R Language Server implementation using the languageserver R package."""

    R = SystemCommand(
        product_name="R",
        names=("R",),
        check_args=("--version",),
        installation_hint="Please install R from https://www.r-project.org/ and make sure that it is in your PATH.",
    )
    LANGUAGESERVER_PACKAGE = SystemCommand(
        product_name="The R package `languageserver`",
        names=R.names,
        check_args=("--vanilla", "--quiet", "--slave", "-e", "if (!require('languageserver', quietly=TRUE)) quit(status=1)"),
        installation_hint="Please install it with: R -e \"install.packages('languageserver')\"",
    )

    _REQUIRED_SERVER_CAPABILITIES = ("textDocumentSync",)
    _IGNORED_DIRNAMES = (
        "renv",  # R environment management
        "packrat",  # Legacy R package management
        ".Rproj.user",  # RStudio project files
        "vignettes",  # Package vignettes (often large)
    )

    @override
    def _get_wait_time_for_cross_file_referencing(self) -> float:
        return 5.0  # R language server needs extra time for workspace indexing in CI environments

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings):
        super().__init__(config, repository_root_path, "r", solidlsp_settings)

    @override
    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        # Use --vanilla for minimal startup and --quiet to suppress all output except LSP
        # Set specific options to improve parsing stability
        launch_args = ["--vanilla", "--quiet", "--slave", "-e", "options(languageserver.debug_mode = FALSE); languageserver::run()"]
        return LanguageServerDependencyProviderSystemCommand(
            self._custom_settings, self._ls_resources_dir, self.LANGUAGESERVER_PACKAGE, launch_args=launch_args, prerequisites=[self.R]
        )
