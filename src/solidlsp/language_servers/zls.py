"""
Provides Zig specific instantiation of the LanguageServer class using ZLS (Zig Language Server).
"""
# SPDX-License-Identifier: MIT

import logging
import os
import platform

from overrides import override

from solidlsp.dependency_provider import LanguageServerDependencyProvider
from solidlsp.language_servers.system_command import LanguageServerDependencyProviderSystemCommand, SystemCommand
from solidlsp.ls import SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.settings import SolidLSPSettings

log = logging.getLogger(__name__)


class ZigLanguageServer(SolidLanguageServer):
    """
    Provides Zig specific instantiation of the LanguageServer class using ZLS.
    """

    ZIG = SystemCommand(
        product_name="Zig",
        names=("zig",),
        check_args=("version",),
        installation_hint="Please install Zig from https://ziglang.org/download/ and make sure that it is in your PATH.",
    )
    ZLS = SystemCommand(
        product_name="ZLS (Zig Language Server)",
        names=("zls",),
        installation_hint="Please install ZLS from https://github.com/zigtools/zls and make sure that it is in your PATH.\n"
        "You can install it via:\n"
        "  - Package managers (brew install zls, scoop install zls, etc.)\n"
        "  - Download pre-built binaries from GitHub releases\n"
        "  - Build from source with: zig build -Doptimize=ReleaseSafe",
    )

    _REQUIRED_SERVER_CAPABILITIES = ("textDocumentSync", "definitionProvider", "documentSymbolProvider", "referencesProvider")
    _IGNORED_DIRNAMES = (
        "zig-cache",  # build cache directory
        "zig-out",  # default build output directory
        ".zig-cache",  # alternative cache location
        "node_modules",  # if the project has JavaScript components
        "build",
        "dist",
    )

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings):
        if platform.system() == "Windows":
            raise SolidLSPException(
                "Windows is not supported by ZLS in this integration. Cross-file references don't work reliably on Windows. Reason unknown."
            )

        super().__init__(config, repository_root_path, "zig", solidlsp_settings)

    @override
    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return LanguageServerDependencyProviderSystemCommand(
            self._custom_settings, self._ls_resources_dir, self.ZLS, prerequisites=[self.ZIG]
        )

    def _create_base_initialize_params(self) -> dict:
        """
        Returns the initialize params for the Zig Language Server.
        """
        return {
            "capabilities": {
                "textDocument": {"publishDiagnostics": {"relatedInformation": True}},
                "workspace": {"configuration": True},
            },
            "initializationOptions": {
                # ZLS specific options based on schema.json
                # Critical paths for ZLS to understand the project
                "zig_exe_path": self.ZIG.find(),  # Path to zig executable
                "zig_lib_path": None,  # Let ZLS auto-detect
                "build_runner_path": None,  # Let ZLS use its built-in runner
                "global_cache_path": None,  # Let ZLS use default cache
                # Build configuration
                "enable_build_on_save": True,  # Enable to analyze project structure
                "build_on_save_args": ["build"],
                # Features
                "enable_snippets": True,
                "enable_argument_placeholders": True,
                "semantic_tokens": "full",
                "warn_style": False,
                "highlight_global_var_declarations": False,
                "skip_std_references": False,
                "prefer_ast_check_as_child_process": True,
                "completion_label_details": True,
                # Inlay hints configuration
                "inlay_hints_show_variable_type_hints": True,
                "inlay_hints_show_struct_literal_field_type": True,
                "inlay_hints_show_parameter_name": True,
                "inlay_hints_show_builtin": True,
                "inlay_hints_exclude_single_argument": True,
                "inlay_hints_hide_redundant_param_names": False,
                "inlay_hints_hide_redundant_param_names_last_token": False,
            },
        }

    @override
    def _complete_startup(self) -> None:
        # ZLS server is ready after initialization
        # (no need to wait for an event)

        # Open build.zig as a tracked activation buffer if it exists to help ZLS understand project structure
        build_zig_path = os.path.join(self.repository_root_path, "build.zig")
        if os.path.exists(build_zig_path):
            try:
                _tx_lock, res_lock, _reserved_paths, _reserved_prefixes = self._ensure_reservation_state()
                with self.open_file("build.zig") as fb:
                    with res_lock:
                        fb.ref_count += 1
                        fb._is_workspace_activation_buffer = True
                log.info("Opened build.zig to provide project context to ZLS")
            except Exception as e:
                log.warning(f"Failed to open build.zig: {e}")
