# SPDX-License-Identifier: GPL-3.0-or-later
"""Observable synchronization behavior with real files and recording language servers."""

import os
import struct
import sys
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Event
from unittest.mock import MagicMock

import pytest

from serena.config.serena_config import ProjectConfig, SerenaConfig
from serena.ls_manager import LanguageServerFileChangeEvent, LanguageServerManager
from serena.project import Project
from solidlsp import SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig, LanguageServerId

if sys.platform == "win32":
    from serena.ntfs import NtfsJournal, VolumeChanges
from solidlsp.lsp_protocol_handler.lsp_types import FileChangeType

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows NTFS change detection")


def _server(*external: Path) -> MagicMock:
    server = MagicMock()
    server.is_running.return_value = True
    server.ls_id = LanguageServerId.PYTHON
    server._abs_workspace_folders_additional = [str(path) for path in external]
    server.is_path_reserved.return_value = False
    server.is_ignored_dirname.return_value = False
    server.is_ignored_path.return_value = False
    server.get_source_fn_matcher.return_value = LanguageServerId.PYTHON.get_source_fn_matcher()
    return server


@contextmanager
def _workspace(
    root: Path,
    *servers: MagicMock | SolidLanguageServer,
    trusted: bool = True,
    strategy: str = "auto",
    ignored: tuple[str, ...] = (),
    factory: MagicMock | None = None,
) -> Iterator[LanguageServerManager]:
    project = Project(
        project_root=str(root),
        project_config=ProjectConfig(
            project_name="sync",
            language_servers=[LanguageServerId.PYTHON],
            ls_file_system_sync_strategy=strategy,
            ignored_paths=list(ignored),
        ),
        serena_config=SerenaConfig(trusted_project_path_patterns=["**"] if trusted else []),
    )
    manager = LanguageServerManager({s.ls_id: s for s in servers}, factory, project)
    project.language_server_manager = manager
    try:
        yield manager
    finally:
        manager.shutdown()


def _events(server: MagicMock | SolidLanguageServer) -> list[tuple[str, FileChangeType]]:
    notify = getattr(server.server.notify, "did_change_watched_files")
    return [(e["uri"], e["type"]) for call in notify.call_args_list for e in call.args[0]["changes"]]


def test_open_across_discovery_and_reset(tmp_path: Path) -> None:
    source = tmp_path / "caller.py"
    source.write_text("x = 0\n")
    server = _server()
    with source.open("rb"):
        with source.open("ab") as writer:
            writer.write(b"# first\n")
        with _workspace(tmp_path, server) as manager:
            for i in range(5):
                with source.open("ab") as writer:
                    writer.write(b"# another\n")
                if i == 2:
                    manager.reset_file_change_baseline()
                assert manager.sync_file_system_changes() == 1
                assert manager.sync_file_system_changes() == 0
    assert _events(server) == [(source.as_uri(), FileChangeType.Changed)] * 5


def test_rename_new_subtree_replacement_and_hard_links(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    source = root / "caller.py"
    source.write_text("x = 1")
    outside = tmp_path / "outside.py"
    os.link(source, outside)
    server = _server()
    with _workspace(root, server) as manager:
        outside.write_text("x = 100")
        assert manager.sync_file_system_changes() == 1
        replacement = tmp_path / "replacement"
        replacement.write_text("variable = 10")
        replacement.replace(source)
        assert manager.sync_file_system_changes() == 1
        folder = root / "nested"
        folder.mkdir()
        new = folder / "new.py"
        new.write_text("pass")
        assert manager.sync_file_system_changes() == 1
        renamed = root / "NESTED"
        folder.rename(renamed)
        assert manager.sync_file_system_changes() == 2
        renamed.rename(tmp_path / "removed")
        assert manager.sync_file_system_changes() == 1
        assert manager.sync_file_system_changes() == 0
    assert _events(server) == [
        (source.as_uri(), FileChangeType.Changed),
        (source.as_uri(), FileChangeType.Changed),
        (new.as_uri(), FileChangeType.Created),
        (new.as_uri(), FileChangeType.Deleted),
        ((renamed / new.name).as_uri(), FileChangeType.Created),
        ((renamed / new.name).as_uri(), FileChangeType.Deleted),
    ]


@pytest.mark.parametrize("trusted", [True, False])
def test_nested_roots_and_retargeted_junction(tmp_path: Path, trusted: bool) -> None:
    import _winapi

    root = tmp_path / "project"
    root.mkdir()
    external = tmp_path / "sdk"
    v1 = external / "v1"
    v1.mkdir(parents=True)
    v2 = tmp_path / "v2"
    v2.mkdir()
    (v1 / "caller.py").write_text("a=1")
    (v2 / "next.py").write_text("a=2")
    current = tmp_path / "current"
    link = root / "lib"
    _winapi.CreateJunction(str(v1), str(current))
    _winapi.CreateJunction(str(current), str(link))
    _winapi.CreateJunction(str(root), str(v2 / "cycle"))
    server, other = _server(external), _server(v1)
    other.ls_id = LanguageServerId.MATLAB
    with _workspace(root, server, other, trusted=trusted) as manager:
        (v1 / "caller.py").write_text("a = 123")
        assert manager.sync_file_system_changes() == 1
        current.rmdir()
        _winapi.CreateJunction(str(v2), str(current))
        assert manager.sync_file_system_changes() == (3 if trusted else 0)
        assert manager.sync_file_system_changes() == 0
        (v2 / "next.py").write_text("a = 54")
        assert manager.sync_file_system_changes() == (1 if trusted else 0)
    assert _events(other) == _events(server)
    assert _events(server)[0] == (((link if trusted else v1) / "caller.py").as_uri(), FileChangeType.Changed)


def test_external_write_during_delivery_and_reserved_file(tmp_path: Path) -> None:
    source = tmp_path / "caller.py"
    source.write_text("one")
    server = _server()
    with _workspace(tmp_path, server) as manager:
        source.write_text("two new")
        server.server.notify.did_change_watched_files.side_effect = lambda params: source.write_text("three")
        manager.send_project_file_events([LanguageServerFileChangeEvent(source.name, FileChangeType.Changed)])
        server.server.notify.did_change_watched_files.side_effect = None
        server.is_path_reserved.return_value = True
        assert manager.sync_file_system_changes() == 0
        server.is_path_reserved.return_value = False
        assert manager.sync_file_system_changes() == 1
        assert manager.sync_file_system_changes() == 0
    assert _events(server) == [(source.as_uri(), FileChangeType.Changed)] * 2


def test_retry_failed_recipient_before_recreation(tmp_path: Path) -> None:
    source = tmp_path / "caller.py"
    source.write_text("old")
    first, second = _server(), _server()
    second.ls_id = LanguageServerId.MATLAB
    second.server.notify.did_change_watched_files.side_effect = [OSError("not delivered"), None, None]
    with _workspace(tmp_path, first, second) as manager:
        source.unlink()
        with pytest.raises(OSError, match="not delivered"):
            manager.sync_file_system_changes()
        source.write_text("new")
        assert manager.sync_file_system_changes() == 1
        assert manager.sync_file_system_changes() == 0
    assert _events(first) == [(source.as_uri(), FileChangeType.Deleted), (source.as_uri(), FileChangeType.Created)]
    assert _events(second)[1:] == _events(first)


@pytest.mark.parametrize("strategy", ["full", "auto"])
def test_reconfigure_preserves_edits_without_announcing_language_changes(tmp_path: Path, strategy: str) -> None:
    source = tmp_path / "main.py"
    source.write_text("pass")
    (tmp_path / "library.m").write_text("a = 1")
    server, matlab = _server(), _server()
    matlab.ls_id = LanguageServerId.MATLAB
    matlab.get_source_fn_matcher.return_value = LanguageServerId.MATLAB.get_source_fn_matcher()
    with _workspace(tmp_path, server, matlab, strategy=strategy) as manager:
        source.write_text("def changed(): pass")
        manager.remove_language_server(LanguageServerId.MATLAB)
        manager.reset_file_change_baseline()
        assert manager.sync_file_system_changes() == 1
        assert manager.sync_file_system_changes() == 0
    assert _events(server) == [(source.as_uri(), FileChangeType.Changed)]


def test_overlapping_save_and_queries(tmp_path: Path) -> None:
    source = tmp_path / "first.py"
    source.write_text("pass")
    later = tmp_path / "later.py"
    server = _server()
    started, resume = Event(), Event()

    def pause(params: dict) -> None:
        started.set()
        assert resume.wait(10)

    with _workspace(tmp_path, server) as manager, ThreadPoolExecutor(max_workers=2) as queries:
        source.write_text("value = 1")
        server.server.notify.did_change_watched_files.side_effect = pause
        first = queries.submit(manager.sync_file_system_changes)
        assert started.wait(10)
        try:
            source.write_text("value = 10000")
            later.write_text("pass")
            second = queries.submit(manager.sync_file_system_changes)
        finally:
            resume.set()
        assert first.result() == 1
        assert second.result() == 2
        assert manager.sync_file_system_changes() == 0
    assert _events(server) == [
        (source.as_uri(), FileChangeType.Changed),
        (later.as_uri(), FileChangeType.Created),
        (source.as_uri(), FileChangeType.Changed),
    ]


@pytest.mark.parametrize("reason", ["unavailable", "journal discontinuity", "incomplete journal interval", "journal backlog"])
def test_recovery_retains_old_view_and_held_writer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str) -> None:
    source = tmp_path / "source.py"
    source.write_text("a = 1")
    removed = tmp_path / "removed.py"
    removed.write_text("a = 2")
    server = _server()
    if reason == "unavailable":
        monkeypatch.setattr(NtfsJournal, "open", lambda path: None)
    with source.open("rb"), _workspace(tmp_path, server) as manager:
        with monkeypatch.context() as scoped:
            if reason != "unavailable":
                scoped.setattr(NtfsJournal, "read", lambda self, tracked: VolumeChanges(recovery=reason))
            removed.unlink()
            source.write_text("value = 10")
            assert manager.sync_file_system_changes() == 2
        source.write_text("value = 100")
        assert manager.sync_file_system_changes() == 1
        assert manager.sync_file_system_changes() == 0
    assert _events(server) == [
        (removed.as_uri(), FileChangeType.Deleted),
        (source.as_uri(), FileChangeType.Changed),
        (source.as_uri(), FileChangeType.Changed),
    ]


@pytest.mark.parametrize("reset", [False, True])
def test_changed_content_with_reused_timestamp(tmp_path: Path, reset: bool) -> None:
    journal = NtfsJournal.open(tmp_path)
    if journal is None:
        pytest.skip("Needs a readable NTFS journal")
    journal.close()
    source = tmp_path / "main.py"
    source.write_text("old")
    original = source.stat()
    server = _server()
    with _workspace(tmp_path, server) as manager:
        source.write_text("new")
        os.utime(source, ns=(original.st_atime_ns, original.st_mtime_ns))
        if reset:
            manager.reset_file_change_baseline()
        assert manager.sync_file_system_changes() == 1
        assert manager.sync_file_system_changes() == 0
    assert _events(server) == [(source.as_uri(), FileChangeType.Changed)]


def test_new_parent_preserves_another_writers_file(tmp_path: Path) -> None:
    server = _server()
    with _workspace(tmp_path, server) as manager:
        root = tmp_path / "new"
        root.mkdir()
        direct, external = root / "direct.py", root / "external.py"
        direct.write_text("pass")
        external.write_text("pass")
        manager.send_project_file_events([LanguageServerFileChangeEvent("new/direct.py", FileChangeType.Created)])
        assert manager.sync_file_system_changes() == 1
        assert manager.sync_file_system_changes() == 0
    assert _events(server) == [(direct.as_uri(), FileChangeType.Created), (external.as_uri(), FileChangeType.Created)]


@pytest.mark.parametrize("stage", ["invalidate", "notify", "refresh"])
def test_failed_companion_retries_only_unfinished_steps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str) -> None:
    from test.serena.test_transactional_workspace_edit import _make_dummy_ls

    primary, primary_rpc = _make_dummy_ls(tmp_path)
    companion, companion_rpc = _make_dummy_ls(tmp_path)
    for server in (primary, companion):
        server.ls_id = LanguageServerId.PYTHON
        monkeypatch.setattr(server, "stop", MagicMock())
    refresh, invalidate = MagicMock(), MagicMock()
    monkeypatch.setattr(companion, "resync_open_buffer_for_path", refresh)
    monkeypatch.setattr(companion, "invalidate_caches_for_paths", invalidate)
    monkeypatch.setattr(primary, "_iter_companion_servers", lambda: (companion,))
    source = tmp_path / "file.py"
    source.write_text("pass")
    failing = {"invalidate": invalidate, "notify": companion_rpc.notify.did_change_watched_files, "refresh": refresh}[stage]
    failing.side_effect = [OSError("interrupted"), None]
    with _workspace(tmp_path, primary) as manager:
        source.write_text("value = 1")
        with pytest.raises(OSError, match="interrupted"):
            manager.send_project_file_events([LanguageServerFileChangeEvent(source.name, FileChangeType.Changed)])
        assert manager.sync_file_system_changes() == 0
        assert manager.sync_file_system_changes() == 0
    assert primary_rpc.notify.did_change_watched_files.call_count == 1
    assert companion_rpc.notify.did_change_watched_files.call_count == (2 if stage == "notify" else 1)
    assert refresh.call_count == (2 if stage == "refresh" else 1)
    assert invalidate.call_count == (2 if stage == "invalidate" else 1)


@pytest.mark.parametrize("strategy", ["full", "auto"])
def test_configured_junction_keeps_its_uri_across_retarget(tmp_path: Path, strategy: str, monkeypatch: pytest.MonkeyPatch) -> None:
    import _winapi

    root, first, second, sdk = (tmp_path / name for name in ("project", "first", "second", "sdk"))
    for folder in (root, first, second):
        folder.mkdir()
    (first / "old.py").write_text("pass")
    (second / "new.py").write_text("pass")
    _winapi.CreateJunction(str(first), str(sdk))
    config = LanguageServerConfig(ls_id=LanguageServerId.PYTHON, is_project_trusted=True, additional_workspace_folders=[str(sdk)])
    from test.serena.test_transactional_workspace_edit import _make_dummy_ls

    server, rpc = _make_dummy_ls(root, config.get_absolute_additional_workspace_folders(str(root)))
    server.ls_id = LanguageServerId.PYTHON
    monkeypatch.setattr(server, "stop", MagicMock())
    with server.open_file("../sdk/old.py") as buf:
        assert buf.contents == "pass"
    with _workspace(root, server, strategy=strategy) as manager:
        sdk.rmdir()
        _winapi.CreateJunction(str(second), str(sdk))
        assert manager.sync_file_system_changes() == 2
        (second / "new.py").write_text("print(3)")
        assert manager.sync_file_system_changes() == 1
        assert manager.sync_file_system_changes() == 0
    assert _events(server) == [
        ((sdk / "old.py").as_uri(), FileChangeType.Deleted),
        ((sdk / "new.py").as_uri(), FileChangeType.Created),
        ((sdk / "new.py").as_uri(), FileChangeType.Changed),
    ]


def test_broken_target_appears_and_ancestor_is_replaced(tmp_path: Path) -> None:
    import _winapi

    root, parent = tmp_path / "project", tmp_path / "target"
    root.mkdir()
    (parent / "src").mkdir(parents=True)
    alias = root / "linked"
    _winapi.CreateJunction(str(parent / "src"), str(alias))
    (parent / "src").rmdir()
    server = _server()
    with _workspace(root, server) as manager:
        (parent / "src").mkdir()
        (parent / "src" / "one.py").write_text("pass")
        assert manager.sync_file_system_changes() == 1
        parent.rename(tmp_path / "retired")
        (parent / "src").mkdir(parents=True)
        (parent / "src" / "two.py").write_text("pass")
        assert manager.sync_file_system_changes() == 2
        assert manager.sync_file_system_changes() == 0
    assert _events(server) == [
        ((alias / "one.py").as_uri(), FileChangeType.Created),
        ((alias / "one.py").as_uri(), FileChangeType.Deleted),
        ((alias / "two.py").as_uri(), FileChangeType.Created),
    ]


def test_unavailable_linked_volume_and_local_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import _winapi

    root, other = tmp_path / "project", tmp_path / "other"
    root.mkdir()
    other.mkdir()
    local, remote = root / "local.py", other / "remote.py"
    local.write_text("pass")
    remote.write_text("pass")
    alias = root / "shared"
    _winapi.CreateJunction(str(other), str(alias))

    # model an unsupported second volume with the same serial number
    identify = NtfsJournal.volume_key
    open_volume = NtfsJournal.open
    monkeypatch.setattr(NtfsJournal, "volume_key", lambda path, dev: ("other", dev) if path.is_relative_to(other) else identify(path, dev))
    monkeypatch.setattr(NtfsJournal, "open", lambda path: None if path.is_relative_to(other) else open_volume(path))
    server = _server()
    with _workspace(root, server) as manager:
        local.write_text("value = 1")
        remote.write_text("value = 2")
        assert manager.sync_file_system_changes() == 2
        remote.unlink()
        assert manager.sync_file_system_changes() == 1
        assert manager.sync_file_system_changes() == 0
    assert set(_events(server)) == {
        (local.as_uri(), FileChangeType.Changed),
        ((alias / remote.name).as_uri(), FileChangeType.Changed),
        ((alias / remote.name).as_uri(), FileChangeType.Deleted),
    }


def test_direct_edit_through_secondary_link_then_external_save(tmp_path: Path) -> None:
    import _winapi

    root, other = tmp_path / "project", tmp_path / "other"
    root.mkdir()
    other.mkdir()
    target = other / "main.py"
    target.write_text("pass")
    for name in ("z", "a"):
        _winapi.CreateJunction(str(other), str(root / name))
    server = _server()
    with _workspace(root, server) as manager:
        target.write_text("value = 1")
        manager.send_project_file_events([LanguageServerFileChangeEvent("z/main.py", FileChangeType.Changed)])
        assert manager.sync_file_system_changes() == 0
        target.write_text("value = 100")
        assert manager.sync_file_system_changes() == 1
        assert manager.sync_file_system_changes() == 0
    assert _events(server) == [((root / name / "main.py").as_uri(), FileChangeType.Changed) for name in ("z", "a")]


@pytest.mark.parametrize("rollback", [False, True])
def test_formatter_saves_during_transaction_delivery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rollback: bool) -> None:
    from serena import code_editor
    from solidlsp.mutations import WorkspaceEditPlan
    from test.serena.test_transactional_workspace_edit import _make_code_editor, _make_dummy_ls

    source = tmp_path / "sample.py"
    source.write_text("a = 1")
    server, rpc = _make_dummy_ls(tmp_path)
    server.ls_id = LanguageServerId.PYTHON
    monkeypatch.setattr(server, "stop", MagicMock())
    editor, project = _make_code_editor(tmp_path, server)
    plan = WorkspaceEditPlan(
        workspace_edit={
            "changes": {
                source.as_uri(): [{"range": {"start": {"line": 0, "character": 4}, "end": {"line": 0, "character": 5}}, "newText": "22"}]
            }
        }
    )
    if rollback:
        save = code_editor.write_bytes_atomic

        def fail_once(*args, **kwargs) -> None:
            monkeypatch.setattr(code_editor, "write_bytes_atomic", save)
            save(*args, **kwargs)
            raise OSError("interrupted edit")

        monkeypatch.setattr(code_editor, "write_bytes_atomic", fail_once)

    observed = []

    def formatter(params: dict) -> None:
        observed.append(source.read_text())
        source.write_text("a = 3333")

    with _workspace(tmp_path, server) as manager:
        project.language_server_manager = manager
        rpc.notify.did_change_watched_files.side_effect = formatter
        if rollback:
            with pytest.raises(OSError, match="interrupted edit"):
                editor._apply_workspace_edit_plan(server, plan)
        else:
            editor._apply_workspace_edit_plan(server, plan)
        rpc.notify.did_change_watched_files.side_effect = None
        assert observed == ["a = 1" if rollback else "a = 22"]
        assert manager.sync_file_system_changes() == 1
        assert manager.sync_file_system_changes() == 0
        assert source.read_text() == "a = 3333"
        assert rpc.notify.did_change_watched_files.call_count == 2


@pytest.mark.parametrize("strategy", ["auto", "full"])
@pytest.mark.parametrize("kind", [FileChangeType.Changed, FileChangeType.Deleted])
def test_explicit_event_followed_by_other_writer_before_ack(tmp_path: Path, strategy: str, kind: FileChangeType) -> None:
    source = tmp_path / "main.py"
    source.write_text("a=0")
    server = _server()
    with _workspace(tmp_path, server, strategy=strategy) as manager:
        if kind == FileChangeType.Changed:
            source.write_text("a=1234")
            event = LanguageServerFileChangeEvent(source.name, kind)
            source.unlink()
            compensating = FileChangeType.Deleted
        else:
            source.unlink()
            event = LanguageServerFileChangeEvent(source.name, kind)
            source.write_text("a=5678")
            compensating = FileChangeType.Created
        manager.send_project_file_events([event])
        assert manager.sync_file_system_changes() == 1
        assert manager.sync_file_system_changes() == 0
    assert _events(server) == [(source.as_uri(), kind), (source.as_uri(), compensating)]


@pytest.mark.parametrize("strategy", ["auto", "full"])
def test_explicit_case_variant_then_external_delete(tmp_path: Path, strategy: str) -> None:
    source = tmp_path / "Main.py"
    source.write_text("pass")
    server = _server()
    with _workspace(tmp_path, server, strategy=strategy) as manager:
        source.write_text("value = 3")
        manager.send_project_file_events([LanguageServerFileChangeEvent("main.py", FileChangeType.Changed)])
        source.unlink()
        assert manager.sync_file_system_changes() == 1
        assert manager.sync_file_system_changes() == 0
    assert _events(server)[-1] == (source.as_uri(), FileChangeType.Deleted)


@pytest.mark.parametrize("strategy", ["auto", "full"])
def test_additional_root_under_ignored_folder(tmp_path: Path, strategy: str) -> None:
    import _winapi

    root, sdk = tmp_path / "project", tmp_path / "sdk"
    (root / "deps").mkdir(parents=True)
    sdk.mkdir()
    link = root / "deps/sdk"
    _winapi.CreateJunction(str(sdk), str(link))
    source = sdk / "main.py"
    source.write_text("pass")
    server = _server(link)
    with _workspace(root, server, strategy=strategy, ignored=("deps/",)) as manager:
        source.write_text("value = 2")
        assert manager.sync_file_system_changes() == 1
        assert manager.sync_file_system_changes() == 0
    assert _events(server) == [((link / source.name).as_uri(), FileChangeType.Changed)]


@pytest.mark.parametrize("before_discovery", [True, False])
def test_file_held_through_alternate_stream(tmp_path: Path, before_discovery: bool) -> None:
    from contextlib import ExitStack

    source = tmp_path / "main.py"
    source.write_text("pass")
    server = _server()
    with ExitStack() as stack:
        if before_discovery:
            stream = stack.enter_context(open(str(source) + ":meta", "w"))
            source.write_text("before")
        manager = stack.enter_context(_workspace(tmp_path, server))
        if not before_discovery:
            stream = stack.enter_context(open(str(source) + ":meta", "w"))
        for i in range(3):
            source.write_text("value = 1" + "0" * i)
            assert manager.sync_file_system_changes() == 1
            assert manager.sync_file_system_changes() == 0
        stream.close()
        assert manager.sync_file_system_changes() == 0


def test_incomplete_recovery_retains_prior_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "main.py"
    source.write_text("pass")
    server = _server()
    with _workspace(tmp_path, server) as manager:
        scan = os.scandir

        def blocked(path):
            if Path(path) == tmp_path:
                raise PermissionError("folder busy")
            return scan(path)

        with monkeypatch.context() as scoped:
            scoped.setattr(os, "scandir", blocked)
            manager.reset_file_change_baseline()
            with pytest.raises(PermissionError, match="folder busy"):
                manager.sync_file_system_changes()
        assert manager.sync_file_system_changes() == 0
        source.write_text("value = 42")
        assert manager.sync_file_system_changes() == 1
    assert _events(server) == [(source.as_uri(), FileChangeType.Changed)]


def test_shutdown_releases_blocked_sender_and_retires_polls(tmp_path: Path) -> None:
    source = tmp_path / "main.py"
    source.write_text("pass")
    server = _server()
    entered, release = Event(), Event()

    def block(params):
        entered.set()
        assert release.wait(8)

    server.stop.side_effect = lambda **kwargs: release.set()
    server.server.notify.did_change_watched_files.side_effect = block
    with _workspace(tmp_path, server) as manager, ThreadPoolExecutor(max_workers=2) as pool:
        source.write_text("value = 2")
        poll = pool.submit(manager.sync_file_system_changes)
        assert entered.wait(5)
        try:
            pool.submit(manager.shutdown).result(timeout=3)
        finally:
            release.set()
        assert poll.result() == 1
        assert manager.sync_file_system_changes() == 0
        source.write_text("value = 200")
        assert manager.sync_file_system_changes() == 0


def test_unreadable_created_file_does_not_block_later_events(tmp_path: Path) -> None:
    source = tmp_path / "main.py"
    source.write_text("pass")
    server = _server()
    server.open_file.side_effect = [PermissionError("sharing violation"), PermissionError("sharing violation"), MagicMock()]
    with _workspace(tmp_path, server) as manager:
        new = tmp_path / "first.py"
        new.write_text("pass")
        assert manager.sync_file_system_changes() == 1
        source.write_text("x=123")
        assert manager.sync_file_system_changes() == 1
        assert manager.sync_file_system_changes() == 0
        assert manager.sync_file_system_changes() == 0
        assert server.open_file.call_count == 3
    assert _events(server) == [(new.as_uri(), FileChangeType.Created), (source.as_uri(), FileChangeType.Changed)]


@pytest.mark.parametrize("strategy", ["auto", "full"])
def test_changes_during_language_start(tmp_path: Path, strategy: str) -> None:
    old, new = tmp_path / "old.m", tmp_path / "new.m"
    old.write_text("value=1")
    (tmp_path / "untouched.m").write_text("pass")
    server, matlab, factory = _server(), _server(), MagicMock()
    matlab.ls_id = LanguageServerId.MATLAB
    matlab.get_source_fn_matcher.return_value = LanguageServerId.MATLAB.get_source_fn_matcher()
    factory.create_language_server.return_value = matlab

    def start():
        old.write_text("value=123")
        new.write_text("value=2")

    matlab.start.side_effect = start
    with _workspace(tmp_path, server, strategy=strategy, factory=factory) as manager:
        manager.add_language_server(LanguageServerId.MATLAB)
        manager.reset_file_change_baseline()
        manager.sync_file_system_changes()
        assert manager.sync_file_system_changes() == 0
    assert _events(matlab) == [(new.as_uri(), FileChangeType.Created), (old.as_uri(), FileChangeType.Changed)]


@pytest.mark.parametrize("strategy", ["auto", "full"])
def test_startup_captures_edits_before_first_query(tmp_path: Path, strategy: str) -> None:
    source = tmp_path / "main.py"
    source.write_text("pass")
    server, factory = _server(), MagicMock()
    factory.create_language_server.return_value = server
    server.start.side_effect = lambda: source.write_text("a = 10")
    project = Project(
        project_root=str(tmp_path),
        project_config=ProjectConfig(
            project_name="test", language_servers=[LanguageServerId.PYTHON], ls_file_system_sync_strategy=strategy
        ),
        serena_config=SerenaConfig(),
    )
    manager = LanguageServerManager.from_languages([LanguageServerId.PYTHON], factory, project)
    try:
        assert manager.sync_file_system_changes() == 1
        assert manager.sync_file_system_changes() == 0
    finally:
        manager.shutdown()
    assert _events(server) == [(source.as_uri(), FileChangeType.Changed)]


@pytest.mark.parametrize("strategy", ["auto", "full"])
@pytest.mark.parametrize("interference", ["delete", "overwrite", "barrier", "notify"])
def test_transaction_observes_disk_before_acknowledgement(
    tmp_path: Path, strategy: str, interference: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from solidlsp.mutations import CommittedSyncFailedError, MutationSyncFailure, WorkspaceEditPlan
    from test.serena.test_transactional_workspace_edit import _make_code_editor, _make_dummy_ls

    source = tmp_path / "main.py"
    source.write_text("x = 1")
    server, rpc = _make_dummy_ls(tmp_path)
    server.ls_id = LanguageServerId.PYTHON
    monkeypatch.setattr(server, "stop", MagicMock())
    monkeypatch.setattr(server, "is_ignored_path", MagicMock(return_value=False))
    editor, project = _make_code_editor(tmp_path, server)
    plan = WorkspaceEditPlan(
        workspace_edit={
            "changes": {
                source.as_uri(): [{"range": {"start": {"line": 0, "character": 4}, "end": {"line": 0, "character": 5}}, "newText": "22"}]
            }
        }
    )
    with _workspace(tmp_path, server, strategy=strategy) as manager:
        project.language_server_manager = manager
        acknowledge = manager.update_file_change_baseline

        def writer(*args, **kwargs) -> None:
            if interference == "delete":
                source.unlink()
            elif interference == "overwrite":
                source.write_text("x = 3333")
            acknowledge(*args, **kwargs)

        monkeypatch.setattr(manager, "update_file_change_baseline", writer)
        if interference in ("barrier", "notify"):
            barrier = MagicMock(return_value=MutationSyncFailure(reason="index failed"))
            monkeypatch.setattr(server, "sync_after_workspace_mutation", barrier)
            if interference == "notify":
                rpc.notify.did_change_watched_files.side_effect = OSError("message failed")
            with pytest.raises(CommittedSyncFailedError, match="index failed" if interference == "barrier" else "message failed"):
                editor._apply_workspace_edit_plan(server, plan)
            rpc.notify.did_change_watched_files.side_effect = None
            assert manager.sync_file_system_changes() == 0
            source.write_text("x = 3333")
            assert barrier.call_count == (1 if interference == "barrier" else 0)
        else:
            editor._apply_workspace_edit_plan(server, plan)
        assert manager.sync_file_system_changes() == 1
        assert manager.sync_file_system_changes() == 0
        last = rpc.notify.did_change_watched_files.call_args.args[0]["changes"]
        expected = FileChangeType.Deleted if interference == "delete" else FileChangeType.Changed
        assert last == [{"uri": source.as_uri(), "type": expected}]


@pytest.mark.parametrize("prior_data", [True, False])
def test_close_summary_delivers_equal_stat_write_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prior_data: bool) -> None:
    from serena.ntfs import win32file

    source = tmp_path / "main.py"
    source.write_text("pass")
    server = _server()
    original = win32file.DeviceIoControl
    position = 1000
    reasons = [1, 0x80000001] if prior_data else [0x80000001]

    def device_call(handle, command, data, *args):
        if command == NtfsJournal._QUERY:
            return struct.pack("<Qqqq", 1, 0, position, 0)
        if command == NtfsJournal._READ:
            record = struct.pack(
                "<IHHQQqqIIIIHH", 64, 2, 0, source.stat().st_ino, tmp_path.stat().st_ino, position - 64, 0, reasons.pop(0), 0, 0, 0, 0, 60
            )
            return struct.pack("<q", position) + record.ljust(64, b"\0")
        return original(handle, command, data, *args)

    monkeypatch.setattr(win32file, "DeviceIoControl", device_call)
    with _workspace(tmp_path, server) as manager:
        position += 64
        assert manager.sync_file_system_changes() == 1
        if prior_data:
            position += 64
        assert manager.sync_file_system_changes() == 0
        assert manager.sync_file_system_changes() == 0
    assert _events(server) == [(source.as_uri(), FileChangeType.Changed)]
    server.resync_open_buffer_for_path.assert_called_once()


def test_data_only_ignored_write_and_script_promotion(tmp_path: Path) -> None:
    journal = NtfsJournal.open(tmp_path)
    if journal is None:
        pytest.skip("Needs a readable NTFS journal")
    journal.close()
    script = tmp_path / "command"
    script.write_text("just text")
    build = tmp_path / "build.log"
    build.touch()
    for i in range(50):
        (tmp_path / f"{i}.csv").touch()
    server = _server()
    with _workspace(tmp_path, server) as manager:
        with build.open("a") as log:
            log.write("building")
        assert manager.sync_file_system_changes() == 0
        assert getattr(manager._file_change_notifier._event_detector, "work").listings == 0
        script.write_text("#!/usr/bin/python\nprint(42)\n")
        assert manager.sync_file_system_changes() == 1
        script.write_text("back to ordinary text")
        assert manager.sync_file_system_changes() == 1
        assert manager.sync_file_system_changes() == 0
    assert _events(server) == [(script.as_uri(), FileChangeType.Created), (script.as_uri(), FileChangeType.Deleted)]
