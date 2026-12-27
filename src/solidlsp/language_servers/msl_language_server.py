"""
Provides mSL (mIRC Scripting Language) specific instantiation of the LanguageServer class.
Uses a custom Python-based LSP server (pygls) for parsing .mrc files.

The LSP server script is shipped as ``msl_lsp_server.py`` alongside this module
and launched as a subprocess using the current Python interpreter.
"""
# SPDX-License-Identifier: MIT

import logging
import os
import sys
import threading

from overrides import override

from solidlsp.dependency_provider import LanguageServerDependencyProvider, LanguageServerDependencyProviderSinglePath
from solidlsp.ls import SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig
from solidlsp.settings import SolidLSPSettings

log = logging.getLogger(__name__)

_MSL_LSP_SCRIPT = os.path.join(os.path.dirname(__file__), "msl_lsp_server.py")


class MslLanguageServer(SolidLanguageServer):
    """
    Provides mSL (mIRC Scripting Language) specific instantiation of the LanguageServer class.
    Uses a Python-based LSP server for parsing .mrc files (aliases, events, menus, dialogs).
    """

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings):
        """
        Creates an MslLanguageServer instance. This class is not meant to be instantiated directly.
        Use LanguageServer.create() instead.
        """
        super().__init__(config, repository_root_path, "msl", solidlsp_settings)
        self.server_ready = threading.Event()

    @override
    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return self.DependencyProvider(self._custom_settings, self._ls_resources_dir)

    class DependencyProvider(LanguageServerDependencyProviderSinglePath):
        @override
        def _get_or_install_core_dependency(self) -> str:
            return _MSL_LSP_SCRIPT

        @override
        def _create_launch_command(self, core_path: str) -> list[str]:
            return [sys.executable, core_path]

    @override
    def _prepare_launch(self) -> None:
        def window_log_message(msg: dict) -> None:
            log.info(f"LSP: window/logMessage: {msg}")
            self.server_ready.set()

        self.server.on_notification("window/logMessage", window_log_message)

    @override
    def _complete_startup(self) -> None:
        # Wait briefly for server readiness
        if not self.server_ready.wait(timeout=2.0):
            log.info("Timeout waiting for mSL server ready signal, proceeding anyway")
            self.server_ready.set()
