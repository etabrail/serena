"""Unit tests for reference completeness rendering, unconditional FS sync, safe_delete guards, and file-change polling."""

from __future__ import annotations

import json
import os
import threading
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from serena.ls_manager import LanguageServerFileChangeNotifier
from serena.repl.api.lsp_api import LspApi, LspReferenceCollection, LspReferenceCollectionRenderer
from serena.repl.facade import SUCCESS_RESULT
from serena.symbol import (
    LanguageServerSymbol,
    LanguageServerSymbolDictGrouper,
    ReferenceInLanguageServerSymbol,
    ReferencingLanguageServerSymbolsResult,
)
from solidlsp import ls_types
from solidlsp.ls import DroppedReferenceLocation, ReferenceLocationsResult
from solidlsp.ls_config import FilenameMatcher
from solidlsp.lsp_protocol_handler.lsp_types import FileChangeType, SymbolKind


def _make_ref(name: str, rel_path: str, line: int) -> ReferenceInLanguageServerSymbol:
    rng: ls_types.Range = {
        "start": {"line": line, "character": 0},
        "end": {"line": line + 2, "character": 10},
    }
    raw: ls_types.UnifiedSymbolInformation = {
        "name": name,
        "kind": SymbolKind.Function,
        "range": rng,
        "selectionRange": rng,
        "location": {
            "uri": f"file:///repo/{rel_path}",
            "range": rng,
            "absolutePath": f"/repo/{rel_path}",
            "relativePath": rel_path,
        },
        "children": [],
    }
    return ReferenceInLanguageServerSymbol(symbol=LanguageServerSymbol(raw), line=line, character=4)


def _make_renderer(max_answer_chars: int) -> LspReferenceCollectionRenderer:
    agent = MagicMock()
    agent.serena_config.default_max_tool_answer_chars = 10_000
    grouper = LanguageServerSymbolDictGrouper(["relative_path", "kind"], ["kind"], collapse_singleton=True)
    return LspReferenceCollectionRenderer(agent, max_answer_chars, grouper)


def test_reference_collection_renderer_complete_output_is_plain_json() -> None:
    refs = [_make_ref("callerA", "a.m", 3)]
    contents = ["  3: foo(x);\n"]
    renderer = _make_renderer(max_answer_chars=10_000)

    rendered = LspReferenceCollection(refs, contents, renderer, completeness_warning=None).represent()

    parsed = json.loads(rendered)
    assert isinstance(parsed, dict)
    assert "a.m" in parsed


def test_reference_collection_renderer_surfaces_warning_in_all_branches() -> None:
    warning = "WARNING: Reference results are partial (scope: workspace, failed_files=1): 1 file failed"
    refs = [_make_ref(f"caller_{i}", f"dir_{i % 3}/file_{i}.m", i + 1) for i in range(6)]
    contents = [f"  {i}: " + ("x = targetFunction(arg);\n" * 6) for i in range(6)]

    # 1. Full JSON branch
    full = LspReferenceCollection(refs, contents, _make_renderer(20_000), completeness_warning=warning).represent()
    assert full.startswith(f"{warning}\n")
    json_body = full[len(warning) + 1 :]
    assert isinstance(json.loads(json_body), dict)

    # 2. References without surrounding lines branch (smaller than full, larger than no-context)
    no_ctx_limit = len(full) - 50
    no_ctx = LspReferenceCollection(refs, contents, _make_renderer(no_ctx_limit), completeness_warning=warning).represent()
    assert "References without surrounding lines:" in no_ctx
    assert warning in no_ctx

    # 3. Reference counts per file branch (smaller than no-context, larger than per-file counts)
    per_file_limit = len(no_ctx) - 50
    per_file = LspReferenceCollection(refs, contents, _make_renderer(per_file_limit), completeness_warning=warning).represent()
    assert "Reference counts per file:" in per_file
    assert warning in per_file

    # 4. Summary ("Found N references.") branch (smaller than per-file counts, large enough for warning + summary)
    summary_limit = len(per_file) - 20
    summary = LspReferenceCollection(refs, contents, _make_renderer(summary_limit), completeness_warning=warning).represent()
    assert f"Found {len(refs)} references." in summary
    assert warning in summary

    # 5. Extreme tiny limit fallback (smaller than too_long_msg) still preserves warning
    tiny = LspReferenceCollection(refs, contents, _make_renderer(20), completeness_warning=warning).represent()
    assert "The answer is too long" in tiny
    assert tiny.startswith(f"{warning}\n")


def test_lsp_api_find_referencing_symbols_syncs_unconditionally_and_attaches_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    agent = MagicMock()
    agent.serena_config.default_max_tool_answer_chars = 10_000
    project = MagicMock()
    api = LspApi(agent)
    monkeypatch.setattr(api, "_get_project", lambda: project)

    ref = _make_ref("callerA", "caller.m", 2)
    retriever = MagicMock()
    retriever.find_referencing_symbols_with_status.return_value = ReferencingLanguageServerSymbolsResult(
        references=[ref],
        status="partial",
        reason="1 workspace file failed",
        failed_files=["file:///repo/broken.m"],
        dropped_locations=[DroppedReferenceLocation(uri="file:///repo/ignored/a.m", reason="ignored_path")],
        symbol_scope="workspace",
    )
    monkeypatch.setattr(api, "_create_symbol_retriever", lambda: retriever)
    monkeypatch.setattr(api, "_retrieve_content_around_reference", lambda _ref: "  2: foo();")

    collection = api.find_referencing_symbols("foo", relative_path="")

    project.ls_sync_file_system_changes.assert_called_once()
    assert collection.completeness_warning is not None
    assert "partial" in collection.completeness_warning
    assert "failed_files=1" in collection.completeness_warning
    assert "dropped_locations=1" in collection.completeness_warning
    assert "1 workspace file failed" in collection.completeness_warning
    assert collection.represent().startswith(f"{collection.completeness_warning}\n")


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        ("unsupported", "Untyped instance member reference resolution is unsupported."),
        ("partial", "1 workspace file failed to parse"),
    ],
)
def test_safe_delete_symbol_refuses_when_reference_status_is_incomplete_or_unsupported(
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    reason: str,
) -> None:
    """Conservative refusal: never delete when reference completeness is partial or unsupported (including upstream MLS)."""
    from typing import Literal, cast

    agent = MagicMock()
    project = MagicMock()
    api = LspApi(agent)
    monkeypatch.setattr(api, "_get_project", lambda: project)

    symbol = MagicMock()
    symbol.relative_path = "Calculator.m"
    symbol.line = 10
    symbol.column = 25
    symbol.get_name_path.return_value = "Calculator/add"

    lang_server = MagicMock()
    lang_server.request_references_with_status.return_value = ReferenceLocationsResult(
        locations=[],
        status=cast(Literal["complete", "partial", "unsupported"], status),
        reason=reason,
        symbol_scope="class",
    )

    retriever = MagicMock()
    retriever.find_unique.return_value = symbol
    retriever.get_language_server.return_value = lang_server
    code_editor = MagicMock()

    monkeypatch.setattr(api, "_create_symbol_retriever", lambda: retriever)
    monkeypatch.setattr(api, "_create_ls_code_editor", lambda _sr=None: code_editor)

    result = api.safe_delete_symbol("Calculator/add", relative_path="Calculator.m")

    assert "Cannot safely delete" in result
    assert status in result
    code_editor.delete_symbol.assert_not_called()


def test_safe_delete_symbol_succeeds_when_complete_and_unreferenced(monkeypatch: pytest.MonkeyPatch) -> None:
    agent = MagicMock()
    project = MagicMock()
    api = LspApi(agent)
    monkeypatch.setattr(api, "_get_project", lambda: project)

    symbol = MagicMock()
    symbol.relative_path = "src/unusedHelper.m"
    symbol.line = 0
    symbol.column = 9
    symbol.get_name_path.return_value = "unusedHelper"

    lang_server = MagicMock()
    lang_server.request_references_with_status.return_value = ReferenceLocationsResult(
        locations=[],
        status="complete",
        symbol_scope="workspace",
    )

    retriever = MagicMock()
    retriever.find_unique.return_value = symbol
    retriever.get_language_server.return_value = lang_server
    code_editor = MagicMock()

    monkeypatch.setattr(api, "_create_symbol_retriever", lambda: retriever)
    monkeypatch.setattr(api, "_create_ls_code_editor", lambda _sr=None: code_editor)

    result = api.safe_delete_symbol("unusedHelper", relative_path="src/unusedHelper.m")

    assert result == SUCCESS_RESULT
    code_editor.delete_symbol.assert_called_once_with("unusedHelper", relative_file_path="src/unusedHelper.m")


def test_file_change_notifier_detects_reverted_mtime_and_same_mtime_size_change(tmp_path: Path) -> None:
    source_file = tmp_path / "caller.m"
    source_file.write_text("x = foo(1);\n", encoding="utf-8")

    class _SourceEntry:
        def __init__(self, path: Path) -> None:
            self.rel_path = path.name
            self.dir_entry = next(entry for entry in os.scandir(path.parent) if entry.name == path.name)

    project = MagicMock()
    project.project_root = str(tmp_path)
    project.gather_source_files.side_effect = lambda: [_SourceEntry(source_file)] if source_file.exists() else []

    ls = MagicMock()
    ls._abs_workspace_folders_additional = []
    ls.is_ignored_path.return_value = False
    ls_manager = MagicMock()
    ls_manager.iter_language_servers.return_value = [ls]

    notifier = LanguageServerFileChangeNotifier(project, ls_manager, initial_poll=True)
    ls.server.notify.did_change_watched_files.assert_not_called()

    # 1. Reverted mtime (older timestamp than baseline, e.g. git checkout / restore)
    orig_stat = source_file.stat()
    source_file.write_text("x = foo(2);\n", encoding="utf-8")
    os.utime(source_file, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns - 60_000_000_000))

    assert notifier.poll_and_notify() == 1
    params = ls.server.notify.did_change_watched_files.call_args[0][0]
    assert params["changes"] == [{"uri": source_file.resolve().as_uri(), "type": FileChangeType.Changed}]
    ls.resync_open_buffer_for_path.assert_called_once_with(source_file.resolve())

    # 2. Same mtime_ns but different file size
    ls.server.notify.did_change_watched_files.reset_mock()
    ls.resync_open_buffer_for_path.reset_mock()
    prev_stat = source_file.stat()
    source_file.write_text("x = foo(2) + foo(3);\n", encoding="utf-8")
    os.utime(source_file, ns=(prev_stat.st_atime_ns, prev_stat.st_mtime_ns))

    assert notifier.poll_and_notify() == 1
    params = ls.server.notify.did_change_watched_files.call_args[0][0]
    assert params["changes"] == [{"uri": source_file.resolve().as_uri(), "type": FileChangeType.Changed}]
    ls.resync_open_buffer_for_path.assert_called_once_with(source_file.resolve())


def test_file_change_notifier_concurrent_polls_never_emit_phantom_deletion(tmp_path: Path) -> None:
    """Two concurrent polls interleaved around file creation must serialize and never emit a phantom Deleted."""
    new_file = tmp_path / "new_caller.m"
    poll_a_started = threading.Event()
    allow_poll_a_finish = threading.Event()
    call_index = 0

    class _SourceEntry:
        def __init__(self, path: Path) -> None:
            self.rel_path = path.name
            self.dir_entry = next(entry for entry in os.scandir(path.parent) if entry.name == path.name)

    def gather_sources() -> list[_SourceEntry]:
        nonlocal call_index
        call_index += 1
        # Call 1 is baseline; Call 2 is Poll A (holds lock while stalling before file creation completes)
        if call_index == 2:
            poll_a_started.set()
            assert allow_poll_a_finish.wait(timeout=5.0)
        return [_SourceEntry(new_file)] if new_file.exists() else []

    project = MagicMock()
    project.project_root = str(tmp_path)
    project.gather_source_files.side_effect = gather_sources

    all_events: list[dict] = []
    ls = MagicMock()
    ls._abs_workspace_folders_additional = []
    ls.is_ignored_path.return_value = False
    ls.open_file.return_value = nullcontext()
    ls.server.notify.did_change_watched_files.side_effect = lambda params: all_events.extend(params["changes"])

    ls_manager = MagicMock()
    ls_manager.iter_language_servers.return_value = [ls]

    notifier = LanguageServerFileChangeNotifier(project, ls_manager, initial_poll=True)

    results: list[int] = []
    thread_a = threading.Thread(target=lambda: results.append(notifier.poll_and_notify()))
    thread_b = threading.Thread(target=lambda: results.append(notifier.poll_and_notify()))

    thread_a.start()
    assert poll_a_started.wait(timeout=5.0)

    # Create file while Poll A is in-flight, start Poll B, then release Poll A
    new_file.write_text("foo();\n", encoding="utf-8")
    thread_b.start()
    allow_poll_a_finish.set()

    thread_a.join(timeout=5.0)
    thread_b.join(timeout=5.0)

    assert not thread_a.is_alive() and not thread_b.is_alive()
    assert [e["type"] for e in all_events] == [FileChangeType.Created]
    assert all(e["type"] != FileChangeType.Deleted for e in all_events)


def test_file_change_notifier_tracks_external_additional_workspace_folders(tmp_path: Path) -> None:
    project_root = tmp_path / "repo_a"
    project_root.mkdir()
    external_root = tmp_path / "repo_b"
    external_root.mkdir()
    ignored_dir = external_root / "codegen"
    ignored_dir.mkdir()
    (ignored_dir / "ignored.m").write_text("foo();\n", encoding="utf-8")

    ext_file = external_root / "ext_caller.m"
    ext_file.write_text("foo(1);\n", encoding="utf-8")

    project = MagicMock()
    project.project_root = str(project_root)
    project.is_trusted.return_value = True
    project.gather_source_files.return_value = []

    ls = MagicMock()
    ls._abs_workspace_folders_additional = [str(external_root.resolve())]
    ls._abs_workspace_folders_all = [str(project_root.resolve()), str(external_root.resolve())]
    ls.is_ignored_dirname.side_effect = lambda name: name in {".git", "codegen"}
    ls.get_source_fn_matcher.return_value = FilenameMatcher(".m")
    ls.open_file.return_value = nullcontext()

    ls_manager = MagicMock()
    ls_manager.iter_language_servers.return_value = [ls]

    notifier = LanguageServerFileChangeNotifier(project, ls_manager, initial_poll=True)
    ls.server.notify.did_change_watched_files.assert_not_called()

    # 1. Edit existing file in external additional folder (with reverted mtime)
    orig_stat = ext_file.stat()
    ext_file.write_text("foo(1) + foo(2);\n", encoding="utf-8")
    os.utime(ext_file, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns - 60_000_000_000))
    assert notifier.poll_and_notify() == 1
    assert ls.server.notify.did_change_watched_files.call_args[0][0]["changes"] == [
        {"uri": ext_file.resolve().as_uri(), "type": FileChangeType.Changed}
    ]
    ls.resync_open_buffer_for_path.assert_called_once_with(ext_file.resolve())

    # 2. Create new file in external folder (ignored dir file should NOT trigger events)
    ls.server.notify.did_change_watched_files.reset_mock()
    (ignored_dir / "ignored2.m").write_text("foo();\n", encoding="utf-8")
    new_ext_file = external_root / "new_ext.m"
    new_ext_file.write_text("foo(3);\n", encoding="utf-8")
    assert notifier.poll_and_notify() == 1
    assert ls.server.notify.did_change_watched_files.call_args[0][0]["changes"] == [
        {"uri": new_ext_file.resolve().as_uri(), "type": FileChangeType.Created}
    ]
    ls.open_file.assert_called_once()

    # 3. Delete file in external folder
    ls.server.notify.did_change_watched_files.reset_mock()
    new_ext_file.unlink()
    assert notifier.poll_and_notify() == 1
    assert ls.server.notify.did_change_watched_files.call_args[0][0]["changes"] == [
        {"uri": new_ext_file.resolve().as_uri(), "type": FileChangeType.Deleted}
    ]


def test_file_change_notifier_refreshes_cross_drive_created_file_with_absolute_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When PathUtils.get_relative_path returns None (different Windows drives), Created still notifies & opens via absolute path."""
    project_root = tmp_path / "repo_c"
    project_root.mkdir()
    external_root = tmp_path / "repo_d"
    external_root.mkdir()

    project = MagicMock()
    project.project_root = str(project_root)
    project.is_trusted.return_value = True
    project.gather_source_files.return_value = []

    ls = MagicMock()
    ls._abs_workspace_folders_additional = [str(external_root.resolve())]
    ls.is_ignored_dirname.return_value = False
    ls.get_source_fn_matcher.return_value = FilenameMatcher(".py")
    ls.open_file.return_value = nullcontext()

    ls_manager = MagicMock()
    ls_manager.iter_language_servers.return_value = [ls]

    monkeypatch.setattr("serena.ls_manager.PathUtils.get_relative_path", lambda _path, _base: None)

    notifier = LanguageServerFileChangeNotifier(project, ls_manager, initial_poll=True)

    new_file = external_root / "cross_drive_caller.py"
    new_file.write_text("def caller():\n    return 1\n", encoding="utf-8")

    assert notifier.poll_and_notify() == 1
    expected_abs = str(new_file.resolve())
    ls.notify_files_created.assert_called_once_with([expected_abs])
    ls.open_file.assert_called_once_with(expected_abs)


def test_file_change_notifier_refreshes_created_files_through_trusted_symlinks(tmp_path: Path) -> None:
    """Trusted symlinks pointing outside repo/external roots keep lexical origin, extension, and open path."""
    project_root = tmp_path / "repo"
    project_root.mkdir()
    ext_root = tmp_path / "ext_ws"
    ext_root.mkdir()
    outside_target_dir = tmp_path / "outside_targets"
    outside_target_dir.mkdir()

    in_repo_link = project_root / "linked"
    ext_link_dir = ext_root / "ext_linked"
    try:
        in_repo_link.symlink_to(outside_target_dir, target_is_directory=True)
        ext_link_dir.symlink_to(outside_target_dir, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"Symbolic links are unavailable: {exc}")

    class _SourceEntry:
        def __init__(self, rel_path: str, entry: os.DirEntry) -> None:
            self.rel_path = rel_path
            self.dir_entry = entry

    def gather_project_sources() -> list[_SourceEntry]:
        results: list[_SourceEntry] = []
        if in_repo_link.exists():
            for entry in os.scandir(in_repo_link):
                if entry.name.endswith(".py"):
                    results.append(_SourceEntry(os.path.join("linked", entry.name), entry))
        return results

    project = MagicMock()
    project.project_root = str(project_root)
    project.is_trusted.return_value = True
    project.gather_source_files.side_effect = gather_project_sources

    ls = MagicMock()
    ls._abs_workspace_folders_additional = [str(ext_root.resolve())]
    ls.is_ignored_path.return_value = False
    ls.is_ignored_dirname.return_value = False
    ls.get_source_fn_matcher.return_value = FilenameMatcher(".py")
    ls.open_file.return_value = nullcontext()

    ls_manager = MagicMock()
    ls_manager.iter_language_servers.return_value = [ls]

    notifier = LanguageServerFileChangeNotifier(project, ls_manager, initial_poll=True)

    # 1. File created under trusted in-repo symlink pointing outside repo
    in_repo_created = outside_target_dir / "in_repo_new.py"
    in_repo_created.write_text("x = 1\n", encoding="utf-8")
    assert notifier.poll_and_notify() == 1
    expected_in_repo_rel = os.path.join("linked", "in_repo_new.py")
    ls.notify_files_created.assert_called_once_with([expected_in_repo_rel])
    ls.open_file.assert_called_once_with(expected_in_repo_rel)

    # 2. File symlink alias inside external additional root whose target has a different extension (.txt)
    ls.notify_files_created.reset_mock()
    ls.open_file.reset_mock()
    raw_blob = tmp_path / "outside_blob.txt"
    raw_blob.write_text("y = 2\n", encoding="utf-8")
    ext_alias = ext_root / "alias_caller.py"
    try:
        ext_alias.symlink_to(raw_blob)
    except OSError as exc:
        pytest.skip(f"File symbolic links are unavailable: {exc}")

    assert notifier.poll_and_notify() == 1
    assert ls.notify_files_created.call_count == 1
    opened_paths = ls.notify_files_created.call_args[0][0]
    assert len(opened_paths) == 1
    assert opened_paths[0].endswith("alias_caller.py")
    ls.open_file.assert_called_once_with(opened_paths[0])
