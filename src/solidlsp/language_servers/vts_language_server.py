"""
Language Server implementation for TypeScript/JavaScript using https://github.com/yioneko/vtsls,
which provides TypeScript language server functionality via VSCode's TypeScript extension
(contrary to typescript-language-server, which uses the TypeScript compiler directly).
"""
# SPDX-License-Identifier: MIT

import logging
import os
import shutil
import threading
from typing import cast

from overrides import override

from solidlsp.ls import SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig, LanguageServerId
from solidlsp.lsp_protocol_handler.server import ProcessLaunchInfo
from solidlsp.settings import SolidLSPSettings

from .common import RuntimeDependency, RuntimeDependencyCollection, build_npm_install_command

log = logging.getLogger(__name__)

# Version pinning convention (see eclipse_jdtls.py for the full spec):
#   INITIAL_* — frozen forever; legacy unversioned install dir is reserved for it.
#   DEFAULT_* — bumped on upgrades; goes into a versioned subdir.
INITIAL_VTSLS_VERSION = "0.2.9"
DEFAULT_VTSLS_VERSION = "0.2.9"


class VtsLanguageServer(SolidLanguageServer):
    """
    Provides TypeScript specific instantiation of the LanguageServer class using vtsls.

    Supported entries in ``ls_specific_settings["typescript_vts"]``:
        - ``vtsls_version``: version of ``@vtsls/language-server`` to install (default: ``"0.2.9"``).
        - ``npm_registry``: custom npm registry for the managed install.
        - ``initializationOptions``: optional LSP configuration, overriding defaults per top-level key.
          Automatic type acquisition is disabled by default, but a user-provided ``typescript`` block
          replaces that entire default block. Useful for Yarn PnP projects, e.g.::

              initializationOptions:
                typescript:
                  tsdk: "project/.yarn/sdks/typescript/lib"
                vtsls:
                  autoUseWorkspaceTsdk: true

          See https://github.com/yioneko/vtsls/issues/169 for the PnP recipe.
        - ``initialization_options``: legacy alias, used only when ``initializationOptions`` is absent.
    """

    _REQUIRED_SERVER_CAPABILITIES = ("textDocumentSync", "completionProvider")

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings):
        """
        Creates a VtsLanguageServer instance. This class is not meant to be instantiated directly. Use LanguageServer.create() instead.
        """
        vts_lsp_executable_path = self._setup_runtime_dependencies(config, solidlsp_settings)
        super().__init__(
            config,
            repository_root_path,
            ProcessLaunchInfo(cmd=vts_lsp_executable_path, cwd=repository_root_path),
            "typescript",
            solidlsp_settings,
        )
        self.server_ready = threading.Event()

    @override
    def is_ignored_dirname(self, dirname: str) -> bool:
        return super().is_ignored_dirname(dirname) or dirname in [
            "node_modules",
            "dist",
            "build",
        ]

    def _get_language_id_for_file(self, relative_file_path: str) -> str:
        # JSX is parsed as TS without this, which silently truncates symbol
        # ranges at the first multi-line JSX expression.
        if relative_file_path.endswith(".tsx"):
            return "typescriptreact"
        if relative_file_path.endswith(".jsx"):
            return "javascriptreact"
        return self.language_id

    @classmethod
    def _setup_runtime_dependencies(cls, config: LanguageServerConfig, solidlsp_settings: SolidLSPSettings) -> list[str]:
        """
        Setup runtime dependencies for VTS Language Server and return the command to start the server.
        """
        vts_config = solidlsp_settings.get_ls_specific_settings(LanguageServerId.TYPESCRIPT_VTS)
        vtsls_version = vts_config.get("vtsls_version", DEFAULT_VTSLS_VERSION)
        npm_registry = vts_config.get("npm_registry")

        deps = RuntimeDependencyCollection(
            [
                RuntimeDependency(
                    id="vtsls",
                    description="vtsls language server package",
                    command=build_npm_install_command("@vtsls/language-server", vtsls_version, npm_registry),
                    platform_id="any",
                ),
            ]
        )
        # legacy unversioned dir reserved for INITIAL; every other version goes into a versioned subdir
        ls_dirname = "vts-lsp" if vtsls_version == INITIAL_VTSLS_VERSION else f"vts-lsp-{vtsls_version}"
        vts_ls_dir = os.path.join(cls.ls_resources_dir(solidlsp_settings), ls_dirname)
        vts_bin_name = "vtsls.cmd" if os.name == "nt" else "vtsls"
        vts_executable_path = os.path.join(vts_ls_dir, "node_modules", ".bin", vts_bin_name)

        # Verify both node and npm are installed
        is_node_installed = shutil.which("node") is not None
        assert is_node_installed, "node is not installed or isn't in PATH. Please install NodeJS and try again."
        is_npm_installed = shutil.which("npm") is not None
        assert is_npm_installed, "npm is not installed or isn't in PATH. Please install npm and try again."

        # Install vtsls if the executable is not yet present (handles interrupted previous installs)
        if not os.path.exists(vts_executable_path):
            os.makedirs(vts_ls_dir, exist_ok=True)
            deps.install(vts_ls_dir)

        assert os.path.exists(vts_executable_path), "vtsls executable not found. Please install @vtsls/language-server and try again."
        return [vts_executable_path, "--stdio"]

    def _create_base_initialize_params(self) -> dict:
        """
        Returns the initialize params for the VTS Language Server.
        """
        # normalize the legacy key for the shared builder without changing caller-owned settings
        settings = self._custom_settings.settings
        if "initialization_options" in settings and "initializationOptions" not in settings:
            self._custom_settings.settings = {**settings, "initializationOptions": settings["initialization_options"]}

        initialize_params: dict = {
            "locale": "en",
            "initializationOptions": {"typescript": {"disableAutomaticTypeAcquisition": True}},
            "capabilities": {
                "textDocument": {
                    "synchronization": {"didSave": True, "dynamicRegistration": True},
                    "definition": {"dynamicRegistration": True},
                    "references": {"dynamicRegistration": True},
                    "documentSymbol": {
                        "dynamicRegistration": True,
                        "hierarchicalDocumentSymbolSupport": True,
                        "symbolKind": {"valueSet": list(range(1, 27))},
                    },
                    "hover": {"dynamicRegistration": True, "contentFormat": ["markdown", "plaintext"]},
                    "signatureHelp": {"dynamicRegistration": True},
                    "codeAction": {"dynamicRegistration": True},
                },
                "workspace": {
                    "workspaceFolders": True,
                    "didChangeConfiguration": {"dynamicRegistration": True},
                    "symbol": {"dynamicRegistration": True},
                    "configuration": True,  # This might be needed for vtsls
                },
            },
        }

        return initialize_params

    def _get_effective_settings(self) -> dict:
        """
        :return: the settings which are passed to the server as initialization options, upon request and via notification
        """
        return cast(dict, self._create_initialize_params()["initializationOptions"])

    @override
    def _prepare_launch(self) -> None:
        init_options = self._get_effective_settings()

        def workspace_configuration_handler(params: dict) -> list[object]:
            # vtsls requests the whole configuration (empty section) during startup
            return [init_options.get(item["section"], {}) if item.get("section") else init_options for item in params["items"]]

        def check_experimental_status(params: dict) -> None:
            """
            Also listen for experimental/serverStatus as a backup signal
            """
            if params.get("quiescent") is True:
                self.server_ready.set()

        self.server.on_request("workspace/configuration", workspace_configuration_handler)
        self.server.on_notification("experimental/serverStatus", check_experimental_status)

    @override
    def _complete_startup(self) -> None:
        # vtsls also reads settings via workspace/didChangeConfiguration (in addition
        # to initializationOptions and workspace/configuration pulls). Push the same
        # effective settings on all three channels for maximum compatibility,
        # e.g. so that `typescript.tsdk` is honoured for Yarn PnP projects.
        init_options = self._get_effective_settings()
        if init_options:
            self.server.notify.workspace_did_change_configuration({"settings": init_options})

        if self.server_ready.wait(timeout=1.0):
            log.info("VTS server is ready")
        else:
            log.info("Timeout waiting for VTS server to become ready, proceeding anyway")
            # Fallback: assume server is ready after timeout
            self.server_ready.set()

    @override
    def _get_wait_time_for_cross_file_referencing(self) -> float:
        return 1
