import logging
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import MagicMock

import psutil
import pytest

from serena.config.serena_config import ProjectConfig, SerenaConfig
from serena.ls_manager import LanguageServerManager, LanguageServerManagerInitialisationError
from serena.project import Project
from solidlsp.ls_config import LanguageServerId
from solidlsp.lsp_protocol_handler.lsp_types import FileChangeType
from test.conftest import project_context


@contextmanager
def _matlab_workspace(
    root: Path, library: Path, strategy: str, *, trusted: bool = False
) -> Iterator[tuple[Project, LanguageServerManager, MagicMock, MagicMock]]:
    project = Project(
        project_root=str(root),
        project_config=ProjectConfig(
            project_name="pcode",
            language_servers=[LanguageServerId.MATLAB, LanguageServerId.PYTHON],
            ls_file_system_sync_strategy=strategy,
            ignored_paths=["ignored.p"],
        ),
        serena_config=SerenaConfig(trusted_project_path_patterns=["**"] if trusted else []),
    )
    matlab, python = MagicMock(), MagicMock()
    for server, language in ((matlab, LanguageServerId.MATLAB), (python, LanguageServerId.PYTHON)):
        server.ls_id = language
        server.is_running.return_value = True
        server.get_source_fn_matcher.return_value = language.get_source_fn_matcher().copy()
        server.is_ignored_dirname.return_value = False
        server.is_ignored_path.return_value = False
        server.is_path_reserved.return_value = False
        server._abs_workspace_folders_additional = [str(library)]

    manager = LanguageServerManager({matlab.ls_id: matlab, python.ls_id: python}, None, project)
    project.language_server_manager = manager
    try:
        yield project, manager, matlab, python
    finally:
        manager.shutdown()


@pytest.mark.parametrize("strategy", ["auto", "full"])
@pytest.mark.parametrize("additional", [False, True])
def test_matlab_pcode_notifies_only_the_resolver(tmp_path: Path, strategy: str, additional: bool) -> None:
    root, library = tmp_path / "source", tmp_path / "library"
    root.mkdir()
    library.mkdir()
    target = (library if additional else root) / "gain.p"
    target.write_bytes(b"\x00\xff")

    # detect a pre-existing shadow, a new winner and a change to that winner
    with _matlab_workspace(root, library, strategy) as (project, manager, matlab, python):
        (root / "ignored.p").write_bytes(b"ignored")
        assert manager.sync_file_system_changes() == 0
        target.unlink()
        assert manager.sync_file_system_changes() == 1
        target = target.with_suffix(".P")
        target.write_bytes(b"\x00\xff")
        assert manager.sync_file_system_changes() == 1
        target.write_bytes(b"\x00\xff\xfe")
        assert manager.sync_file_system_changes() == 1
        assert manager.sync_file_system_changes() == 0
        assert project.gather_source_files() == []
        assert not project.language_backend.is_source_file(str(target), project)
        assert not matlab.get_source_fn_matcher().is_relevant_filename(target.name)
        watched = matlab.server.notify.did_change_watched_files
        assert [call.args[0]["changes"] for call in watched.call_args_list] == [
            [{"uri": target.with_suffix(".p").as_uri(), "type": FileChangeType.Deleted}],
            [{"uri": target.as_uri(), "type": FileChangeType.Created}],
            [{"uri": target.as_uri(), "type": FileChangeType.Changed}],
        ]
        python.server.notify.did_change_watched_files.assert_not_called()
        matlab.open_file.assert_not_called()
        matlab.notify_files_created.assert_not_called()
        matlab.resync_open_buffer_for_path.assert_not_called()


@pytest.mark.parametrize("strategy", ["auto", "full"])
@pytest.mark.parametrize("trusted", [True, False])
def test_matlab_pcode_aliases_change_resolution_independently(tmp_path: Path, strategy: str, trusted: bool) -> None:
    root, library = tmp_path / "source", tmp_path / "library"
    library.mkdir()
    (root / "lib").mkdir(parents=True)
    first, second = root / "lib/gain.p", root / "lib/other.p"
    first.write_bytes(b"\x00\xff")
    second.write_bytes(b"\x00\xfe")
    aliases = [root / "gain.p", library / "gain.p"]

    with _matlab_workspace(root, library, strategy, trusted=trusted) as (project, manager, matlab, python):
        for alias in aliases:
            try:
                alias.symlink_to(first)
            except OSError:
                pytest.skip("file symlinks are unavailable")
            assert manager.sync_file_system_changes() == int(trusted)
        for alias in aliases:
            alias.unlink()
            alias.symlink_to(second)
            assert manager.sync_file_system_changes() == int(trusted)
            alias.unlink()
            assert manager.sync_file_system_changes() == int(trusted)
        assert manager.sync_file_system_changes() == 0
        changes = [event for call in matlab.server.notify.did_change_watched_files.call_args_list for event in call.args[0]["changes"]]
        expected = [{"uri": path.as_uri(), "type": FileChangeType.Created} for path in aliases]
        for alias in aliases:
            expected.extend({"uri": alias.as_uri(), "type": kind} for kind in (FileChangeType.Changed, FileChangeType.Deleted))
        assert changes == (expected if trusted else [])
        assert project.gather_source_files() == []
        python.server.notify.did_change_watched_files.assert_not_called()
        matlab.open_file.assert_not_called()
        matlab.notify_files_created.assert_not_called()
        matlab.resync_open_buffer_for_path.assert_not_called()


def test_matlab_pcode_link_removal_after_language_change(tmp_path: Path) -> None:
    root, library = tmp_path / "source", tmp_path / "library"
    root.mkdir()
    library.mkdir()
    target = library / "gain.p"
    target.write_bytes(b"\x00\xff")
    alias = root / "gain.p"
    try:
        alias.symlink_to(target)
    except OSError:
        pytest.skip("file symlinks are unavailable")

    with _matlab_workspace(root, library, "auto", trusted=True) as (_, manager, _, python):
        manager.remove_language_server(LanguageServerId.MATLAB)
        alias.unlink()
        manager.update_file_change_baseline([alias])
        assert manager.sync_file_system_changes() == 0
        python.server.notify.did_change_watched_files.assert_not_called()


def _pid_alive(pid: int) -> bool:
    # Not `os.kill(pid, 0)`: that is a no-op liveness probe on POSIX, but on Windows
    # `os.kill` has no signal-0 special case and falls through to `TerminateProcess(handle,
    # 0)`, so the "check" can itself kill (or, if the pid was already recycled, terminate an
    # unrelated process) instead of only reading process-table state.
    return psutil.pid_exists(pid)


class _FakeLanguageServer:
    """Duck-typed stand-in for SolidLanguageServer: `from_languages` only calls
    `.start()`/`.is_running()`/`.stop()` on it, never isinstance-checks the object.
    """

    def __init__(self, ls_id: LanguageServerId, should_fail: bool):
        self.ls_id = ls_id
        self.should_fail = should_fail
        self.proc: subprocess.Popen | None = None
        self._running = False

    def start(self) -> "_FakeLanguageServer":
        # Mirrors SolidLanguageServer.start(): the OS subprocess is spawned as part of
        # start(), a capability/initialize() check can still raise after that process is
        # already running, and start() stops the process it just spawned before re-raising
        # (see SolidLanguageServer.start).
        self.proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(100)"])
        if self.should_fail:
            self._running = True
            self.stop()
            raise RuntimeError(f"simulated: capability assertion failed after initialize() ({self.ls_id.value})")
        self._running = True
        return self

    def is_running(self) -> bool:
        return self._running

    def save_cache(self) -> None:
        pass

    def simulate_exit_leaving_processes(self) -> None:
        """Reports the server as no longer running while its process stays alive, like the children of an exited launcher."""
        self._running = False

    def stop(self, shutdown_timeout: float = 2.0) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=shutdown_timeout)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self._running = False


class _FakeLanguageServerFactory:
    def __init__(self, fail_ids: set[LanguageServerId]):
        self.fail_ids = fail_ids
        self.created: dict[LanguageServerId, _FakeLanguageServer] = {}

    def create_language_server(self, ls_id: LanguageServerId) -> _FakeLanguageServer:
        ls = _FakeLanguageServer(ls_id, should_fail=ls_id in self.fail_ids)
        self.created[ls_id] = ls
        return ls


@pytest.fixture
def python_project(tmp_path: Path) -> Project:
    return Project(
        project_root=str(tmp_path.resolve()),
        project_config=ProjectConfig(project_name="test", language_servers=[LanguageServerId.PYTHON]),
        serena_config=SerenaConfig(),
    )


@pytest.fixture
def _cleanup_leftover_pids():
    """Belt-and-braces: kill any spawned test subprocess still alive after the test body,
    so a regression in the fix under test cannot leak a real OS process past this test.
    """
    pids: list[int] = []
    yield pids
    for pid in pids:
        try:
            psutil.Process(pid).kill()
        except psutil.NoSuchProcess:
            pass


def test_from_languages_stops_process_of_server_that_raises_after_spawning(_cleanup_leftover_pids, python_project: Project):
    """End-to-end: a language server whose `start()` spawns its OS subprocess and then raises
    (e.g. a capability assertion or an initialize() timeout firing after the process is
    already up) must not leak that process, and a sibling that started successfully must be
    stopped too since `from_languages` fails the whole batch. The failing server cleans up its
    own process (SolidLanguageServer.start()); `from_languages` is responsible only for
    stopping the siblings that succeeded.
    """
    ok_id = LanguageServerId("python")
    failing_id = LanguageServerId("rust")
    factory = _FakeLanguageServerFactory(fail_ids={failing_id})

    with pytest.raises(LanguageServerManagerInitialisationError):
        LanguageServerManager.from_languages([ok_id, failing_id], factory, project=python_project)

    time.sleep(0.3)
    pids = {ls_id: ls.proc.pid for ls_id, ls in factory.created.items() if ls.proc is not None}
    _cleanup_leftover_pids.extend(pids.values())

    assert set(pids) == {ok_id, failing_id}
    assert not _pid_alive(pids[ok_id]), "the successfully-started server's process should be stopped"
    assert not _pid_alive(pids[failing_id]), "the process spawned by the server that raised post-spawn must not leak"


class _CacheSavingLanguageServer:
    def __init__(self, ls_id: LanguageServerId):
        self.ls_id = ls_id
        self.cache_saves = 0
        self._running = False

    def start(self) -> "_CacheSavingLanguageServer":
        self._running = True
        return self

    def is_running(self) -> bool:
        return self._running

    def stop(self, shutdown_timeout: float = 2.0) -> None:
        self._running = False

    def save_cache(self) -> None:
        self.cache_saves += 1


class _CacheSavingLanguageServerFactory:
    def __init__(self) -> None:
        self.created: list[_CacheSavingLanguageServer] = []

    def create_language_server(self, ls_id: LanguageServerId) -> _CacheSavingLanguageServer:
        ls = _CacheSavingLanguageServer(ls_id)
        self.created.append(ls)
        return ls


def _manager_with_one_server(python_project: Project) -> tuple[LanguageServerManager, _CacheSavingLanguageServerFactory]:
    factory = _CacheSavingLanguageServerFactory()
    manager = LanguageServerManager.from_languages([LanguageServerId("python")], factory, project=python_project)
    return manager, factory


def test_cache_is_saved_at_most_once_per_interval_after_tool_calls(python_project: Project) -> None:
    manager, factory = _manager_with_one_server(python_project)

    for _ in range(3):
        manager.save_all_caches_if_due()

    assert factory.created[0].cache_saves == 1


def test_cache_is_saved_again_once_the_interval_has_passed(monkeypatch: pytest.MonkeyPatch, python_project: Project) -> None:
    monkeypatch.setattr(LanguageServerManager, "_CACHE_SAVE_INTERVAL", 0.05)
    manager, factory = _manager_with_one_server(python_project)
    manager.save_all_caches_if_due()

    time.sleep(0.1)
    manager.save_all_caches_if_due()

    assert factory.created[0].cache_saves == 2


def test_restart_saves_the_cache_of_the_replaced_server(python_project: Project) -> None:
    manager, factory = _manager_with_one_server(python_project)
    manager.save_all_caches_if_due()
    replaced_server = factory.created[0]
    replaced_server.stop()

    manager.restart_language_server(LanguageServerId("python"))

    assert replaced_server.cache_saves == 2


def _wait_until(condition, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return condition()


@pytest.fixture
def idle_shutdown_manager(monkeypatch: pytest.MonkeyPatch, python_project: Project):
    monkeypatch.setattr(LanguageServerManager, "_IDLE_CHECK_INTERVAL", 0.05)
    factory = _CacheSavingLanguageServerFactory()
    manager = LanguageServerManager.from_languages([LanguageServerId("python")], factory, project=python_project, idle_shutdown_timeout=0.3)
    yield manager, factory
    manager.shutdown()


def test_idle_language_server_is_stopped_with_its_cache_saved_and_restarted_on_next_use(idle_shutdown_manager) -> None:
    manager, factory = idle_shutdown_manager
    idle_server = factory.created[0]

    assert _wait_until(lambda: not idle_server.is_running())
    assert idle_server.cache_saves == 1

    restarted = manager.get_language_server("main.py")
    assert restarted is not idle_server
    assert restarted.is_running()


def test_language_server_in_use_is_not_stopped(idle_shutdown_manager) -> None:
    manager, factory = idle_shutdown_manager

    for _ in range(20):
        manager.get_language_server("main.py")
        time.sleep(0.05)

    assert len(factory.created) == 1
    assert factory.created[0].is_running()


def test_idle_time_of_a_language_server_used_while_in_use_counts_from_the_end_of_the_use(idle_shutdown_manager) -> None:
    manager, factory = idle_shutdown_manager

    with manager.in_use():
        next(manager.iter_language_servers())
        time.sleep(1.0)
    time.sleep(0.15)

    assert factory.created[0].is_running()
    assert _wait_until(lambda: not factory.created[0].is_running())


def test_saving_caches_does_not_restart_an_idle_stopped_language_server(idle_shutdown_manager) -> None:
    manager, factory = idle_shutdown_manager
    assert _wait_until(lambda: not factory.created[0].is_running())

    manager.save_all_caches()

    assert len(factory.created) == 1


@pytest.mark.python
class TestProjectLanguageServerIdleShutdown:
    """Tests for the idle shutdown timeout a project applies to its language servers (global setting and project override)."""

    @pytest.fixture(autouse=True)
    def _short_idle_check_interval(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(LanguageServerManager, "_IDLE_CHECK_INTERVAL", 0.05)

    @staticmethod
    def _has_running_language_server(project: Project) -> bool:
        return next(project.get_language_server_manager_or_raise().iter_running_language_servers(), None) is not None

    @pytest.mark.parametrize(("global_minutes", "project_minutes"), [(0.01, None), (15, 0.01)])
    def test_idle_shutdown_after_configured_minutes(self, global_minutes: float, project_minutes: float | None) -> None:
        with project_context(LanguageServerId.PYTHON) as project:
            project.serena_config.ls_idle_shutdown_minutes = global_minutes
            project.project_config.ls_idle_shutdown_minutes = project_minutes
            manager = project.create_language_server_manager()

            # 0.01 minutes must allow at least 0.6 seconds of idle time after the last use
            start = time.monotonic()
            manager.get_language_server("main.py")
            assert _wait_until(lambda: not self._has_running_language_server(project), timeout=30)
            assert time.monotonic() - start >= 0.6

    def test_project_timeout_of_zero_keeps_language_servers_running_despite_global_setting(self) -> None:
        with project_context(LanguageServerId.PYTHON) as project:
            project.serena_config.ls_idle_shutdown_minutes = 0.005
            project.project_config.ls_idle_shutdown_minutes = 0
            project.create_language_server_manager()

            time.sleep(1.0)

            assert self._has_running_language_server(project)


@dataclass
class _ManagerWithExitedServer:
    """A manager whose single language server is no longer running but still has a live process."""

    manager: LanguageServerManager
    factory: _FakeLanguageServerFactory
    ls_id: LanguageServerId
    exited: _FakeLanguageServer
    exited_proc: subprocess.Popen


@pytest.fixture
def manager_with_exited_server(_cleanup_leftover_pids, python_project: Project) -> _ManagerWithExitedServer:
    ls_id = LanguageServerId("python")
    factory = _FakeLanguageServerFactory(fail_ids=set())
    manager = LanguageServerManager.from_languages([ls_id], factory, project=python_project)
    exited = factory.created[ls_id]
    assert exited.proc is not None
    _cleanup_leftover_pids.append(exited.proc.pid)
    exited.simulate_exit_leaving_processes()
    return _ManagerWithExitedServer(manager, factory, ls_id, exited, exited.proc)


def test_restart_stops_previous_instance_whose_processes_outlive_it(manager_with_exited_server, _cleanup_leftover_pids):
    """A language server that is no longer running may still have processes alive (e.g. children of
    an exited launcher); restarting it must release them rather than leak them.
    """
    m = manager_with_exited_server

    m.manager.restart_language_server(m.ls_id)

    restarted = m.factory.created[m.ls_id]
    assert restarted is not m.exited
    assert restarted.proc is not None
    _cleanup_leftover_pids.append(restarted.proc.pid)
    assert m.exited_proc.poll() is not None, "the previous instance's surviving process should be stopped"


def test_shutdown_releases_processes_of_exited_server_without_restarting_it(manager_with_exited_server):
    m = manager_with_exited_server

    m.manager.shutdown()

    assert m.factory.created[m.ls_id] is m.exited, "an exited server should not be restarted only to be stopped"
    assert m.exited_proc.poll() is not None, "the exited server's surviving process should be stopped"


def test_file_change_notifier_tracks_external_extensionless_shebang_scripts(tmp_path):
    from contextlib import nullcontext
    from pathlib import Path

    from serena.config.serena_config import LanguageServerFileSystemSyncStrategy
    from serena.ls_manager import LanguageServerFileChangeNotifier
    from solidlsp.ls_config import FilenameMatcher

    proj_root = tmp_path / "proj"
    proj_root.mkdir()
    ext_root = tmp_path / "ext_scripts"
    ext_root.mkdir()
    shebang_script = ext_root / "run_check"
    shebang_script.write_text("#!/usr/bin/env python3\nprint('v1')\n", encoding="utf-8")

    matcher = FilenameMatcher(".py", shebang_interpreters=("python", "python3"))
    ls_mock = MagicMock()
    ls_mock.is_running.return_value = True
    ls_mock.repository_root_path = str(proj_root)
    ls_mock.get_source_fn_matcher.return_value = matcher
    ls_mock.is_ignored_dirname.return_value = False
    ls_mock.is_ignored_path.return_value = False
    ls_mock.is_path_reserved.return_value = False
    ls_mock._abs_workspace_folders_additional = [str(ext_root)]
    ls_mock.open_file.return_value = nullcontext()

    project = MagicMock()
    project.project_root = str(proj_root)
    project.ls_file_system_sync_strategy = LanguageServerFileSystemSyncStrategy.FULL
    project.is_trusted.return_value = True
    project.is_ignored_path.return_value = False
    project.gather_source_files.return_value = []

    ls_mgr = MagicMock()
    ls_mgr.iter_configured_language_servers.return_value = [ls_mock]
    ls_mgr.iter_running_language_servers.return_value = [ls_mock]

    notifier = LanguageServerFileChangeNotifier(project, ls_mgr, initial_poll=True)
    assert notifier._freshness_last_seen_stats is not None
    tracked_paths = {entry.lexical_path for entry in notifier._freshness_last_seen_stats.values()}
    assert Path(shebang_script).resolve() in {p.resolve() for p in tracked_paths}

    # Creating a new extensionless shebang script under external root triggers sync notification
    new_script = ext_root / "deploy_tool"
    new_script.write_text("#!/usr/bin/env python3\nprint('new')\n", encoding="utf-8")
    events_count = notifier.poll_and_notify()
    assert events_count == 1
    ls_mock.notify_files_created.assert_called_once()


def test_configured_server_iteration_preserves_external_baseline_without_restarting_idle_server(idle_shutdown_manager, tmp_path) -> None:
    manager, factory = idle_shutdown_manager
    assert _wait_until(lambda: not factory.created[0].is_running())

    configured = list(manager.iter_configured_language_servers())
    running = list(manager.iter_running_language_servers())
    assert configured == [factory.created[0]]
    assert running == []
    assert len(factory.created) == 1


def test_none_sync_strategy_serializes_external_events_and_skips_reserved_paths(tmp_path) -> None:
    from serena.config.serena_config import LanguageServerFileSystemSyncStrategy
    from serena.ls_manager import LanguageServerFileChangeEvent, LanguageServerFileChangeNotifier
    from solidlsp.lsp_protocol_handler.lsp_types import FileChangeType

    target = tmp_path / "reserved.m"
    target.write_text("x = 1;\n", encoding="utf-8")

    ls_mock = MagicMock()
    ls_mock.is_running.return_value = True
    ls_mock.is_path_reserved.return_value = True

    project = MagicMock()
    project.project_root = str(tmp_path)
    project.ls_file_system_sync_strategy = LanguageServerFileSystemSyncStrategy.NONE

    ls_mgr = MagicMock()
    ls_mgr.iter_configured_language_servers.return_value = [ls_mock]
    ls_mgr.iter_running_language_servers.return_value = [ls_mock]

    notifier = LanguageServerFileChangeNotifier(project, ls_mgr, initial_poll=True)

    # notify_external_events blocks while _poll_lock is held and skips reserved paths once released
    finished = threading.Event()
    notifier._poll_lock.acquire()
    try:
        worker = threading.Thread(
            target=lambda: (
                notifier.notify_external_events([LanguageServerFileChangeEvent("reserved.m", FileChangeType.Created)]),
                finished.set(),
            )
        )
        worker.start()
        assert not finished.wait(timeout=0.05)
    finally:
        notifier._poll_lock.release()
    assert finished.wait(timeout=2.0)
    worker.join(timeout=2.0)
    ls_mock.server.notify.did_change_watched_files.assert_not_called()


def test_ls_code_editor_create_file_handles_empty_or_unsuitable_ls_without_waking_idle_server(tmp_path) -> None:
    from serena.code_editor import LanguageServerCodeEditor
    from serena.config.serena_config import LineEnding

    (tmp_path / "README.md").write_bytes(b"old\n")
    project = MagicMock()
    project.project_root = str(tmp_path)
    project.project_config.encoding = "utf-8"
    project.line_ending = LineEnding.NATIVE
    project.language_backend.is_external_path.return_value = False

    ls_mgr = MagicMock()
    ls_mgr.has_suitable_ls_for_file.return_value = False
    retriever = MagicMock()
    retriever.project = project
    retriever.get_ls_manager.return_value = ls_mgr

    editor = LanguageServerCodeEditor(retriever)
    editor.create_file("README.md", "updated\n")

    assert (tmp_path / "README.md").read_bytes() == b"updated\n"
    retriever.get_language_server.assert_not_called()
    ls_mgr.send_project_file_events.assert_not_called()


def test_remove_releases_processes_of_exited_server(manager_with_exited_server):
    m = manager_with_exited_server

    m.manager.remove_language_server(m.ls_id)

    assert m.exited_proc.poll() is not None, "the removed server's surviving process should be stopped"


def test_file_system_sync_logs_elapsed_time(caplog: pytest.LogCaptureFixture, python_project: Project) -> None:
    manager = LanguageServerManager({}, _FakeLanguageServerFactory(set()), python_project)

    with caplog.at_level(logging.INFO, logger="serena.ls_manager"):
        manager.sync_file_system_changes()

    assert any("synchronization" in message and "seconds" in message for message in caplog.messages)


def test_shutdown_prevents_respawning_language_servers(python_project: Project) -> None:
    from solidlsp.ls_config import LanguageServerId

    ls_mock = MagicMock()
    ls_mock.ls_id = LanguageServerId.PYTHON
    ls_mock.is_running.return_value = False
    factory = _FakeLanguageServerFactory(set())
    manager = LanguageServerManager({LanguageServerId.PYTHON: ls_mock}, factory, python_project)

    manager.shutdown()

    assert list(manager.iter_language_servers()) == []
    with pytest.raises(RuntimeError, match="shut down"):
        manager.restart_language_server(LanguageServerId.PYTHON)
    with pytest.raises(RuntimeError, match="shut down"):
        manager._ensure_functional_ls(ls_mock)
