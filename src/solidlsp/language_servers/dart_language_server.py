# SPDX-License-Identifier: MIT

import logging
import threading
from collections.abc import Hashable

from overrides import override

from solidlsp.dependency_provider import LanguageServerDependencyProvider
from solidlsp.initialize_params import DefaultInitializeParamsBuilder, InitializeParamsBuilder
from solidlsp.language_servers.release import LanguageServerDependencyProviderRelease, Release, ReleaseAsset
from solidlsp.ls import RawDocumentSymbol, SolidLanguageServer
from solidlsp.ls_utils import PlatformId
from solidlsp.settings import SolidLSPSettings

from ..ls_config import LanguageServerConfig

log = logging.getLogger(__name__)


class DartLanguageServer(SolidLanguageServer):
    """
    Provides Dart specific instantiation of the LanguageServer class. Contains various configurations and settings specific to Dart.

    You can pass the following entries in ``ls_specific_settings["dart"]``:
        - dart_sdk_version: Override the pinned Dart SDK version downloaded by Serena
          (default: the bundled Serena version).
    """

    RELEASE = Release(
        program_name="dart",
        default_version="3.7.1",
        base_url="https://storage.googleapis.com/dart-archive/channels/stable/release/{version}/sdk",
        assets={
            PlatformId.LINUX_x64: ReleaseAsset("dartsdk-linux-x64-release.zip", "dart-sdk/bin/dart"),
            PlatformId.OSX_x64: ReleaseAsset("dartsdk-macos-x64-release.zip", "dart-sdk/bin/dart"),
            PlatformId.OSX_arm64: ReleaseAsset("dartsdk-macos-arm64-release.zip", "dart-sdk/bin/dart"),
            PlatformId.WIN_x64: ReleaseAsset("dartsdk-windows-x64-release.zip", "dart-sdk/bin/dart.exe"),
            PlatformId.WIN_arm64: ReleaseAsset("dartsdk-windows-arm64-release.zip", "dart-sdk/bin/dart.exe"),
        },
        install_dir_name="dart-sdk-{version}",
        legacy_version="3.7.1",
        allowed_hosts=("storage.googleapis.com",),
        installation_hint="See https://dart.dev/get-dart for more details.",
    )

    # Mirrors pyright_server.py / basedpyright_server.py: a bounded wait for the server's own
    # readiness signal, not an indefinite one, so a Dart analysis server that never reports
    # quiescence (or a protocol variant that stops sending these notifications) cannot hang startup.
    _TIMEOUT_FOR_INITIAL_ANALYSIS = 60.0

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings) -> None:
        """
        Creates a DartServer instance. This class is not meant to be instantiated directly. Use LanguageServer.create() instead.
        """
        super().__init__(config, repository_root_path, None, "dart", solidlsp_settings)
        # Set once the Dart analysis server reports it has finished its initial workspace scan,
        # via either notification it sends for this (see _start_server).
        self.analysis_complete = threading.Event()

    def _create_initialize_params_builder(self) -> InitializeParamsBuilder:
        # The Dart analysis server treats rootUri as an additional analysis root on top of
        # workspaceFolders, with no de-duplication, so on a monorepo root that is not a Dart
        # package the whole tree is analysed and the server burns CPU at idle (oraios/serena#2045).
        # Omit rootUri/rootPath and rely on workspaceFolders alone.
        return DefaultInitializeParamsBuilder(self, set_root_uri=False)

    @override
    def _document_symbols_cache_fingerprint(self) -> Hashable:
        normalize_symbol_name_version = 1
        return normalize_symbol_name_version

    @override
    def _normalize_symbol_name(self, symbol: RawDocumentSymbol, relative_file_path: str) -> str:
        return symbol["name"].rsplit(".", 1)[-1]

    @override
    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return LanguageServerDependencyProviderRelease(
            self._custom_settings,
            self._ls_resources_dir,
            self.RELEASE,
            version_setting_key="dart_sdk_version",
            launch_args=("language-server", "--client-id", "multilspy.dart", "--client-version", "1.2"),
        )

    def _create_base_initialize_params(self) -> dict:
        """
        Returns the initialize params for the Dart Language Server.
        """
        initialize_params = {
            "capabilities": {
                "textDocument": {
                    "documentSymbol": {
                        "hierarchicalDocumentSymbolSupport": True,
                    }
                }
            },
            "initializationOptions": {
                "onlyAnalyzeProjectsWithOpenFiles": False,
                "closingLabels": False,
                "outline": False,
                "flutterOutline": False,
                "allowOpenUri": False,
            },
            "trace": "verbose",
        }

        return initialize_params

    @override
    def _prepare_launch(self) -> None:
        def check_analyzer_status(params: dict) -> None:
            # Legacy signal: isAnalyzing flips to False once the initial workspace scan finishes
            # (dart-lang/sdk lsp_analysis_server.dart AnalyzerStatusParams(isAnalyzing=...)).
            if params.get("isAnalyzing") is False:
                log.info("Received $/analyzerStatus with isAnalyzing=false")
                self.analysis_complete.set()

        def check_experimental_status(params: dict) -> None:
            if params.get("quiescent") is True:
                log.info("Received experimental/serverStatus with quiescent=true")
                self.analysis_complete.set()

        self.server.on_notification("$/analyzerStatus", check_analyzer_status)
        self.server.on_notification("experimental/serverStatus", check_experimental_status)

    @override
    def _complete_startup(self) -> None:
        log.info(f"Waiting up to {self._TIMEOUT_FOR_INITIAL_ANALYSIS}s for dart-language-server to finish initial analysis...")
        if self.analysis_complete.wait(timeout=self._TIMEOUT_FOR_INITIAL_ANALYSIS):
            log.info("dart-language-server initial analysis complete, server ready")
        else:
            log.warning("Timeout waiting for dart-language-server analysis completion, proceeding anyway")
            self.analysis_complete.set()
