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
from solidlsp.settings import SolidLSPSettings


def _bare_ts_server(cls: type[TypeScriptLanguageServer], custom_settings: dict | None = None) -> TypeScriptLanguageServer:
    """Create an instance without running __init__ (no process, no repo scan), setting only the
    state the timeout machinery touches; same technique as test_rename_didopen.py.
    """
    server = object.__new__(cls)
    server.server_ready = threading.Event()
    server._progress_lock = threading.Lock()
    server._active_progress_tokens = set()
    server._indexing_complete = threading.Event()
    server._indexing_complete.set()  # mirrors __init__: initially no active work
    server._crash_message = None  # mirrors __init__: no crash observed yet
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
        server.expect_indexing()
        server._active_progress_tokens.add("indexing-1")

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
        server = _bare_ts_server(SvelteTypeScriptServer)
        server.expect_indexing()
        server._active_progress_tokens.add("initializing-js-ts-features")

        with pytest.raises(TimeoutError) as exc_info:
            server._handle_project_indexing_timeout(120.0)

        message = str(exc_info.value)
        assert "did not complete within 120s" in message
        assert "complete=False" in message
        assert "initializing-js-ts-features" in message

    def test_companion_timeout_defaults_are_raised(self) -> None:
        server = _bare_ts_server(SvelteTypeScriptServer)
        assert server._get_server_ready_timeout() == 30.0
        assert server._get_indexing_timeout() == 120.0


class _FakeTypeScriptTransport:
    """In-memory replacement for the LSP transport, whose server becomes ready as soon as it is initialized."""

    def __init__(self, on_initialized: Callable[["_FakeTypeScriptTransport"], None] = lambda transport: None) -> None:
        """
        :param on_initialized: the server's additional behaviour upon being initialized (e.g. reporting progress)
        """
        self._on_initialized = on_initialized
        self._handlers: dict[str, Callable[[Any], Any]] = {}
        self.send = SimpleNamespace(initialize=lambda params: {"capabilities": self._CAPABILITIES})
        self.notify = SimpleNamespace(initialized=self._handle_initialized)

    _CAPABILITIES = {
        "textDocumentSync": 2,
        "completionProvider": {"triggerCharacters": [".", '"', "'", "/", "@", "<"], "resolveProvider": True},
    }

    def start(self) -> None:
        pass

    def on_request(self, method: str, handler: Callable[[Any], Any]) -> None:
        self._handlers[method] = handler

    def on_notification(self, method: str, handler: Callable[[Any], Any]) -> None:
        self._handlers[method] = handler

    def emit(self, method: str, params: dict) -> None:
        self._handlers[method](params)

    def _handle_initialized(self, params: dict) -> None:
        self._on_initialized(self)
        self.emit("$/typescriptVersion", {"version": "5.9.3", "source": "bundled"})


class TestStartup:
    """Start-up waits for the project loading which the server reports, and only for that."""

    @staticmethod
    def _server(monkeypatch: pytest.MonkeyPatch, transport: _FakeTypeScriptTransport, indexing_timeout: float) -> TypeScriptLanguageServer:
        # the strict companion turns an unjustified wait into an error
        server = _bare_ts_server(SvelteTypeScriptServer, {"indexing_timeout": indexing_timeout})
        server.initialize_searcher_command_available = threading.Event()
        server.server = cast(Any, transport)
        monkeypatch.setattr(server, "_create_initialize_params", dict)
        monkeypatch.setattr(server, "_activate_additional_workspaces", lambda: None)
        return server

    def test_completes_when_server_reports_no_progress(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # tsserver loads a project only once a file is opened, so a fresh server has nothing to report
        self._server(monkeypatch, _FakeTypeScriptTransport(), indexing_timeout=0.2)._start_server()

    def test_restart_is_unaffected_by_indexing_interrupted_in_previous_run(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def begin_indexing(transport: _FakeTypeScriptTransport) -> None:
            transport.emit("$/progress", {"token": "interrupted", "value": {"kind": "begin"}})

        server = self._server(monkeypatch, _FakeTypeScriptTransport(begin_indexing), indexing_timeout=0.2)
        with pytest.raises(TimeoutError):
            server._start_server()

        server.server = cast(Any, _FakeTypeScriptTransport())
        server._start_server()

    def test_waits_for_progress_reported_during_startup(self, monkeypatch: pytest.MonkeyPatch) -> None:
        indexing_ended = threading.Event()

        def index_in_background(transport: _FakeTypeScriptTransport) -> None:
            transport.emit("$/progress", {"token": "loading", "value": {"kind": "begin"}})

            def end_indexing() -> None:
                indexing_ended.set()
                transport.emit("$/progress", {"token": "loading", "value": {"kind": "end"}})

            threading.Timer(0.2, end_indexing).start()

        self._server(monkeypatch, _FakeTypeScriptTransport(index_in_background), indexing_timeout=30.0)._start_server()

        assert indexing_ended.is_set()


class TestWaitForIndexingStartOrCompletion:
    def test_returns_false_when_active_progress_never_completes(self) -> None:
        server = _bare_ts_server(TypeScriptLanguageServer)
        server.expect_indexing()
        server._active_progress_tokens.add("stuck-progress")

        assert server._wait_for_indexing_start_or_completion(timeout=0.1, start_grace=0.0) is False

    def test_treats_absent_progress_as_ready(self) -> None:
        server = _bare_ts_server(TypeScriptLanguageServer)
        server.expect_indexing()

        assert server._wait_for_indexing_start_or_completion(timeout=30.0, start_grace=0.0) is True
        assert server._indexing_complete.is_set()

    def test_returns_immediately_when_no_indexing_expected(self) -> None:
        # _indexing_complete is initially set; a long grace must not block in that case
        server = _bare_ts_server(TypeScriptLanguageServer)

        start = time.monotonic()
        assert server._wait_for_indexing_start_or_completion(timeout=30.0, start_grace=30.0) is True
        # must return via the early is_set() check, not sit out the 30s grace; the path is
        # pure in-memory, so a 10s bound cannot flake on a slow runner
        assert time.monotonic() - start < 10.0

    def test_returns_true_when_progress_completes(self) -> None:
        server = _bare_ts_server(TypeScriptLanguageServer)
        server.expect_indexing()
        server._active_progress_tokens.add("indexing-1")

        def finish_indexing() -> None:
            with server._progress_lock:
                server._active_progress_tokens.clear()
            server._indexing_complete.set()

        timer = threading.Timer(0.05, finish_indexing)
        timer.start()
        try:
            # both timer orderings pass: an early fire takes the absent-progress branch,
            # which sets the event itself, while a late fire wakes Event.wait; ordering
            # cannot flake this test. It fails only if the spawned thread does not run
            # within the 30s ceiling, which means the runner is hung.
            assert server._wait_for_indexing_start_or_completion(timeout=30.0, start_grace=0.0) is True
        finally:
            timer.cancel()


class TestTsserverCrashDetection:
    """oraios/serena#1814: typescript-language-server sends a $/progress "end" for the
    in-flight token as part of tearing its connection down after tsserver dies, which
    _wait_for_indexing_start_or_completion previously could not distinguish from a real
    completion: find_referencing_symbols returned {} with isError: false instead of
    surfacing the crash. window/logMessage does carry the crash independently; these
    tests drive the exact begin/crash-log/end sequence from the reporter's log and pin
    that every wait path now raises instead of reporting silent success.
    """

    def test_tsserver_exit_message_matches_sigabrt_line(self) -> None:
        msg = {"type": 1, "message": "[lspserver] [tsclient] [tsserver] Exited. Code: null. Signal: SIGABRT"}
        assert TypeScriptLanguageServer._tsserver_exit_message(msg) == msg["message"]

    def test_tsserver_exit_message_ignores_non_error_type(self) -> None:
        # type 3 (Info) is what a clean shutdown/log line would carry, not type 1 (Error)
        msg = {"type": 3, "message": "[lspserver] [tsclient] [tsserver] Exited. Code: null. Signal: SIGABRT"}
        assert TypeScriptLanguageServer._tsserver_exit_message(msg) is None

    def test_tsserver_exit_message_ignores_unrelated_error(self) -> None:
        msg = {"type": 1, "message": "Some other tsserver error unrelated to process exit"}
        assert TypeScriptLanguageServer._tsserver_exit_message(msg) is None

    def test_raise_if_crashed_is_a_noop_when_no_crash_observed(self) -> None:
        server = _bare_ts_server(TypeScriptLanguageServer)
        server._raise_if_crashed()  # must not raise

    def test_raise_if_crashed_raises_with_recorded_message(self) -> None:
        server = _bare_ts_server(TypeScriptLanguageServer)
        server._crash_message = "tsserver exited abnormally: [tsserver] Exited. Code: null. Signal: SIGABRT"

        with pytest.raises(TypeScriptServerCrashedError, match="SIGABRT"):
            server._raise_if_crashed()

    def test_wait_for_indexing_raises_when_progress_end_follows_a_crash(self) -> None:
        """Drives the reporter's exact sequence: $/progress begin, the SIGABRT window/logMessage,
        then $/progress end (teardown), the same "end" that previously read as success.
        """
        server = _bare_ts_server(TypeScriptLanguageServer)
        server.expect_indexing()
        server._active_progress_tokens.add("646a4e19")

        # window/logMessage handler's effect: record the crash independently of progress state
        server._crash_message = "tsserver exited abnormally: [tsserver] Exited. Code: null. Signal: SIGABRT"
        # $/progress end (teardown): drains the token and sets indexing_complete, exactly as a
        # real completion would
        server._active_progress_tokens.discard("646a4e19")
        server._indexing_complete.set()

        with pytest.raises(TypeScriptServerCrashedError, match="SIGABRT"):
            server.wait_for_indexing(timeout=1.0)

    def test_wait_for_indexing_returns_true_on_clean_completion(self) -> None:
        """Same $/progress begin/end shape as the crash test, without a crash message: must still
        return True, not regress the ordinary success path.
        """
        server = _bare_ts_server(TypeScriptLanguageServer)
        server.expect_indexing()
        server._active_progress_tokens.add("646a4e19")
        server._active_progress_tokens.discard("646a4e19")
        server._indexing_complete.set()

        assert server.wait_for_indexing(timeout=1.0) is True

    def test_wait_for_indexing_start_or_completion_raises_via_early_is_set_branch(self) -> None:
        """Covers the early "if self._indexing_complete.is_set(): return True" branch, which is
        reached (not the tail wait_for_indexing() call) when begin+crash+end all land before the
        first poll iteration observes an active token.
        """
        server = _bare_ts_server(TypeScriptLanguageServer)
        server.expect_indexing()
        server._crash_message = "tsserver exited abnormally: [tsserver] Exited. Code: null. Signal: SIGABRT"
        server._indexing_complete.set()  # progress already drained by the time we start waiting

        with pytest.raises(TypeScriptServerCrashedError, match="SIGABRT"):
            server._wait_for_indexing_start_or_completion(timeout=1.0, start_grace=1.0)

    def test_wait_for_indexing_start_or_completion_raises_via_absent_progress_branch(self) -> None:
        """Covers the "treat absent progress as ready" branch: no active token observed within the
        start grace, but a crash was already recorded.
        """
        server = _bare_ts_server(TypeScriptLanguageServer)
        server.expect_indexing()
        server._crash_message = "tsserver exited abnormally: [tsserver] Exited. Code: null. Signal: SIGABRT"

        with pytest.raises(TypeScriptServerCrashedError, match="SIGABRT"):
            server._wait_for_indexing_start_or_completion(timeout=1.0, start_grace=0.05)

    def test_wait_for_cross_file_references_propagates_the_crash(self) -> None:
        """The actual call path find_referencing_symbols drives (ls.py's SymbolLocationRequest.execute
        calls this with no surrounding try/except) must raise, not silently log "indexing complete"
        and let the caller receive an empty result.
        """
        server = _bare_ts_server(TypeScriptLanguageServer)
        server._has_waited_for_cross_file_references = False
        server.expect_indexing()
        server._crash_message = "tsserver exited abnormally: [tsserver] Exited. Code: null. Signal: SIGABRT"

        with pytest.raises(TypeScriptServerCrashedError, match="SIGABRT"):
            server._wait_for_cross_file_references_if_needed()

        # the crash must be reported, not swallowed into a false "we've already waited" state
        assert server._has_waited_for_cross_file_references is False

    def test_wait_for_cross_file_references_raises_after_the_latch_when_a_crash_was_observed(self) -> None:
        """A crash observed after the first query has latched _has_waited_for_cross_file_references
        must still surface on the next query. The latch skips the wait, and the wait is the only
        place that checks _crash_message, so without a check here tsserver's teardown $/progress
        "end" leaves nothing to raise and find_referencing_symbols returns {} with isError false.
        """
        server = _bare_ts_server(TypeScriptLanguageServer)
        server._has_waited_for_cross_file_references = True
        server._crash_message = "tsserver exited abnormally: [tsserver] Exited. Code: null. Signal: SIGKILL"

        with pytest.raises(TypeScriptServerCrashedError, match="SIGKILL"):
            server._wait_for_cross_file_references_if_needed()


class TestWaitForCrossFileReferencesUsesConfiguredGrace:
    """The actual find-references call path (not just the helper in isolation) must honor
    indexing_start_grace: this is the mechanism behind oraios/serena#1586, where a large
    project's tsserver takes longer than the (previously hardcoded, unconfigurable) grace to
    even start reporting progress, so the first cross-file reference query silently races a
    still-loading project and returns incomplete results.
    """

    def test_configured_grace_bounds_the_real_call_path(self) -> None:
        server = _bare_ts_server(TypeScriptLanguageServer, {"indexing_start_grace": 0.05})
        server._has_waited_for_cross_file_references = False
        server.expect_indexing()  # mirrors _pre_open_for_cross_file_references having already run

        start = time.monotonic()
        server._wait_for_cross_file_references_if_needed()
        elapsed = time.monotonic() - start

        assert server._has_waited_for_cross_file_references is True
        # bounded by the configured 0.05s grace, not the 5.0s default (let alone the old 2.0s one)
        assert elapsed < 1.0

    def test_second_call_is_a_noop_regardless_of_grace(self) -> None:
        server = _bare_ts_server(TypeScriptLanguageServer, {"indexing_start_grace": 0.05})
        server._has_waited_for_cross_file_references = True

        start = time.monotonic()
        server._wait_for_cross_file_references_if_needed()
        assert time.monotonic() - start < 0.1

    def test_second_call_drains_a_progress_token_already_in_flight(self) -> None:
        """oraios/serena#1937: a later cross-file query can open a file from a project tsserver
        has not loaded yet (e.g. a monorepo package), starting a fresh $/progress cycle. The
        once-only latch must not let that query return while the fresh token is still active.
        """
        server = _bare_ts_server(TypeScriptLanguageServer, {"indexing_start_grace": 0.05})
        server._has_waited_for_cross_file_references = True
        server._active_progress_tokens.add("tsserver/project-b-load")
        server._indexing_complete.clear()

        def _drain_shortly() -> None:
            time.sleep(0.2)
            with server._progress_lock:
                server._active_progress_tokens.discard("tsserver/project-b-load")
                server._indexing_complete.set()

        threading.Thread(target=_drain_shortly, daemon=True).start()

        start = time.monotonic()
        server._wait_for_cross_file_references_if_needed()
        elapsed = time.monotonic() - start

        # proves the wait actually blocked for the still-active token, not a fast no-op return
        assert elapsed >= 0.15
        assert server._active_progress_tokens == set()

    def test_second_call_proceeds_on_timeout_while_a_token_never_drains(self) -> None:
        server = _bare_ts_server(TypeScriptLanguageServer, {"indexing_timeout": 0.05})
        server._has_waited_for_cross_file_references = True
        server._active_progress_tokens.add("tsserver/project-b-load")
        server._indexing_complete.clear()

        server._wait_for_cross_file_references_if_needed()  # must log and return, not raise or hang

        assert server._active_progress_tokens == {"tsserver/project-b-load"}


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
        self.server_ready = threading.Event()
        self._progress_lock = threading.Lock()
        self._active_progress_tokens = set()
        self._indexing_complete = threading.Event()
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
        with self._progress_lock:
            if self._reports_endless_progress:
                self._active_progress_tokens.add("stuck-progress")
            elif self._reports_progress:
                self._indexing_complete.set()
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

        with pytest.raises(TimeoutError, match="did not complete within 0s .*stuck-progress"):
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
