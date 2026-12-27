# SPDX-License-Identifier: MIT

import logging
import os
import pathlib
import threading
from collections.abc import Hashable
from typing import Any

from overrides import override

from solidlsp.dependency_provider import LanguageServerDependencyProvider
from solidlsp.language_servers.release import LanguageServerDependencyProviderRelease, Release, ReleaseAsset
from solidlsp.language_servers.system_command import SystemCommand
from solidlsp.ls import RawDocumentSymbol, SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig
from solidlsp.ls_utils import PlatformId
from solidlsp.settings import SolidLSPSettings

log = logging.getLogger(__name__)


class ElixirTools(SolidLanguageServer):
    """
    Provides Elixir specific instantiation of the LanguageServer class using Expert, the official Elixir language server.

    You can pass the following entries in ``ls_specific_settings["elixir"]``:
        - expert_version: Override the pinned Expert version downloaded by Serena
          (default: the bundled Serena version).
    """

    ELIXIR = SystemCommand(
        product_name="Elixir",
        names=("elixir",),
        check_args=("--version",),
        installation_hint="Please install Elixir from https://elixir-lang.org/install.html and make sure that it is in your PATH.",
    )
    RELEASE = Release(
        program_name="Expert",
        default_version="v0.1.10",
        base_url="https://github.com/elixir-lang/expert/releases/download/{version}",
        assets={
            PlatformId.LINUX_x64: ReleaseAsset("expert_linux_amd64", "expert_linux_amd64"),
            PlatformId.LINUX_arm64: ReleaseAsset("expert_linux_arm64", "expert_linux_arm64"),
            PlatformId.OSX_x64: ReleaseAsset("expert_darwin_amd64", "expert_darwin_amd64"),
            PlatformId.OSX_arm64: ReleaseAsset("expert_darwin_arm64", "expert_darwin_arm64"),
            PlatformId.WIN_x64: ReleaseAsset("expert_windows_amd64.exe", "expert_windows_amd64.exe"),
        },
        install_dir_name="expert-{version}",
        installation_hint="See https://github.com/elixir-lang/expert for more details.",
    )

    _REQUIRED_SERVER_CAPABILITIES = ("textDocumentSync",)
    _IGNORED_DIRNAMES = (
        "_build",  # compiled artifacts
        "deps",  # dependencies
        "node_modules",  # if the project has JavaScript components
        ".elixir_ls",  # ElixirLS artifacts (in case both are present)
        ".expert",  # Expert artifacts
        "cover",  # coverage reports
    )

    @override
    def _get_wait_time_for_cross_file_referencing(self) -> float:
        return 10.0  # Elixir projects need time to compile and index before cross-file references work

    @override
    def is_ignored_path(
        self,
        relative_path: str,
        ignore_unsupported_files: bool = True,
        dir_entry: os.DirEntry | None = None,
        check_path_for_ignored_dirnames: bool = True,
        *,
        root_path: str | None = None,
    ) -> bool:
        """Check if a path should be ignored for symbol indexing."""
        if os.path.basename(relative_path) == "mix.exs":
            # These are project configuration files, not source code with symbols to index
            return True

        return super().is_ignored_path(
            relative_path,
            ignore_unsupported_files,
            dir_entry=dir_entry,
            check_path_for_ignored_dirnames=check_path_for_ignored_dirnames,
            root_path=root_path,
        )

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings):
        super().__init__(config, repository_root_path, "elixir", solidlsp_settings)
        self.server_ready = threading.Event()
        self._building_project = False

        # Set generous timeout for Expert which can be slow to initialize and respond
        self.set_request_timeout(180.0)

    @override
    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return self.DependencyProvider(self._custom_settings, self._ls_resources_dir)

    class DependencyProvider(LanguageServerDependencyProviderRelease):
        def __init__(self, custom_settings: SolidLSPSettings.CustomLSSettings, ls_resources_dir: str):
            super().__init__(
                custom_settings,
                ls_resources_dir,
                ElixirTools.RELEASE,
                version_setting_key="expert_version",
                launch_args=["--stdio"],
                system_command="expert",
            )

        @override
        def _get_or_install_core_dependency(self) -> str:
            ElixirTools.ELIXIR.get_path()
            return super()._get_or_install_core_dependency()

    @override
    def _document_symbols_cache_fingerprint(self) -> Hashable:
        normalize_symbol_name_version = 1
        return normalize_symbol_name_version

    @override
    def _normalize_symbol_name(self, symbol: RawDocumentSymbol, relative_file_path: str) -> str:
        return symbol["name"].removeprefix("defp ").removeprefix("def ").split("(", 1)[0].strip()

    def _find_mix_exs(self) -> str | None:
        """
        Find mix.exs in the repository.

        Checks {repository_root_path}/mix.exs first (standard layout), then scans
        immediate subdirectories for mix.exs (monorepo layout, e.g. server/mix.exs).
        Returns the absolute path to the first match found, or None if not found.

        Note: subdirectory iteration order depends on the filesystem (os.listdir).
        In practice this is fine — monorepos typically have one Elixir app.
        """
        # Check root first
        root_mix_exs = os.path.join(self.repository_root_path, "mix.exs")
        if os.path.exists(root_mix_exs):
            return root_mix_exs

        # Search immediate subdirectories
        try:
            for entry in os.listdir(self.repository_root_path):
                subdir_path = os.path.join(self.repository_root_path, entry)
                if os.path.isdir(subdir_path):
                    subdir_mix_exs = os.path.join(subdir_path, "mix.exs")
                    if os.path.exists(subdir_mix_exs):
                        log.info(f"Found mix.exs in subdirectory: {entry}/mix.exs")
                        return subdir_mix_exs
        except OSError as e:
            log.warning(f"Error scanning for mix.exs in subdirectories: {e}")

        return None

    def _create_base_initialize_params(self) -> dict:
        """
        Returns the initialize params for the Expert Language Server.
        """
        return {
            "initializationOptions": {
                "mix_env": "dev",
                "mix_target": "host",
                "experimental": {"completions": {"enable": False}},
                "extensions": {"credo": {"enable": True, "cli_options": []}},
            },
            "capabilities": {
                "workspace": {"executeCommand": {"dynamicRegistration": True}},
                "window": {"workDoneProgress": True},
            },
        }

    @override
    def _prepare_launch(self) -> None:
        def window_log_message(msg: Any) -> None:
            """Handle window/logMessage notifications from Expert"""
            message_type = msg.get("type", 4)  # 1=Error, 2=Warning, 3=Info, 4=Log
            message_text = msg.get("message", "")

            # Log at appropriate level based on message type
            if message_type == 1:
                log.error(f"Expert: {message_text}")
            elif message_type == 2:
                log.warning(f"Expert: {message_text}")
            else:
                log.debug(f"Expert: {message_text}")

        def check_server_ready(params: Any) -> None:
            """
            Handle $/progress notifications from Expert.
            Expert sends progress updates during compilation and indexing.
            The server is considered ready when project build completes.
            """
            value = params.get("value", {})
            kind = value.get("kind", "")
            title = value.get("title", "")

            if kind == "begin":
                # Track when building the project starts (not "Building engine")
                if title.startswith("Building ") and not title.startswith("Building engine"):
                    self._building_project = True
            elif kind == "end":
                # Project build completion is the main readiness signal
                if getattr(self, "_building_project", False):
                    log.debug("Expert project build completed - server is ready")
                    self._building_project = False
                    self.server_ready.set()

        self.server.on_notification("window/logMessage", window_log_message)
        self.server.on_notification("$/progress", check_server_ready)

    @override
    def _complete_startup(self) -> None:
        # Expert's build pipeline is triggered by a textDocument/didOpen notification.
        # Without it Expert sits idle and never emits the $/progress signals we wait for,
        # causing a deadlock. Opening mix.exs is the minimal trigger; we close it again
        # once the server is ready so it does not linger in the open-file set.
        mix_exs_path = self._find_mix_exs()
        mix_exs_uri: str | None = None

        if mix_exs_path is not None:
            mix_exs_uri = pathlib.Path(mix_exs_path).as_uri()
            with open(mix_exs_path, encoding="utf-8") as f:
                mix_exs_content = f.read()
            self.server.notify.did_open_text_document(
                {
                    "textDocument": {
                        "uri": mix_exs_uri,
                        "languageId": "elixir",
                        "version": 1,
                        "text": mix_exs_content,
                    }
                }
            )
            log.debug("Opened mix.exs to trigger Expert's build pipeline")

        # Expert needs time to compile the project and build indexes on first run.
        # This can take 2-3+ minutes for mid-sized codebases.
        # After the first run, subsequent startups are much faster.
        ready_timeout = 300.0  # 5 minutes
        log.debug(f"Waiting up to {ready_timeout}s for Expert to compile and index...")
        if self._wait_for_signal(self.server_ready, ready_timeout):
            log.debug("Expert is ready for requests")
        else:
            log.warning(f"Expert did not signal readiness within {ready_timeout}s. Proceeding with requests anyway.")
            self.server_ready.set()  # Mark as ready anyway to allow requests

        if mix_exs_uri is not None and self.server.is_running():
            self.server.notify.did_close_text_document({"textDocument": {"uri": mix_exs_uri}})
            log.debug("Closed mix.exs after Expert is ready")
