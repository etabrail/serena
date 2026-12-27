"""
Provides Crystal specific instantiation of the LanguageServer class using Crystalline.
"""
# SPDX-License-Identifier: MIT

import logging
import time

from overrides import override

from solidlsp.dependency_provider import LanguageServerDependencyProvider
from solidlsp.language_servers.system_command import LanguageServerDependencyProviderSystemCommand, SystemCommand
from solidlsp.ls import SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig
from solidlsp.settings import SolidLSPSettings

log = logging.getLogger(__name__)

# Minimum time (seconds) to wait after initialization before sending
# definition requests. Crystalline needs to compile the project before
# it can resolve definitions.
_MIN_COMPILATION_DELAY = 10


class CrystalLanguageServer(SolidLanguageServer):
    """
    Provides Crystal specific instantiation of the LanguageServer class using Crystalline.

    Crystalline is a language server for the Crystal programming language,
    implementing the Language Server Protocol. It must be installed separately;
    see https://github.com/elbywan/crystalline for installation instructions.

    Known limitations of Crystalline:

    * Only the first ``textDocument/definition`` request per session returns results.
      Subsequent requests return empty. This is a Crystalline issue, not a Serena issue.
    * ``textDocument/references`` is not functional (documented as partial support).
    * Document symbols work reliably for all requests.
    """

    CRYSTALLINE = SystemCommand(
        product_name="Crystalline (Crystal language server)",
        names=("crystalline",),
        installation_hint="Please install it from https://github.com/elbywan/crystalline and make sure that it is in your PATH.",
    )

    _REQUIRED_SERVER_CAPABILITIES = ("textDocumentSync",)

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings):
        super().__init__(config, repository_root_path, "crystal", solidlsp_settings)
        self._initialization_timestamp: float | None = None

    @override
    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return LanguageServerDependencyProviderSystemCommand(self._custom_settings, self._ls_resources_dir, self.CRYSTALLINE)

    def _wait_for_compilation(self) -> None:
        """
        Wait for Crystalline to finish its initial compilation.

        Crystalline compiles the project on startup using the Crystal compiler.
        Definition requests will fail if sent before compilation completes.
        """
        if self._initialization_timestamp is None:
            return

        elapsed = time.time() - self._initialization_timestamp
        remaining_delay = max(0, _MIN_COMPILATION_DELAY - elapsed)
        if remaining_delay > 0:
            log.info(f"Waiting {remaining_delay:.1f}s for Crystalline to compile the project")
            time.sleep(remaining_delay)

    def _create_base_initialize_params(self) -> dict:
        """
        Return the initialize params for the Crystal language server.
        """
        return {
            "capabilities": {
                "textDocument": {"definition": {"linkSupport": True}},
                "workspace": {"configuration": True},
            },
        }

    @override
    def _complete_startup(self) -> None:
        # record initialization timestamp for compilation delay calculation
        self._initialization_timestamp = time.time()
