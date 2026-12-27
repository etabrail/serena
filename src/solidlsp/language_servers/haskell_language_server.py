"""
Provides Haskell specific instantiation of the LanguageServer class. Contains various configurations and settings specific to Haskell.
"""
# SPDX-License-Identifier: MIT

import logging
import os
import time

from overrides import override

from solidlsp.dependency_provider import LanguageServerDependencyProvider
from solidlsp.language_servers.system_command import LanguageServerDependencyProviderSystemCommand, SystemCommand
from solidlsp.ls import SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig
from solidlsp.settings import SolidLSPSettings
from solidlsp.workspace_configuration import WorkspaceConfiguration

log = logging.getLogger(__name__)


class HaskellLanguageServer(SolidLanguageServer):
    """
    Provides Haskell specific instantiation of the LanguageServer class. Contains various configurations and settings specific to Haskell.
    Uses Haskell Language Server (HLS) for LSP functionality.
    """

    HLS_WRAPPER = SystemCommand(
        product_name="Haskell Language Server",
        names=("haskell-language-server-wrapper",),
        fallback_paths=(
            "/opt/homebrew/bin/haskell-language-server-wrapper",
            "/usr/local/bin/haskell-language-server-wrapper",
            "~/.ghcup/bin/haskell-language-server-wrapper",
            "~/.cabal/bin/haskell-language-server-wrapper",
            "~/.local/bin/haskell-language-server-wrapper",
            "~/.local/share/stack/programs/*/*/bin/haskell-language-server-wrapper",
        ),
        installation_hint="Please install it via:\n"
        "  - GHCup: https://www.haskell.org/ghcup/\n"
        "  - Stack: stack install haskell-language-server\n"
        "  - Cabal: cabal install haskell-language-server\n"
        "  - Homebrew (macOS): brew install haskell-language-server",
    )

    _IGNORED_DIRNAMES = ("dist", "dist-newstyle", ".stack-work", ".cabal-sandbox")

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings):
        """
        Creates a HaskellLanguageServer instance. This class is not meant to be instantiated directly. Use LanguageServer.create() instead.
        """
        super().__init__(config, repository_root_path, "haskell", solidlsp_settings)

    def _find_project_directory(self) -> str:
        """
        :return: the subdirectory `haskell` if it contains a Stack/Cabal project and the repository's root directory otherwise
        """
        haskell_subdir = os.path.join(self.repository_root_path, "haskell")
        if any(os.path.exists(os.path.join(haskell_subdir, filename)) for filename in ("stack.yaml", "cabal.project")):
            log.info(f"Using Haskell project directory: {haskell_subdir}")
            return haskell_subdir
        return self.repository_root_path

    @override
    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return self.DependencyProvider(
            self._custom_settings,
            self._ls_resources_dir,
            self.HLS_WRAPPER,
            launch_args=["--lsp", "--cwd", self._find_project_directory()],
        )

    class DependencyProvider(LanguageServerDependencyProviderSystemCommand):
        @override
        def create_launch_command_env(self) -> dict[str, str]:
            # make the tools which were installed with GHCup available
            path = os.environ.get("PATH", "")
            ghcup_bin = os.path.expanduser("~/.ghcup/bin")
            return {"PATH": f"{ghcup_bin}{os.pathsep}{path}"} if ghcup_bin not in path else {}

    def _create_base_initialize_params(self) -> dict:
        """
        Returns the initialize params for the Haskell Language Server.
        """
        return {
            "capabilities": {
                "workspace": {
                    "applyEdit": True,
                    "workspaceEdit": {
                        "documentChanges": True,
                        "resourceOperations": ["create", "rename", "delete"],
                        "failureHandling": "textOnlyTransactional",
                        "normalizesLineEndings": True,
                        "changeAnnotationSupport": {"groupsOnLabel": True},
                    },
                    "configuration": True,
                    "didChangeWatchedFiles": {"dynamicRegistration": True, "relativePatternSupport": True},
                    "executeCommand": {"dynamicRegistration": True},
                },
                "textDocument": {
                    "publishDiagnostics": {
                        "relatedInformation": True,
                        "tagSupport": {"valueSet": [1, 2]},
                        "codeDescriptionSupport": True,
                        "dataSupport": True,
                    },
                    "definition": {"linkSupport": True},
                    "codeAction": {"honorsChangeAnnotations": False},
                    "rename": {"honorsChangeAnnotations": True},
                    "implementation": {"linkSupport": True},
                },
                "window": {"workDoneProgress": True},
            },
            "initializationOptions": {
                "haskell": {
                    "formattingProvider": "ormolu",
                    "checkProject": True,
                }
            },
            "trace": "verbose",
        }

    @override
    def _create_workspace_configuration(self) -> WorkspaceConfiguration:
        # corresponds to the settings in VS Code and to the initialization options
        return WorkspaceConfiguration(
            {
                "haskell": {
                    "formattingProvider": "ormolu",
                    "checkProject": True,
                    "plugin": {"importLens": {"codeActionsOn": False, "codeLensOn": False}, "hlint": {"codeActionsOn": False}},
                }
            }
        )

    @override
    def _complete_startup(self) -> None:
        # Give HLS time to index the project
        # HLS can be slow to index, especially on first run
        log.info("Waiting for HLS to index project...")
        time.sleep(5)
