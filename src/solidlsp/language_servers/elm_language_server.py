"""
Provides Elm specific instantiation of the LanguageServer class. Contains various configurations and settings specific to Elm.
"""
# SPDX-License-Identifier: MIT

import logging
import os
import shutil
import threading

from overrides import override

from solidlsp.ls import DocumentDiagnosticsResult, LanguageServerDependencyProvider, SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig
from solidlsp.settings import SolidLSPSettings

from .npm import LanguageServerDependencyProviderNpm, NpmInstallation, NpmPackage

log = logging.getLogger(__name__)

# Version pinning convention (see eclipse_jdtls.py for the full spec):
#   INITIAL_* — frozen forever; legacy unversioned install dir is reserved for it.
#   DEFAULT_* — bumped on upgrades; goes into a versioned subdir.
INITIAL_ELM_LANGUAGE_SERVER_VERSION = "2.8.0"
DEFAULT_ELM_LANGUAGE_SERVER_VERSION = "2.8.0"
INITIAL_ELM_COMPILER_VERSION = "0.19.1-6"
DEFAULT_ELM_COMPILER_VERSION = "0.19.1-6"


class ElmLanguageServer(SolidLanguageServer):
    """
    Provides Elm specific instantiation of the LanguageServer class. Contains various configurations and settings specific to Elm.
    """

    _REQUIRED_SERVER_CAPABILITIES = (
        "textDocumentSync",
        "completionProvider",
        "definitionProvider",
        "referencesProvider",
        "documentSymbolProvider",
    )
    _IGNORED_DIRNAMES = ("elm-stuff", "node_modules", "dist", "build")

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings):
        """
        Creates an ElmLanguageServer instance. This class is not meant to be instantiated directly. Use LanguageServer.create() instead.
        """
        super().__init__(
            config,
            repository_root_path,
            None,
            "elm",
            solidlsp_settings,
        )
        self._workspace_ready = threading.Event()

    @override
    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return self.DependencyProvider(self._custom_settings, self._ls_resources_dir, self.repository_root_path)

    class DependencyProvider(LanguageServerDependencyProviderNpm):
        def __init__(self, custom_settings: SolidLSPSettings.CustomLSSettings, ls_resources_dir: str, repository_root_path: str) -> None:
            version = custom_settings.get("elm_language_server_version", DEFAULT_ELM_LANGUAGE_SERVER_VERSION)
            compiler_version = custom_settings.get("elm_compiler_version", DEFAULT_ELM_COMPILER_VERSION)
            # the unversioned directory is reserved for the initial versions
            is_initial = version == INITIAL_ELM_LANGUAGE_SERVER_VERSION and compiler_version == INITIAL_ELM_COMPILER_VERSION
            installation = NpmInstallation(
                os.path.join(ls_resources_dir, "elm-lsp" if is_initial else f"elm-lsp-{version}-{compiler_version}"),
                [NpmPackage("@elm-tooling/elm-language-server", version), NpmPackage("elm", compiler_version)],
                registry=custom_settings.get("npm_registry"),
            )
            super().__init__(
                custom_settings,
                ls_resources_dir,
                installation,
                "elm-language-server",
                further_command_names=["elm"] if shutil.which("elm") is None else [],
            )
            self._repository_root_path = repository_root_path

        @staticmethod
        def _find_system_language_server() -> str | None:
            """
            :return: the path of the language server which is installed on the system, or None if either the server or
                the Elm compiler, which it runs, is not installed
            """
            ls_path = shutil.which("elm-language-server")
            return ls_path if shutil.which("elm") is not None else None

        @override
        def _get_or_install_core_dependency(self) -> str:
            system_ls_path = self._find_system_language_server()
            if system_ls_path is not None:
                log.info(f"Found system-installed elm-language-server at {system_ls_path}")
                return system_ls_path
            return super()._get_or_install_core_dependency()

        @override
        def create_launch_command_env(self) -> dict[str, str]:
            # make the managed Elm compiler available to the managed language server
            path = os.environ.get("PATH", "")
            if self._find_system_language_server() is None:
                path = self._installation.bin_dir + os.pathsep + path
            env = {"PATH": path}

            # resolve a relative ELM_HOME based on the repository root
            elm_home = os.environ.get("ELM_HOME")
            if elm_home:
                env["ELM_HOME"] = os.path.abspath(os.path.join(self._repository_root_path, elm_home))
                log.info(f"Using ELM_HOME: {env['ELM_HOME']}")
            return env

    def _create_base_initialize_params(self) -> dict:
        """
        Returns the initialize params for the Elm Language Server.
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
                    "codeAction": {"dynamicRegistration": True},
                    "rename": {"dynamicRegistration": True},
                    "publishDiagnostics": {"relatedInformation": True},
                },
                "workspace": {
                    "workspaceFolders": True,
                    "didChangeConfiguration": {"dynamicRegistration": True},
                    "symbol": {"dynamicRegistration": True},
                },
            },
            "initializationOptions": {
                "elmPath": shutil.which("elm") or "elm",
                "elmFormatPath": shutil.which("elm-format") or "elm-format",
                "elmTestPath": shutil.which("elm-test") or "elm-test",
                "skipInstallPackageConfirmation": True,
                "onlyUpdateDiagnosticsOnSave": False,
            },
        }
        return initialize_params

    @override
    def _prepare_launch(self) -> None:
        self._workspace_ready.clear()

        def on_diagnostics(params: dict) -> None:
            # Receiving diagnostics indicates the workspace has been scanned
            log.info("LSP: Received diagnostics notification, workspace is ready")
            self._workspace_ready.set()

        self.server.on_notification("textDocument/publishDiagnostics", on_diagnostics)

    @override
    def _complete_startup(self) -> None:
        # Wait for workspace to be scanned (indicated by receiving diagnostics)
        if self._workspace_ready.wait(timeout=30.0):
            log.info("Elm server workspace scan completed")
        else:
            log.warning("Timeout waiting for Elm workspace scan, proceeding anyway")

    @override
    def _get_wait_time_for_cross_file_referencing(self) -> float:
        return 1.0

    @override
    def _supports_pull_diagnostics(self) -> bool:
        return False

    @override
    def _get_published_diagnostics_wait_timeout(self, pull_diagnostics_failed: bool) -> float:
        del pull_diagnostics_failed
        return 10.0

    @override
    def request_text_document_diagnostics_with_status(
        self,
        relative_file_path: str,
        start_line: int = 0,
        end_line: int = -1,
        min_severity: int = 4,
    ) -> DocumentDiagnosticsResult:
        uri = self._validate_text_document_diagnostics_request(relative_file_path, start_line, end_line, min_severity)
        diagnostics_before_request = self._get_published_diagnostics_generation(uri)

        with self.open_file(relative_file_path):
            diagnostics = self._wait_for_relevant_published_diagnostics(
                uri=uri,
                after_generation=diagnostics_before_request,
                timeout=10.0,
                allow_cached=True,
            )

            return self._create_diagnostics_result(
                diagnostics,
                relative_file_path=relative_file_path,
                published_uri=uri,
                diagnostics_before_request=diagnostics_before_request,
                start_line=start_line,
                end_line=end_line,
                min_severity=min_severity,
            )
