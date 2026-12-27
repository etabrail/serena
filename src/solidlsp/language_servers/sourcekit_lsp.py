# SPDX-License-Identifier: MIT

import logging
import os
import time
from collections.abc import Hashable

from overrides import override

from solidlsp import ls_types
from solidlsp.dependency_provider import LanguageServerDependencyProvider
from solidlsp.language_servers.system_command import LanguageServerDependencyProviderSystemCommand, SystemCommand
from solidlsp.ls import RawDocumentSymbol, ReferenceLocationsResult, SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig
from solidlsp.ls_types import SymbolKind
from solidlsp.settings import SolidLSPSettings

log = logging.getLogger(__name__)


class SourceKitLSP(SolidLanguageServer):
    """
    Provides Swift specific instantiation of the LanguageServer class using sourcekit-lsp.
    """

    SOURCEKIT_LSP = SystemCommand(
        product_name="sourcekit-lsp",
        names=("sourcekit-lsp",),
        check_args=("-h",),
        installation_hint="Please install it as described in https://github.com/apple/sourcekit-lsp#installation "
        "and make sure that it is in your PATH.",
    )

    _REQUIRED_SERVER_CAPABILITIES = ("textDocumentSync", "definitionProvider")
    _IGNORED_DIRNAMES = (
        ".build",  # Swift Package Manager build artifacts
        ".swiftpm",  # Swift Package Manager metadata
        "node_modules",  # if the project has JavaScript components
        "dist",  # common output directory
        "build",  # common output directory
    )

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings):
        super().__init__(config, repository_root_path, "swift", solidlsp_settings)
        self._did_sleep_before_requesting_references = False
        self._initialization_timestamp: float | None = None

    @override
    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return LanguageServerDependencyProviderSystemCommand(self._custom_settings, self._ls_resources_dir, self.SOURCEKIT_LSP)

    @override
    def _document_symbols_cache_fingerprint(self) -> Hashable:
        normalize_symbol_name_version = 1
        return normalize_symbol_name_version

    @override
    def _normalize_symbol_name(self, symbol: RawDocumentSymbol, relative_file_path: str) -> str:
        original_name = symbol["name"]

        if symbol.get("kind") not in (SymbolKind.Function, SymbolKind.Method, SymbolKind.Constructor):
            return original_name

        if "(" not in original_name:
            return original_name

        return original_name.split("(", 1)[0].strip()

    def _create_base_initialize_params(self) -> dict:
        """
        Returns the initialize params for the Swift Language Server.
        """
        return {
            "capabilities": {
                "textDocument": {
                    "definition": {"linkSupport": True},
                    "diagnostic": {"dynamicRegistration": True},
                    "implementation": {"linkSupport": True},
                    "publishDiagnostics": {
                        "codeDescriptionSupport": True,
                        "dataSupport": True,
                        "relatedInformation": True,
                        "tagSupport": {"valueSet": [1, 2]},
                    },
                    "rename": {"honorsChangeAnnotations": True},
                },
                "window": {"workDoneProgress": True},
                "workspace": {
                    "applyEdit": True,
                    "configuration": True,
                    "diagnostics": {"refreshSupport": True},
                    "didChangeWatchedFiles": {"dynamicRegistration": True, "relativePatternSupport": True},
                    "executeCommand": {"dynamicRegistration": True},
                    "workspaceEdit": {
                        "changeAnnotationSupport": {"groupsOnLabel": True},
                        "documentChanges": True,
                        "failureHandling": "textOnlyTransactional",
                        "normalizesLineEndings": True,
                        "resourceOperations": ["create", "rename", "delete"],
                    },
                },
            },
            "initializationOptions": {
                "backgroundIndexing": True,
                "backgroundPreparationMode": "enabled",
                "textDocument/codeLens": {"supportedCommands": {"swift.debug": "swift.debug", "swift.run": "swift.run"}},
                "window/didChangeActiveDocument": True,
                "workspace/getReferenceDocument": True,
                "workspace/peekDocuments": True,
            },
        }

    @override
    def _complete_startup(self) -> None:
        # Mark initialization timestamp for smarter delay calculation
        self._initialization_timestamp = time.time()

    @override
    @override
    def request_references_with_status(self, relative_file_path: str, line: int, column: int) -> ReferenceLocationsResult:
        # SourceKit LSP needs initialization + indexing time after startup
        # before it can provide accurate reference information. This sleep
        # prevents race conditions where references might not be available yet.
        # CI environments need extra time for project indexing and cross-file analysis
        if not self._did_sleep_before_requesting_references:
            # Calculate minimum delay based on how much time has passed since initialization
            if self._initialization_timestamp:
                elapsed = time.time() - self._initialization_timestamp
                # Increased CI delay for project indexing: 15s CI, 5s local
                base_delay = 15 if os.getenv("CI") else 5
                remaining_delay = max(2, base_delay - elapsed)
            else:
                # Fallback if initialization timestamp is missing
                remaining_delay = 15 if os.getenv("CI") else 5

            log.info(f"Sleeping {remaining_delay:.1f}s before requesting references for the first time (CI needs extra indexing time)")
            time.sleep(remaining_delay)
            self._did_sleep_before_requesting_references = True

        # Get references with retry logic for CI stability
        result = super().request_references_with_status(relative_file_path, line, column)

        # In CI, if no references found, retry once after additional delay
        if os.getenv("CI") and not result.locations:
            log.info("No references found in CI - retrying after additional 5s delay")
            time.sleep(5)
            result = super().request_references_with_status(relative_file_path, line, column)

        return result

    @override
    def request_references(self, relative_file_path: str, line: int, column: int) -> list[ls_types.Location]:
        return self.request_references_with_status(relative_file_path, line, column).locations
