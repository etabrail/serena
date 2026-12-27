"""Regression tests for the TypeScript/Svelte timeout policy split.

The base TypeScript server keeps its historical permissive behavior on readiness and
indexing timeouts (log and proceed), while the Svelte companion TS server is strict
(raise instead of serving requests from a cold or partially indexed program). These
tests pin that policy and the settings plumbing directly, without spawning language
server processes, so a future refactor cannot silently revert either side.
"""

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pathspec
import pytest

from solidlsp.language_servers.svelte_language_server import SvelteLanguageServer, SvelteTypeScriptServer
from solidlsp.language_servers.typescript_companion import CompanionPreparationError
from solidlsp.language_servers.typescript_language_server import TypeScriptLanguageServer, TypeScriptServerCrashedError
from solidlsp.ls import LSPFileBuffer
from solidlsp.ls_config import LanguageServerId
from solidlsp.ls_progress import WorkDoneProgressTracker
from solidlsp.settings import SolidLSPSettings
from test.solidlsp.util.fake_server import FakeLanguageServerInterface


def _bare_ts_server(
    cls: type[TypeScriptLanguageServer], custom_settings: dict | None = None, interface: FakeLanguageServerInterface | None = None
) -> TypeScriptLanguageServer:
    """Create an instance without running __init__ (no process, no repo scan), setting only the
    state the timeout machinery touches; same technique as test_rename_didopen.py.
    """
    server = object.__new__(cls)
    server.server = cast(Any, interface or FakeLanguageServerInterface())
    server.server_ready = threading.Event()
    server._progress = WorkDoneProgressTracker(server.server, cls.__name__)
    server._crash_message = None  # mirrors __init__: no crash observed yet
    server._has_waited_for_cross_file_references = False
    server._custom_settings = SolidLSPSettings.CustomLSSettings(custom_settings)
    return server


class TestBaseTypeScriptTimeoutPolicy:
    """The base server must stay permissive: plain TypeScript setups are unchanged."""

    def test_server_ready_timeout_proceeds(self) -> None:
        server = _bare_ts_server(TypeScriptLanguageServer)
        assert not server.server_ready.is_set()

        server._handle_server_ready_timeout(10.0)  # must not raise

        assert server.server_ready.is_set()

    def test_indexing_timeout_proceeds(self) -> None:
        server = _bare_ts_server(TypeScriptLanguageServer)

        server._handle_project_indexing_timeout(30.0)  # must not raise

    def test_timeout_defaults(self) -> None:
        server = _bare_ts_server(TypeScriptLanguageServer)
        assert server._get_server_ready_timeout() == 10.0
        assert server._get_indexing_timeout() == 30.0

    def test_timeouts_configurable_via_ls_specific_settings(self) -> None:
        server = _bare_ts_server(TypeScriptLanguageServer, {"server_ready_timeout": 1.5, "indexing_timeout": 2.5})
        assert server._get_server_ready_timeout() == 1.5
        assert server._get_indexing_timeout() == 2.5

    def test_indexing_start_grace_default(self) -> None:
        server = _bare_ts_server(TypeScriptLanguageServer)
        assert server._get_indexing_start_grace() == 5.0

    def test_indexing_start_grace_configurable_via_ls_specific_settings(self) -> None:
        server = _bare_ts_server(TypeScriptLanguageServer, {"indexing_start_grace": 12.0})
        assert server._get_indexing_start_grace() == 12.0


class TestSvelteCompanionTimeoutPolicy:
    """The Svelte companion must be strict: raise instead of serving from a cold/partial program."""

    def test_server_ready_timeout_raises(self) -> None:
        server = _bare_ts_server(SvelteTypeScriptServer)

        with pytest.raises(TimeoutError, match="did not become ready within 30s"):
            server._handle_server_ready_timeout(30.0)

        assert not server.server_ready.is_set()  # a strict server must not fake readiness

    def test_indexing_timeout_raises_with_diagnostic_state(self) -> None:
        interface = FakeLanguageServerInterface()
        server = _bare_ts_server(SvelteTypeScriptServer, interface=interface)
        interface.begin_work("646a4e19", "Initializing JS/TS language features")

        with pytest.raises(TimeoutError) as exc_info:
            server._handle_project_indexing_timeout(120.0)

        message = str(exc_info.value)
        assert "did not complete within 120s" in message
        assert "Initializing JS/TS language features" in message

    def test_companion_timeout_defaults_are_raised(self) -> None:
        server = _bare_ts_server(SvelteTypeScriptServer)
        assert server._get_server_ready_timeout() == 30.0
        assert server._get_indexing_timeout() == 120.0


class _FakeTypeScriptServerInterface(FakeLanguageServerInterface):
    """
    Behaves like typescript-language-server, which becomes ready shortly after it is initialized.
    """

    def __init__(self, on_initialized: Callable[[FakeLanguageServerInterface], None] = lambda server: None) -> None:
        """
        :param on_initialized: the server's additional behaviour upon being initialized (e.g. reporting progress)
        """

        def become_ready(server: FakeLanguageServerInterface) -> None:
            on_initialized(server)
            server.emit("$/typescriptVersion", {"version": "5.9.3", "source": "bundled"})

        capabilities = {
            "textDocumentSync": 2,
            "completionProvider": {"triggerCharacters": [".", '"', "'", "/", "@", "<"], "resolveProvider": True},
        }
        super().__init__({"capabilities": capabilities}, become_ready)


class TestStartup:
    """Start-up waits for the project loading which the server reports, and only for that."""

    @staticmethod
    def _server(
        monkeypatch: pytest.MonkeyPatch, interface: FakeLanguageServerInterface, indexing_timeout: float
    ) -> TypeScriptLanguageServer:
        # the strict companion turns an unjustified wait into an error
        server = _bare_ts_server(SvelteTypeScriptServer, {"indexing_timeout": indexing_timeout}, interface)
        server.ls_id = LanguageServerId.TYPESCRIPT
        server.repository_root_path = "."
        monkeypatch.setattr(server, "_clear_published_diagnostics_cache", lambda: None)
        monkeypatch.setattr(server, "_create_initialize_params", dict)
        monkeypatch.setattr(server, "_activate_additional_workspaces", lambda: None)
        return server

    def test_completes_when_server_reports_no_progress(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # tsserver loads a project only once a file is opened, so a fresh server has nothing to report
        self._server(monkeypatch, _FakeTypeScriptServerInterface(), indexing_timeout=0.2).start()

    def test_restart_is_unaffected_by_indexing_interrupted_in_previous_run(self, monkeypatch: pytest.MonkeyPatch) -> None:
        is_first_run = True

        def begin_indexing_in_first_run(interface: FakeLanguageServerInterface) -> None:
            if is_first_run:
                interface.begin_work("interrupted")

        server = self._server(monkeypatch, _FakeTypeScriptServerInterface(begin_indexing_in_first_run), indexing_timeout=0.2)
        with pytest.raises(TimeoutError):
            server.start()

        is_first_run = False
        server.start()

    def test_waits_for_progress_reported_during_startup(self, monkeypatch: pytest.MonkeyPatch) -> None:
        indexing_ended = threading.Event()

        def index_in_background(interface: FakeLanguageServerInterface) -> None:
            interface.begin_work("loading")

            def end_indexing() -> None:
                indexing_ended.set()
                interface.end_work("loading")

            threading.Timer(0.2, end_indexing).start()

        self._server(monkeypatch, _FakeTypeScriptServerInterface(index_in_background), indexing_timeout=30.0).start()

        assert indexing_ended.is_set()


class TestTsserverCrashDetection:
    """oraios/serena#1814: typescript-language-server sends a $/progress "end" for the
    in-flight token as part of tearing its connection down after tsserver dies, which does not
    differ from a real completion. window/logMessage carries the crash independently; these
    tests pin that a cross-file query raises instead of returning an empty result as if it were
    complete, irrespective of when the crash occurs.
    """

    _CRASH_LOG_MESSAGE = {"type": 1, "message": "[lspserver] [tsclient] [tsserver] Exited. Code: null. Signal: SIGABRT"}

    def test_tsserver_exit_message_matches_sigabrt_line(self) -> None:
        assert TypeScriptLanguageServer._tsserver_exit_message(self._CRASH_LOG_MESSAGE) == self._CRASH_LOG_MESSAGE["message"]

    def test_tsserver_exit_message_ignores_non_error_type(self) -> None:
        # type 3 (Info) is what a clean shutdown/log line would carry, not type 1 (Error)
        msg = {"type": 3, "message": "[lspserver] [tsclient] [tsserver] Exited. Code: null. Signal: SIGABRT"}
        assert TypeScriptLanguageServer._tsserver_exit_message(msg) is None

    def test_tsserver_exit_message_ignores_unrelated_error(self) -> None:
        msg = {"type": 1, "message": "Some other tsserver error unrelated to process exit"}
        assert TypeScriptLanguageServer._tsserver_exit_message(msg) is None

    @staticmethod
    def _launched_server(interface: FakeLanguageServerInterface) -> TypeScriptLanguageServer:
        server = _bare_ts_server(TypeScriptLanguageServer, {"indexing_start_grace": 0.05}, interface)
        server._prepare_launch()
        return server

    @pytest.mark.parametrize("has_begun_indexing", [True, False])
    def test_crash_before_first_query_is_reported(self, has_begun_indexing: bool) -> None:
        interface = FakeLanguageServerInterface()
        server = self._launched_server(interface)

        server._pre_open_for_cross_file_references()
        if has_begun_indexing:
            interface.begin_work("646a4e19")
        interface.emit("window/logMessage", self._CRASH_LOG_MESSAGE)
        if has_begun_indexing:
            interface.end_work("646a4e19")

        for _ in range(2):  # the crash must be reported to every query, not only to the first one
            with pytest.raises(TypeScriptServerCrashedError, match="SIGABRT"):
                server._wait_for_cross_file_references_if_needed()

    def test_crash_during_indexing_ends_wait(self) -> None:
        interface = FakeLanguageServerInterface()
        server = self._launched_server(interface)
        server._pre_open_for_cross_file_references()
        interface.begin_work("646a4e19")

        threading.Timer(0.1, lambda: interface.emit("window/logMessage", self._CRASH_LOG_MESSAGE)).start()

        start = time.monotonic()
        with pytest.raises(TypeScriptServerCrashedError, match="SIGABRT"):
            server._wait_for_cross_file_references_if_needed()
        assert time.monotonic() - start < TypeScriptLanguageServer.INDEXING_PROGRESS_TIMEOUT / 2

    def test_crash_after_first_query_is_reported(self) -> None:
        interface = FakeLanguageServerInterface()
        server = self._launched_server(interface)
        server._wait_for_cross_file_references_if_needed()

        interface.emit("window/logMessage", self._CRASH_LOG_MESSAGE)

        with pytest.raises(TypeScriptServerCrashedError, match="SIGABRT"):
            server._wait_for_cross_file_references_if_needed()


class TestWaitForCrossFileReferences:
    """A large project's tsserver can take longer than the default grace to even start reporting
    progress, such that the first cross-file reference query races a still-loading project and
    returns incomplete results; indexing_start_grace addresses this (oraios/serena#1586).
    """

    def test_configured_grace_bounds_first_wait_only(self) -> None:
        server = _bare_ts_server(TypeScriptLanguageServer, {"indexing_start_grace": 0.05})

        for _ in range(2):
            server._pre_open_for_cross_file_references()
            start = time.monotonic()
            server._wait_for_cross_file_references_if_needed()
            # bounded by the configured 0.05s grace, not the 5.0s default
            assert time.monotonic() - start < 1.0

    def test_later_query_waits_for_newly_loaded_project(self) -> None:
        """oraios/serena#1937: a later cross-file query can open a file from a project tsserver
        has not loaded yet (e.g. a monorepo package), which must be awaited as well.
        """
        interface = FakeLanguageServerInterface()
        server = _bare_ts_server(TypeScriptLanguageServer, interface=interface)
        server._wait_for_cross_file_references_if_needed()
        interface.begin_work("tsserver/project-b-load")
        loading_ended = threading.Event()

        def end_loading() -> None:
            loading_ended.set()
            interface.end_work("tsserver/project-b-load")

        threading.Timer(0.2, end_loading).start()
        server._wait_for_cross_file_references_if_needed()

        assert loading_ended.is_set()

    def test_query_proceeds_if_indexing_does_not_end(self) -> None:
        interface = FakeLanguageServerInterface()
        server = _bare_ts_server(TypeScriptLanguageServer, {"indexing_timeout": 0.05}, interface)
        interface.begin_work("tsserver/project-b-load")

        for _ in range(2):
            server._wait_for_cross_file_references_if_needed()  # must log and return, not raise or hang


class _UnstartedSvelteCompanion(SvelteTypeScriptServer):
    """
    A Svelte companion without a process, which records the files it is asked to open.
    """

    def __init__(
        self, *, reports_progress: bool = True, reports_endless_progress: bool = False, open_error: Exception | None = None
    ) -> None:
        """
        :param reports_progress: whether opening a file leads to a report on indexing
        :param reports_endless_progress: whether opening a file starts indexing which never completes
        :param open_error: the error with which opening a file fails, if any
        """
        self._interface = FakeLanguageServerInterface()
        self.server_ready = threading.Event()
        self._progress = WorkDoneProgressTracker(cast(Any, self._interface), type(self).__name__)
        self._crash_message = None
        # a conflicting value for the TypeScript server, over which the Svelte server's setting takes precedence
        self._custom_settings = SolidLSPSettings.CustomLSSettings({"indexing_timeout": 999.0, "indexing_start_grace": 0.01})
        self.opened_files: list[str] = []
        self._reports_progress = reports_progress
        self._reports_endless_progress = reports_endless_progress
        self._open_error = open_error

    @contextmanager
    def open_file(self, relative_file_path: str, open_in_ls: bool = True) -> Iterator[LSPFileBuffer]:
        if self._open_error is not None:
            raise self._open_error
        self.opened_files.append(relative_file_path)
        if self._reports_progress:
            self._interface.begin_work("indexing", "Indexing")
            if not self._reports_endless_progress:
                self._interface.end_work("indexing")
        yield cast(LSPFileBuffer, SimpleNamespace(ref_count=1))


class TestSvelteComponentLoading:
    """The Svelte server must not start with a companion which does not know all components."""

    @staticmethod
    def _svelte_server(companion: _UnstartedSvelteCompanion, root: Path) -> SvelteLanguageServer:
        server = object.__new__(SvelteLanguageServer)
        server.repository_root_path = str(root)
        server.ls_id = LanguageServerId.SVELTE
        server._ignore_spec = pathspec.PathSpec([])
        server._custom_settings = SolidLSPSettings.CustomLSSettings({"indexing_timeout": 0.01})
        server._ts_server = companion
        return server

    def test_raises_when_indexing_times_out(self, tmp_path: Path) -> None:
        (tmp_path / "App.svelte").touch()
        server = self._svelte_server(_UnstartedSvelteCompanion(reports_endless_progress=True), tmp_path)

        with pytest.raises(TimeoutError, match="did not complete within 0s .*Indexing"):
            server._load_component_files(must_load_all=True)

    def test_waits_for_start_of_indexing_as_configured(self, tmp_path: Path) -> None:
        (tmp_path / "App.svelte").touch()
        server = self._svelte_server(_UnstartedSvelteCompanion(reports_progress=False), tmp_path)

        start_time = time.monotonic()
        server._load_component_files(must_load_all=True)

        assert time.monotonic() - start_time < TypeScriptLanguageServer.INDEXING_START_GRACE / 2

    def test_skips_broken_symlinks(self, tmp_path: Path) -> None:
        (tmp_path / "App.svelte").touch()
        try:
            (tmp_path / "Broken.svelte").symlink_to(tmp_path / "missing.svelte")
        except OSError:
            pytest.skip("symbolic links cannot be created")
        companion = _UnstartedSvelteCompanion()

        self._svelte_server(companion, tmp_path)._load_component_files(must_load_all=True)

        assert companion.opened_files == ["App.svelte"]

    def test_loads_components_outside_of_ignored_and_hidden_directories(self, tmp_path: Path) -> None:
        for directory in (".", "node_modules", ".hidden", "packages/app/.svelte-kit/generated"):
            (tmp_path / directory).mkdir(parents=True, exist_ok=True)
            (tmp_path / directory / "App.svelte").touch()
        companion = _UnstartedSvelteCompanion()

        self._svelte_server(companion, tmp_path)._load_component_files(must_load_all=True)

        assert companion.opened_files == ["App.svelte"]

    def test_error_lists_components_which_cannot_be_opened(self, tmp_path: Path) -> None:
        for i in range(15):
            (tmp_path / f"{i:02d}.svelte").touch()
        cause = RuntimeError("didOpen failed")
        server = self._svelte_server(_UnstartedSvelteCompanion(open_error=cause), tmp_path)

        with pytest.raises(CompanionPreparationError, match=r"15 component file\(s\).*00\.svelte.*09\.svelte and 5 more") as exc_info:
            server._load_component_files(must_load_all=True)

        assert exc_info.value.__cause__ is cause
