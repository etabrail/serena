"""Erlang Language Server implementation using the Erlang Language Platform (ELP)."""
# SPDX-License-Identifier: MIT

import logging
import subprocess
import time
from collections.abc import Hashable

from overrides import override

from solidlsp.dependency_provider import LanguageServerDependencyProvider
from solidlsp.language_servers.release import LanguageServerDependencyProviderRelease, Release, ReleaseAsset
from solidlsp.ls import RawDocumentSymbol, SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig
from solidlsp.ls_utils import PlatformId, is_running_in_ci
from solidlsp.settings import SolidLSPSettings
from solidlsp.util.subprocess_util import subprocess_run

log = logging.getLogger(__name__)

ARITY_SEPARATOR = "#"
"""
The character that replaces the `/` in the `name/arity` identifiers reported by ELP.

`#` was chosen because it cannot occur in an unquoted Erlang atom, so it can never collide with a
real function, type or macro name (unlike `@`, which is a legal atom character).
"""


class ErlangLanguageServer(SolidLanguageServer):
    """Language server for Erlang using the official Erlang Language Platform."""

    # The OTP 27.3 build is the oldest currently available release asset and can run on newer Erlang/OTP versions,
    # as documented by ELP.
    RELEASE = Release(
        program_name="ELP",
        default_version="2026-08-10",
        base_url="https://github.com/WhatsApp/erlang-language-platform/releases/download/{version}",
        assets={
            PlatformId.LINUX_x64: ReleaseAsset("elp-linux-x86_64-unknown-linux-gnu-otp-27.3.tar.gz", "elp"),
            PlatformId.LINUX_arm64: ReleaseAsset("elp-linux-aarch64-unknown-linux-gnu-otp-27.3.tar.gz", "elp"),
            PlatformId.OSX_x64: ReleaseAsset("elp-macos-x86_64-apple-darwin-otp-27.3.tar.gz", "elp"),
            PlatformId.OSX_arm64: ReleaseAsset("elp-macos-aarch64-apple-darwin-otp-27.3.tar.gz", "elp"),
            PlatformId.WIN_x64: ReleaseAsset("elp-windows-x86_64-pc-windows-msvc-otp-27.3.tar.gz", "elp.exe"),
        },
        install_dir_name="elp-{version}-{platform}",
        installation_hint="See https://github.com/WhatsApp/erlang-language-platform for more details.",
    )

    _IGNORED_DIRNAMES = (
        "_build",  # rebar3 build artifacts
        "deps",  # dependencies
        "ebin",  # compiled beam files
        ".rebar3",  # rebar3 cache
        "logs",  # log files
        "node_modules",  # if the project has JavaScript components
        "_checkouts",
        "cover",
    )

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings):
        """
        Creates an ErlangLanguageServer instance. This class is not meant to be instantiated directly.
        Use LanguageServer.create() instead.

        Serena manages the ELP installation and downloads the pinned official release asset.
        The ``ls_path`` setting under ``ls_specific_settings.erlang`` can override the executable.
        """
        if not self._check_erlang_installation():
            raise RuntimeError("Erlang/OTP not found. Install from: https://www.erlang.org/downloads")

        super().__init__(
            config,
            repository_root_path,
            None,
            "erlang",
            solidlsp_settings,
            # bumped from the implicit 1 used while Erlang was served by the archived erlang_ls:
            # ELP reports a different raw document-symbol shape, so cache entries written by the
            # old server must not be reused for unchanged files.
            cache_version_raw_document_symbols=2,
        )

        self.set_request_timeout(120.0)
        # ELP begins loading a project at the first didOpen, after the initialization settling sleep.
        # Allow up to five seconds of retry delays for that first read; other servers keep their default.
        self.server.set_content_modified_max_attempts(26)

    @override
    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return LanguageServerDependencyProviderRelease(self._custom_settings, self._ls_resources_dir, self.RELEASE, launch_args=("server",))

    @override
    def _document_symbols_cache_fingerprint(self) -> Hashable:
        normalize_symbol_name_version = 1
        return normalize_symbol_name_version

    @override
    def _normalize_symbol_name(self, symbol: RawDocumentSymbol, relative_file_path: str) -> str:
        """
        Replaces the `/` in Erlang's `name/arity` identifiers, which would otherwise be interpreted
        as Serena's name path separator.

        ELP names functions, types and parameterised macros `name/arity` (e.g. `create_user/2`).
        Since `/` separates name path components, such a name is parsed as "symbol `2` nested inside
        `create_user`" and can never be matched, not even by the very name path that Serena itself
        reports for the symbol. The arity is not simply dropped because it is part of a function's
        identity in Erlang: `create_user/2` and `create_user/3` are different functions which may
        both be defined in the same module.
        """
        return symbol["name"].replace("/", ARITY_SEPARATOR)

    @staticmethod
    def _check_erlang_installation() -> bool:
        """Check if Erlang/OTP is available."""
        try:
            result = subprocess_run(["erl", "-version"], check=False, capture_output=True, text=True, timeout=10)
            return result.returncode == 0
        except (subprocess.SubprocessError, FileNotFoundError):
            return False

    @classmethod
    def _get_erlang_version(cls) -> str | None:
        """Get the installed Erlang/OTP version or None if not found."""
        try:
            result = subprocess_run(["erl", "-version"], check=False, capture_output=True, text=True, timeout=10)
            if result.returncode == 0:
                return result.stderr.strip()  # erl -version outputs to stderr
        except (subprocess.SubprocessError, FileNotFoundError):
            return None
        return None

    @classmethod
    def _check_rebar3_available(cls) -> bool:
        """Check if rebar3 build tool is available."""
        try:
            result = subprocess_run(["rebar3", "version"], check=False, capture_output=True, text=True, timeout=10)
            return result.returncode == 0
        except (subprocess.SubprocessError, FileNotFoundError):
            return False

    def _create_base_initialize_params(self) -> dict:
        """
        Returns the base initialize params for ELP.

        processId, rootPath, rootUri, clientInfo and workspaceFolders are added by the builder.
        """
        return {
            "capabilities": {
                "general": {
                    "staleRequestSupport": {
                        "cancel": True,
                        "retryOnContentModified": [
                            "textDocument/documentSymbol",
                            "textDocument/definition",
                            "textDocument/references",
                            "textDocument/hover",
                            "workspace/symbol",
                        ],
                    },
                },
                "textDocument": {
                    "synchronization": {"didSave": True},
                    "completion": {"dynamicRegistration": True},
                    "definition": {"dynamicRegistration": True},
                    "references": {"dynamicRegistration": True},
                    "documentSymbol": {"dynamicRegistration": True},
                    "hover": {"dynamicRegistration": True},
                },
            },
        }

    @override
    def _prepare_launch(self) -> None:
        def do_nothing(params: dict) -> None:
            return

        self.server.on_request("window/workDoneProgress/create", lambda _params: None)
        self.server.on_notification("$/workDoneProgress", do_nothing)

    @override
    def _complete_startup(self) -> None:
        # The initialize response means the LSP is ready to receive requests. ELP continues its
        # project indexing asynchronously, so retain a short settling period without the old
        # Erlang-LS-specific readiness timeout.
        is_ci = is_running_in_ci()
        settling_time = 15.0 if is_ci else 5.0
        log.info("ELP initialized; allowing %.1f seconds for indexing to settle", settling_time)
        time.sleep(settling_time)

    def is_ignored_filename(self, filename: str) -> bool:
        """Check if a filename should be ignored."""
        if filename.endswith(".beam"):
            return True
        return False
