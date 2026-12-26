# SPDX-License-Identifier: MIT

import glob
import logging
import os
from typing import Any

from overrides import override

from solidlsp.ls import LanguageServerDependencyProvider, LanguageServerDependencyProviderSinglePath
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.ls_utils import PathUtils
from solidlsp.lsp_protocol_handler.lsp_types import InitializeResult, Location, TextDocumentSyncKind
from solidlsp.settings import SolidLSPSettings

from .npm import NpmInstallation, NpmPackage
from .typescript_language_server import TypeScriptLanguageServer

log = logging.getLogger(__name__)

DEFAULT_TYPESCRIPT_VERSION = "7.0.2"


class TsgoLanguageServer(TypeScriptLanguageServer):
    """
    Provides TypeScript support via the native language server of TypeScript 7 (``tsc --lsp --stdio``).

    You can pass the following entries in ls_specific_settings["typescript_tsgo"]:
        - typescript_version: Version of the typescript npm package to install (default: "7.0.2")
        - npm_registry: npm registry to install the typescript package from
        - indexing_timeout: float, timeout in seconds for project indexing (default: 30.0)
        - indexing_start_grace: float, timeout in seconds to wait for indexing progress to *start*
          before the first cross-file reference query (default: 0.0)
    """

    INDEXING_START_GRACE = 0.0

    class DependencyProvider(LanguageServerDependencyProviderSinglePath):
        def __init__(
            self, custom_settings: SolidLSPSettings.CustomLSSettings, ls_resources_dir: str, installation: NpmInstallation
        ) -> None:
            super().__init__(custom_settings, ls_resources_dir)
            self._installation = installation

        @override
        def _get_or_install_core_dependency(self) -> str:
            executable_path = self._find_executable()
            if executable_path is None:
                self._installation.install()
                executable_path = self._find_executable()
                if executable_path is None:
                    raise FileNotFoundError(
                        f"No native TypeScript executable found in {self._installation.install_dir} after the installation"
                    )
            return executable_path

        def _find_executable(self) -> str | None:
            """
            :return: the path of the native executable, or None if it is not installed
            """
            executable_name = "tsc.exe" if os.name == "nt" else "tsc"
            pattern = os.path.join(self._installation.node_modules_dir, "**", "@typescript", "typescript-*", "lib", executable_name)
            matches = glob.glob(pattern, recursive=True)
            return matches[0] if matches else None

        @override
        def _create_launch_command(self, core_path: str) -> list[str]:
            return [core_path, "--lsp", "--stdio"]

    @override
    def _create_npm_installation(self) -> NpmInstallation:
        version = self._custom_settings.get("typescript_version", DEFAULT_TYPESCRIPT_VERSION)
        return NpmInstallation(
            os.path.join(self._ls_resources_dir, f"typescript-{version}"),
            [NpmPackage("typescript", version)],
            registry=self._custom_settings.get("npm_registry"),
        )

    @override
    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return self.DependencyProvider(self._custom_settings, self._ls_resources_dir, self._create_npm_installation())

    @override
    def _create_tsserver_initialization_options(self) -> dict[str, Any]:
        return {}

    @override
    def _verify_initialize_response(self, init_response: InitializeResult) -> None:
        text_document_sync = init_response["capabilities"].get("textDocumentSync")
        change_kind = text_document_sync.get("change") if isinstance(text_document_sync, dict) else text_document_sync
        if change_kind != TextDocumentSyncKind.Incremental:
            raise SolidLSPException(f"tsc --lsp does not support incremental document sync: textDocumentSync={text_document_sync!r}")

    @override
    def _wait_for_server_ready(self) -> None:
        self.server_ready.set()

    @override
    def _signal_expect_indexing(self) -> None:
        pass

    @override
    def _send_references_request(self, relative_file_path: str, line: int, column: int) -> list[Location] | None:
        """
        Requests the references including declarations and removes the location at the queried position,
        which is expected to be the identifier of the symbol's declaration.

        Unlike tsserver, which only omits definitions, ``tsc --lsp`` also treats import and export specifiers
        and implementing members as declarations of the symbol, so a request without declarations would omit them.
        """
        uri = self._resolve_file_uri(relative_file_path)
        locations = self.server.send.references(
            {
                "textDocument": {"uri": uri},
                "position": {"line": line, "character": column},
                "context": {"includeDeclaration": True},
            }
        )
        if locations is None:
            return None
        return [location for location in locations if not self._is_location_at_position(location, uri, line, column)]

    @staticmethod
    def _is_location_at_position(location: Location, uri: str, line: int, column: int) -> bool:
        """
        :return: whether the location lies in the file with the given URI and its range contains the given position
        """
        if os.path.normcase(PathUtils.uri_to_path(location["uri"])) != os.path.normcase(PathUtils.uri_to_path(uri)):
            return False
        start, end = location["range"]["start"], location["range"]["end"]
        return (start["line"], start["character"]) <= (line, column) <= (end["line"], end["character"])
