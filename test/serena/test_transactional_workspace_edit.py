# SPDX-License-Identifier: GPL-3.0-or-later

import hashlib
import json
import os
import pathlib
import subprocess
import sys
import threading
from contextlib import nullcontext
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock

import pathspec
import pytest

from serena.code_editor import LanguageServerCodeEditor
from serena.config.serena_config import LanguageServerFileSystemSyncStrategy, LineEnding
from serena.ls_manager import LanguageServerFileChangeNotifier
from serena.repl.api.lsp_api import LspApi
from solidlsp import SolidLanguageServer, ls_types
from solidlsp.language_servers.matlab_language_server import MATLAB_ANALYSIS_PROTOCOL_VERSION, MatlabLanguageServer
from solidlsp.ls import LSPFileBuffer, PathReservedError
from solidlsp.ls_config import LanguageServerConfig, LanguageServerId
from solidlsp.ls_exceptions import InvalidTextLocationError, SolidLSPException
from solidlsp.ls_utils import FileUtils, TextUtils
from solidlsp.lsp_protocol_handler.lsp_types import FileChangeType
from solidlsp.mutations import (
    CommittedSyncFailedError,
    DocumentTextEdit,
    MutationPlan,
    MutationPlanToken,
    MutationResourceInventory,
    MutationSynced,
    MutationSyncFailure,
    ResourceCreate,
    ResourceDelete,
    ResourceRename,
    SafeDeleteRefusal,
    SealedPlan,
    StalePlan,
    WorkspaceEditPlan,
    WorkspaceEditRollbackError,
)
from solidlsp.navigation import BoundPositionTarget, NavigationPosition
from solidlsp.util.cache import RelativePathCache


def _inventory(hashes: dict[str, str] | None = None, directories: list[str] | None = None) -> MutationResourceInventory:
    return MutationResourceInventory(files=tuple((hashes or {}).items()), directories=tuple(directories or ()))


def _decode_operations(edit: ls_types.WorkspaceEdit) -> tuple:
    """Decode a wire edit into immutable operations the way the MATLAB plan decoder does."""
    operations = []
    for change in edit["documentChanges"]:
        options = change.get("options", {})
        if "kind" not in change:
            doc = change["textDocument"]
            operations.append(DocumentTextEdit(uri=doc["uri"], version=doc["version"], edits=tuple(dict(e) for e in change["edits"])))
        elif change["kind"] == "delete":
            operations.append(
                ResourceDelete(
                    uri=change["uri"],
                    recursive=options.get("recursive", False),
                    ignore_if_not_exists=options.get("ignoreIfNotExists", False),
                )
            )
        elif change["kind"] == "rename":
            operations.append(
                ResourceRename(
                    old_uri=change["oldUri"],
                    new_uri=change["newUri"],
                    overwrite=options.get("overwrite", False),
                    ignore_if_exists=options.get("ignoreIfExists", False),
                )
            )
        else:
            operations.append(
                ResourceCreate(
                    uri=change["uri"],
                    overwrite=options.get("overwrite", False),
                    ignore_if_exists=options.get("ignoreIfExists", False),
                )
            )
    return tuple(operations)


class _DummyLS(SolidLanguageServer):
    def _create_base_initialize_params(self) -> dict:
        return {}

    def _start_server(self) -> None:
        return None


def _make_dummy_ls(tmp_path: pathlib.Path, extra_roots: list[str] | None = None) -> tuple[SolidLanguageServer, MagicMock]:
    server = MagicMock()
    server.notify = MagicMock()
    server.send = MagicMock()
    server.send_request = MagicMock()
    server.is_running.return_value = True

    ls = object.__new__(_DummyLS)
    ls.repository_root_path = str(tmp_path)
    ls.server_started = True
    ls.open_file_buffers = {}
    ls._encoding = "utf-8"
    ls.language_id = "matlab"
    ls.server = server
    ls._raw_document_symbols_cache = RelativePathCache(
        tmp_path / ".serena_raw_cache.pkl", "raw document symbol cache", (2, 0), loader=ls._cache_loader, root_path=str(tmp_path)
    )
    ls._document_symbols_cache = RelativePathCache(
        tmp_path / ".serena_doc_cache.pkl", "document symbol cache", (6, (2, 0)), loader=ls._cache_loader, root_path=str(tmp_path)
    )
    ls._published_diagnostics = {}
    ls._published_diagnostics_generation_by_uri = {}
    ls._published_diagnostics_generation = 0
    import threading

    ls._published_diagnostics_condition = threading.Condition()
    ls._abs_workspace_folders_indexed = [str(tmp_path)]
    ls._abs_workspace_folders_additional = list(extra_roots or [])
    ls._abs_workspace_folders_all = [str(tmp_path), *(extra_roots or [])]
    ls._ensure_reservation_state()
    return ls, server


def _make_code_editor(tmp_path: pathlib.Path, ls: SolidLanguageServer) -> tuple[LanguageServerCodeEditor, MagicMock]:
    project = MagicMock()
    project.project_root = str(tmp_path)
    project.project_config.encoding = "utf-8"
    project.line_ending = LineEnding.LF
    project.language_server_manager = MagicMock()

    retriever = MagicMock()
    retriever.project = project
    retriever.get_language_server.return_value = ls

    return LanguageServerCodeEditor(retriever), project


# =============================================================================
# 1. LSP-Boundary UTF-16 <-> Python Code-Point Conversion (Astral / Non-BMP)
# =============================================================================


def test_utf16_boundary_conversion_with_astral_characters_no_double_conversion(tmp_path: pathlib.Path) -> None:
    # '😀' is U+1F600: 1 Python code point, 2 UTF-16 code units!
    line = "x = '😀'; y = oldFn(1);\n"
    # Python indices: x(0) (1)=(2) (3)'(4)😀(5)'(6);(7) (8)y(9) (10)=(11) (12)o(13)l(14)d(15)F(16)n(17)
    # UTF-16 columns: oldFn starts at 14, ends at 19
    assert TextUtils.utf16_col_to_codepoint_col(line[:-1], 14) == 13
    assert TextUtils.utf16_col_to_codepoint_col(line[:-1], 19) == 18
    assert TextUtils.codepoint_col_to_utf16_col(line[:-1], 13) == 14
    assert TextUtils.codepoint_col_to_utf16_col(line[:-1], 18) == 19

    # Splitting surrogate pair raises InvalidTextLocationError
    with pytest.raises(InvalidTextLocationError):
        TextUtils.utf16_col_to_codepoint_col(line[:-1], 6)

    # Pure TextUtils.apply_lsp_text_edits with astral prefix + multiple edits on same line
    updated = TextUtils.apply_lsp_text_edits(
        "a = '😀'; b = oldFn('🚀', oldFn(2));\n",
        [
            {"range": {"start": {"line": 0, "character": 14}, "end": {"line": 0, "character": 19}}, "newText": "newFn"},
            {"range": {"start": {"line": 0, "character": 26}, "end": {"line": 0, "character": 31}}, "newText": "newFn"},
        ],
    )
    assert updated == "a = '😀'; b = newFn('🚀', newFn(2));\n"

    # Overlapping edits rejected
    with pytest.raises(ValueError, match="Overlapping TextEdits"):
        TextUtils.apply_lsp_text_edits(
            "abcdef\n",
            [
                {"range": {"start": {"line": 0, "character": 1}, "end": {"line": 0, "character": 4}}, "newText": "X"},
                {"range": {"start": {"line": 0, "character": 3}, "end": {"line": 0, "character": 5}}, "newText": "Y"},
            ],
        )

    # SolidLanguageServer.apply_text_edits_to_file converts inbound UTF-16 ONCE and outbound didChange UTF-16 ONCE
    target = tmp_path / "emoji.m"
    target.write_text(line, encoding="utf-8")
    ls, server = _make_dummy_ls(tmp_path)

    with ls.open_file("emoji.m") as fb:
        ls.apply_text_edits_to_file(
            "emoji.m",
            [
                ls_types.TextEdit(
                    range=ls_types.Range(
                        start=ls_types.Position(line=0, character=14),
                        end=ls_types.Position(line=0, character=19),
                    ),
                    newText="renamedFn",
                )
            ],
        )
        assert fb.contents == "x = '😀'; y = renamedFn(1);\n"

    # Verify apply_text_edits_to_file sends ONE atomic full-document didChange (immune to CR+LF merge divergence)
    did_change_calls = server.notify.did_change_text_document.call_args_list
    assert len(did_change_calls) == 1
    assert did_change_calls[0].args[0]["contentChanges"] == [{"text": "x = '😀'; y = renamedFn(1);\n"}]

    # Also verify direct delete_text_between_positions / insert_text_at_position convert code-point -> UTF-16 ONCE!
    server.notify.did_change_text_document.reset_mock()
    with ls.open_file("emoji.m") as fb:
        ls.delete_text_between_positions("emoji.m", ls_types.Position(line=0, character=13), ls_types.Position(line=0, character=18))
        ls.insert_text_at_position("emoji.m", 0, 13, "renamedFn")
        assert fb.contents == "x = '😀'; y = renamedFn(1);\n"
    direct_calls = server.notify.did_change_text_document.call_args_list
    assert len(direct_calls) == 2
    assert direct_calls[0].args[0]["contentChanges"][0]["range"] == {
        "start": {"line": 0, "character": 14},
        "end": {"line": 0, "character": 19},
    }
    assert direct_calls[1].args[0]["contentChanges"][0]["range"] == {
        "start": {"line": 0, "character": 14},
        "end": {"line": 0, "character": 14},
    }


# =============================================================================
# 2. LSPFileBuffer.close() Idempotency & Path Reservation Registry + Lock Order
# =============================================================================


def test_file_buffer_close_is_idempotent(tmp_path: pathlib.Path) -> None:
    f = tmp_path / "foo.m"
    f.write_text("function foo()\nend\n", encoding="utf-8")
    ls, server = _make_dummy_ls(tmp_path)

    fb = LSPFileBuffer(
        abs_path=f,
        uri=f.as_uri(),
        encoding="utf-8",
        version=0,
        language_id="matlab",
        ref_count=1,
        language_server=ls,
        open_in_ls=True,
    )
    assert fb._is_open_in_ls is True
    fb.close()
    assert fb._is_open_in_ls is False
    fb.close()
    assert server.notify.did_close_text_document.call_count == 1


def test_path_reservations_block_external_open_and_notifier_skips_reserved(tmp_path: pathlib.Path) -> None:
    cls_dir = tmp_path / "@Demo"
    cls_dir.mkdir()
    cls_file = cls_dir / "Demo.m"
    cls_file.write_text("classdef Demo\nend\n", encoding="utf-8")

    ls, server = _make_dummy_ls(tmp_path)

    with ls.reserve_paths([cls_file], [cls_dir]) as tx_token:
        # Reentrant open inside the transaction succeeds
        with ls.open_file("@Demo/Demo.m", transaction_token=tx_token) as fb:
            assert fb.uri == cls_file.as_uri()

        # External caller (different token / no context token) fails with PathReservedError
        import concurrent.futures

        def _external_open() -> None:
            with ls.open_file("@Demo/Demo.m"):
                pass

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            fut = pool.submit(_external_open)
            with pytest.raises(PathReservedError):
                fut.result()

        # LanguageServerFileChangeNotifier skips reserved paths without calling open_file() or emitting phantom events
        class _Entry:
            def __init__(self, p: pathlib.Path) -> None:
                self.rel_path = str(p.relative_to(tmp_path))
                self.dir_entry = next(e for e in os.scandir(p.parent) if e.name == p.name)

        project = MagicMock()
        project.project_root = str(tmp_path)
        project.ls_file_system_sync_strategy = LanguageServerFileSystemSyncStrategy.FULL
        project.gather_source_files.side_effect = lambda: [_Entry(cls_file)] if cls_file.exists() else []
        ls_mgr = MagicMock()
        ls_mgr.iter_configured_language_servers.return_value = [ls]
        ls_mgr.iter_running_language_servers.return_value = [ls]

        notifier = LanguageServerFileChangeNotifier(project, ls_mgr, initial_poll=True)
        cls_file.write_text("classdef Demo\n    % modified during tx\nend\n", encoding="utf-8")

        def _poll_from_other_thread() -> int:
            return notifier.poll_and_notify()

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(_poll_from_other_thread).result() == 0

    # After reservation ends, normal open_file works again
    with ls.open_file("@Demo/Demo.m") as fb:
        assert "modified during tx" in fb.contents


# =============================================================================
# 3. Transactional LSP 3.17 WorkspaceEdit Applier
# =============================================================================


def test_workspace_edit_applies_text_to_both_sides_of_an_ordered_move(tmp_path: Path) -> None:
    server, _ = _make_dummy_ls(tmp_path)
    editor, _ = _make_code_editor(tmp_path, server)
    draft = tmp_path / "draft.m"
    final = tmp_path / "final.m"

    # the second edit addresses the text produced before the move
    plan = WorkspaceEditPlan(
        workspace_edit={
            "documentChanges": [
                {"kind": "create", "uri": draft.as_uri()},
                {
                    "textDocument": {"uri": draft.as_uri(), "version": None},
                    "edits": [{"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 0}}, "newText": "a = 1;"}],
                },
                {"kind": "rename", "oldUri": draft.as_uri(), "newUri": final.as_uri()},
                {
                    "textDocument": {"uri": final.as_uri(), "version": None},
                    "edits": [{"range": {"start": {"line": 0, "character": 4}, "end": {"line": 0, "character": 5}}, "newText": "2"}],
                },
            ]
        }
    )
    editor._apply_workspace_edit_plan(server, plan)

    assert not draft.exists()
    assert final.read_text(encoding="utf-8") == "a = 2;"


def test_transactional_applier_document_changes_precedence_additional_roots_and_child_before_parent_delete(
    tmp_path: pathlib.Path,
) -> None:
    proj_root = tmp_path / "proj"
    extra_root = tmp_path / "extra_lib"
    outside_root = tmp_path / "outside"
    for d in (proj_root, extra_root, outside_root):
        d.mkdir()

    # Create @Solo/Solo.m + empty @Solo/private/ inside extra_root (additional workspace folder!)
    solo_dir = extra_root / "@Solo"
    priv_dir = solo_dir / "private"
    priv_dir.mkdir(parents=True)
    solo_file = solo_dir / "Solo.m"
    solo_file.write_text("classdef Solo\r\nend\r\n", encoding="utf-8")

    # Create a file in proj_root whose `changes` map should be IGNORED when `documentChanges` is present
    untouched = proj_root / "untouched.m"
    untouched.write_text("function untouched()\nend\n", encoding="utf-8")

    ls, server = _make_dummy_ls(proj_root, extra_roots=[str(extra_root)])
    editor, project = _make_code_editor(proj_root, ls)

    # 1. Allowed-root containment rejects outside_root escape
    outside_file = outside_root / "escape.m"
    outside_file.write_text("x = 1;\n", encoding="utf-8")
    with pytest.raises(ValueError, match="escapes allowed workspace roots"):
        editor._apply_workspace_edit_plan(
            ls,
            WorkspaceEditPlan(
                workspace_edit={
                    "documentChanges": [{"kind": "delete", "uri": outside_file.as_uri()}],
                }
            ),
        )
    assert outside_file.exists()

    # 2. documentChanges takes strict precedence over `changes`; DeleteFile handles ignoreIfNotExists + child-before-parent dirs!
    missing_uri = (extra_root / "alreadyGone.m").as_uri()
    plan = WorkspaceEditPlan(
        workspace_edit={
            "changes": {
                untouched.as_uri(): [
                    {"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 8}}, "newText": "BROKEN"}
                ]
            },
            "documentChanges": [
                {"kind": "delete", "uri": missing_uri, "options": {"ignoreIfNotExists": True}},
                {"kind": "delete", "uri": solo_file.as_uri(), "options": {"recursive": False, "ignoreIfNotExists": False}},
                {"kind": "delete", "uri": priv_dir.as_uri(), "options": {"recursive": False, "ignoreIfNotExists": False}},
                {"kind": "delete", "uri": solo_dir.as_uri(), "options": {"recursive": False, "ignoreIfNotExists": False}},
            ],
        }
    )
    apply_res = editor._apply_workspace_edit_plan(ls, plan)
    assert len(apply_res.executed_operations) == 3
    assert not solo_file.exists()
    assert not priv_dir.exists()
    assert not solo_dir.exists()
    # `changes` map was strictly ignored!
    assert untouched.read_text(encoding="utf-8") == "function untouched()\nend\n"
    # Single didChangeWatchedFiles batch sent + polling baseline updated
    assert server.notify.did_change_watched_files.call_count == 1
    batch = server.notify.did_change_watched_files.call_args.args[0]["changes"]
    assert all(ev["type"] == FileChangeType.Deleted for ev in batch)
    project.language_server_manager.update_file_change_baseline.assert_called_once()


def test_dense_rename_commits_ordered_batches_and_preserves_crlf_and_literals(tmp_path: pathlib.Path) -> None:
    """Commit a dense two-file rename exactly as ordered by the server."""
    declaration = tmp_path / "oldFn.m"
    renamed_declaration = tmp_path / "betterName.m"
    caller = tmp_path / "caller.m"
    declaration.write_bytes(b"function oldFn()\r\nend\r\n")
    caller_line = "x = '😀'; oldFn(); oldFn(); % oldFn"
    caller.write_bytes((caller_line + "\r\n").encode("utf-8") * 25)

    caller_edits = [
        {
            "range": {
                "start": {"line": line, "character": character},
                "end": {"line": line, "character": character + 5},
            },
            "newText": "betterName",
        }
        for line in range(25)
        for character in (10, 19)
    ]
    edit: ls_types.WorkspaceEdit = {
        "documentChanges": [
            {
                "textDocument": {"uri": declaration.as_uri(), "version": None},
                "edits": [
                    {
                        "range": {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 14}},
                        "newText": "betterName",
                    }
                ],
            },
            {"textDocument": {"uri": caller.as_uri(), "version": None}, "edits": caller_edits},
            {"kind": "rename", "oldUri": declaration.as_uri(), "newUri": renamed_declaration.as_uri()},
        ]
    }
    ls, _server = _make_dummy_ls(tmp_path)
    sync = MagicMock(return_value=MutationSynced(workspace_epoch=2, path_epoch=2))
    ls.sync_after_workspace_mutation = sync  # type: ignore[method-assign]
    editor, _project = _make_code_editor(tmp_path, ls)

    result = editor._apply_workspace_edit_plan(ls, WorkspaceEditPlan(workspace_edit=edit))

    assert result.executed_operations == [
        f"edit:{declaration}",
        f"edit:{caller}",
        f"rename:{declaration}->{renamed_declaration}",
    ]
    assert renamed_declaration.read_bytes() == b"function betterName()\r\nend\r\n"
    expected_line = "x = '😀'; betterName(); betterName(); % oldFn"
    assert caller.read_bytes() == (expected_line + "\r\n").encode("utf-8") * 25
    sync.assert_called_once()
    synchronized_uris = sync.call_args.args[0]
    assert set(synchronized_uris) == {declaration.as_uri(), renamed_declaration.as_uri(), caller.as_uri()}


def test_transactional_applier_refuses_active_open_buffer_stale_plan_and_prewrite_hash_mismatch(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "deadFn.m"
    target.write_text("function deadFn()\nend\n", encoding="utf-8")
    target_sha = FileUtils.calculate_sha256(str(target))

    ls, server = _make_dummy_ls(tmp_path)
    editor, _project = _make_code_editor(tmp_path, ls)

    token = MutationPlanToken(
        plan_id="plan-1",
        edit_digest="a" * 64,
        resources=_inventory({target.as_uri(): target_sha}),
    )
    dead_fn_edit: ls_types.WorkspaceEdit = {"documentChanges": [{"kind": "delete", "uri": target.as_uri()}]}
    plan = MutationPlan(
        workspace_edit=dead_fn_edit,
        plan_token=token,
        operations=_decode_operations(dead_fn_edit),
    )

    # 1. Active open buffer (ref_count > 0) refuses before writing any byte
    with ls.open_file("deadFn.m"):
        with pytest.raises(ValueError, match="still open"):
            editor._apply_workspace_edit_plan(ls, plan)
    assert target.exists()

    # 2. Stale plan reported by validate_plan_freshness aborts cleanly
    monkeypatch.setattr(
        ls,
        "validate_plan_freshness",
        MagicMock(return_value=StalePlan(reason="new caller created", affected_paths=("new.m",))),
    )
    with pytest.raises(ValueError, match="Mutation plan is stale"):
        editor._apply_workspace_edit_plan(ls, plan)
    assert target.exists()

    # 3. Pre-write touched-file SHA-256 mismatch aborts cleanly even after freshness passed
    monkeypatch.setattr(
        ls,
        "validate_plan_freshness",
        MagicMock(return_value=SealedPlan(sealed_plan_id="plan-1")),
    )
    target.write_text("function deadFn()\n    % edited in race window\nend\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Pre-write content hash mismatch"):
        editor._apply_workspace_edit_plan(ls, plan)
    assert target.exists()


def test_transactional_applier_rollback_symmetry_and_committed_sync_failed_error(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    f1 = tmp_path / "ClassDef.m"
    f2 = tmp_path / "extMethod.m"
    orig_f1_bytes = b"\xef\xbb\xbfclassdef ClassDef\r\n    methods (Static)\r\n        extMethod()\r\n    end\r\nend\r\n"
    f1.write_bytes(orig_f1_bytes)
    f2.write_text("function extMethod()\nend\n", encoding="utf-8")

    ls, server = _make_dummy_ls(tmp_path)
    sync_mock = MagicMock(return_value=MutationSynced(workspace_epoch=2, path_epoch=2))
    ls.sync_after_workspace_mutation = sync_mock  # type: ignore[method-assign]
    editor, project = _make_code_editor(tmp_path, ls)

    # 1. Pre-commit failure on op 2 (os.unlink raises OSError) -> op 1 rolls back exact bytes (including BOM + CRLF!)
    #    AND runs the exact same final-state sync barrier!
    real_unlink = os.unlink

    def _failing_unlink(path_arg: str) -> None:
        if os.path.normcase(os.path.realpath(path_arg)) == os.path.normcase(os.path.realpath(str(f2))):
            raise PermissionError("simulated lock on extMethod.m")
        real_unlink(path_arg)

    monkeypatch.setattr(os, "unlink", _failing_unlink)
    plan = WorkspaceEditPlan(
        workspace_edit={
            "documentChanges": [
                {
                    "textDocument": {"uri": f1.as_uri(), "version": None},
                    "edits": [{"range": {"start": {"line": 2, "character": 0}, "end": {"line": 3, "character": 0}}, "newText": ""}],
                },
                {"kind": "delete", "uri": f2.as_uri()},
            ]
        }
    )

    with pytest.raises(PermissionError, match="simulated lock"):
        editor._apply_workspace_edit_plan(ls, plan)

    assert f1.read_bytes() == orig_f1_bytes
    assert f2.exists()
    assert server.notify.did_change_watched_files.call_count == 1
    assert sync_mock.call_count == 1
    project.language_server_manager.update_file_change_baseline.assert_called_once()

    # 2. If rollback sync itself fails, raises WorkspaceEditRollbackError (never disguises rollback failure!)
    sync_mock.return_value = MutationSyncFailure(failed_uris=(f1.as_uri(),), reason="MVM crashed during rollback sync")
    with pytest.raises(WorkspaceEditRollbackError) as rb_err:
        editor._apply_workspace_edit_plan(ls, plan)
    assert isinstance(rb_err.value.original_error, PermissionError)
    assert len(rb_err.value.rollback_errors) == 1

    # 3. Post-commit sync failure raises CommittedSyncFailedError (never says "not applied" after disk commit!)
    monkeypatch.setattr(os, "unlink", real_unlink)
    sync_mock.return_value = MutationSyncFailure(failed_uris=(f2.as_uri(),), reason="rehash failed after disk commit")
    with pytest.raises(CommittedSyncFailedError) as sync_err:
        editor._apply_workspace_edit_plan(ls, plan)
    assert not f2.exists()
    assert b"extMethod" not in f1.read_bytes()
    assert len(sync_err.value.executed_operations) == 2
    assert sync_err.value.failed_uris == [f2.as_uri()]


# =============================================================================
# 4. MatlabLanguageServer Protocol Gate, Strict Schema Validation, & Index-Disabled Fail-Closed
# =============================================================================


def _make_started_matlab_ls(
    tmp_path: pathlib.Path,
    *,
    index_workspace: bool = True,
    ignored_paths: list[str] | None = None,
) -> tuple[MatlabLanguageServer, MagicMock]:
    from solidlsp.settings import SolidLSPSettings

    server = MagicMock()
    server.notify = MagicMock()
    server.send_request = MagicMock()
    server.is_running.return_value = True
    server.send.initialize.return_value = {
        "capabilities": {
            "textDocumentSync": 2,
            "documentSymbolProvider": True,
            "hoverProvider": True,
            "diagnosticProvider": {"interFileDependencies": False, "workspaceDiagnostics": False},
            "experimental": {"matlabAnalysisProtocol": {"version": MATLAB_ANALYSIS_PROTOCOL_VERSION}},
        }
    }

    ls = object.__new__(MatlabLanguageServer)
    ls.repository_root_path = str(tmp_path)
    ls._abs_workspace_folders_all = [str(tmp_path.resolve())]
    ls.ls_id = LanguageServerId.MATLAB
    ls.config = LanguageServerConfig(ls_id=ls.ls_id, ignored_paths=ignored_paths or [], is_project_trusted=False)
    ls._ignore_spec = pathspec.PathSpec.from_lines(pathspec.patterns.GitWildMatchPattern, ls.config.ignored_paths)
    ls._matlab_path = "matlab"
    ls._custom_settings = SolidLSPSettings.CustomLSSettings({"index_workspace": index_workspace})
    ls.server_started = True
    ls.open_file_buffers = {}
    ls._encoding = "utf-8"
    ls.language_id = "matlab"
    ls.server = server
    ls._raw_document_symbols_cache = RelativePathCache(
        tmp_path / ".serena_matlab_raw_cache.pkl", "raw document symbol cache", (2, 3), loader=ls._cache_loader, root_path=str(tmp_path)
    )
    ls._document_symbols_cache = RelativePathCache(
        tmp_path / ".serena_matlab_doc_cache.pkl", "document symbol cache", (6, (2, 3)), loader=ls._cache_loader, root_path=str(tmp_path)
    )
    ls.server_ready = threading.Event()
    ls.server_ready.set()
    ls._create_initialize_params = MagicMock(return_value={})
    ls._ensure_reservation_state()
    ls._start_server()
    return ls, server


def _matlab_plan(edit: ls_types.WorkspaceEdit, hashes: dict[str, str] | None = None, directories: list[str] | None = None) -> MutationPlan:
    wire = json.dumps(edit, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    token = MutationPlanToken(
        plan_id="pid",
        edit_digest=hashlib.sha256(wire).hexdigest(),
        resources=_inventory(hashes, directories),
    )
    return MutationPlan(workspace_edit=edit, plan_token=token, operations=_decode_operations(edit))


@pytest.mark.parametrize(
    "excluded",
    ["@Old/private/notes.txt", "@New/private/notes.txt", "@New/New.m", None],
    ids=["original-sidecar", "moved-sidecar", "moved-class", "admitted"],
)
def test_matlab_class_rename_applies_project_rules_to_the_entire_move(tmp_path: Path, excluded: str | None) -> None:
    """Check each affected path, including files moved only by the enclosing folder rename."""
    source, destination = tmp_path / "@Old", tmp_path / "@New"
    (source / "private").mkdir(parents=True)
    class_file = source / "Old.m"
    class_file.write_bytes(b"classdef Old\nend\n")
    sidecar = source / "private" / "notes.txt"
    sidecar.write_bytes(b"notes\n")
    originals = {path: path.read_bytes() for path in (class_file, sidecar)}
    ls, server = _make_started_matlab_ls(tmp_path, ignored_paths=[excluded] if excluded else [])
    cast(Any, ls).invalidate_caches_for_paths = MagicMock()
    editor, _ = _make_code_editor(tmp_path, ls)

    # apply the inner file rename before the enclosing directory changes its name
    edit: ls_types.WorkspaceEdit = {
        "documentChanges": [
            {
                "textDocument": {"uri": class_file.as_uri(), "version": None},
                "edits": [{"range": {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 12}}, "newText": "New"}],
            },
            {"kind": "rename", "oldUri": class_file.as_uri(), "newUri": (source / "New.m").as_uri()},
            {"kind": "rename", "oldUri": source.as_uri(), "newUri": destination.as_uri()},
        ]
    }
    # the v34 server inventories every touched directory, including the empty subtree
    directories = sorted([source.as_uri(), (source / "private").as_uri()])
    plan = _matlab_plan(edit, {path.as_uri(): hashlib.sha256(data).hexdigest() for path, data in originals.items()}, directories)
    if excluded is not None:
        with pytest.raises(ValueError, match=r"Mutation refused.*hidden=1") as refusal:
            editor._apply_workspace_edit_plan(ls, plan)
        assert Path(excluded).name not in str(refusal.value)
        assert {path: path.read_bytes() for path in originals} == originals
        assert not destination.exists()
        server.send_request.assert_not_called()
        return

    # preserve unignored non-MATLAB files in an admitted move
    server.send_request.side_effect = [
        {"outcome": "fresh", "sealedPlanId": "pid"},
        {"outcome": "synced", "workspaceEpoch": 1, "pathEpoch": 2},
    ]
    editor._apply_workspace_edit_plan(ls, plan)
    assert not source.exists()
    assert (destination / "New.m").read_bytes() == b"classdef New\nend\n"
    assert (destination / "private" / "notes.txt").read_bytes() == originals[sidecar]


def test_matlab_admission_refuses_implicit_move_of_local_project_root(tmp_path: Path) -> None:
    """Refuse a server-approved folder move that implicitly moves the local project root."""
    cls_dir = tmp_path / "@Solo"
    local_root = cls_dir / "private"
    local_root.mkdir(parents=True)
    cls_file = cls_dir / "Solo.m"
    original = b"classdef Solo\nend\n"
    cls_file.write_bytes(original)
    inner_file = local_root / "helper.m"
    inner_original = b"function y = helper()\n    y = 1;\nend\n"
    inner_file.write_bytes(inner_original)

    ls, server = _make_started_matlab_ls(local_root)
    ls._abs_workspace_folders_all = [str(tmp_path.resolve())]
    cast(Any, ls).invalidate_caches_for_paths = MagicMock()
    editor, _ = _make_code_editor(local_root, ls)

    edit: ls_types.WorkspaceEdit = {
        "documentChanges": [
            {
                "textDocument": {"uri": cls_file.as_uri(), "version": None},
                "edits": [{"range": {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 13}}, "newText": "New"}],
            },
            {"kind": "rename", "oldUri": cls_file.as_uri(), "newUri": (cls_dir / "New.m").as_uri()},
            {"kind": "rename", "oldUri": cls_dir.as_uri(), "newUri": (tmp_path / "@New").as_uri()},
        ]
    }
    directories = sorted([cls_dir.as_uri(), local_root.as_uri()])
    plan = _matlab_plan(edit, {cls_file.as_uri(): hashlib.sha256(original).hexdigest()}, directories)

    with pytest.raises(ValueError, match="Mutation refused. The operation would move or delete a workspace root.") as refusal:
        editor._apply_workspace_edit_plan(ls, plan)
    assert str(tmp_path) not in str(refusal.value)
    assert cls_file.read_bytes() == original
    assert not (tmp_path / "@New").exists()
    server.send_request.assert_not_called()

    text_edit: ls_types.WorkspaceEdit = {
        "documentChanges": [
            {
                "textDocument": {"uri": inner_file.as_uri(), "version": None},
                "edits": [{"range": {"start": {"line": 1, "character": 8}, "end": {"line": 1, "character": 9}}, "newText": "2"}],
            }
        ]
    }
    inner_plan = _matlab_plan(text_edit, {inner_file.as_uri(): hashlib.sha256(inner_original).hexdigest()})
    server.send_request.side_effect = [
        {"outcome": "fresh", "sealedPlanId": "pid"},
        {"outcome": "synced", "workspaceEpoch": 1, "pathEpoch": 2},
    ]
    editor._apply_workspace_edit_plan(ls, inner_plan)
    assert inner_file.read_bytes() == b"function y = helper()\n    y = 2;\nend\n"


@pytest.mark.parametrize("when", ["before_seal", "during_seal"])
def test_matlab_applies_only_the_edit_bound_to_the_plan(tmp_path: Path, when: str) -> None:
    target = tmp_path / "caller.m"
    original = b"oldFn()\n"
    target.write_bytes(original)
    ls, server = _make_started_matlab_ls(tmp_path)
    cast(Any, ls).invalidate_caches_for_paths = MagicMock()
    editor, _ = _make_code_editor(tmp_path, ls)
    text_edit: ls_types.TextEdit = {
        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 5}},
        "newText": "newFn",
    }
    edit: ls_types.WorkspaceEdit = {"documentChanges": [{"textDocument": {"uri": target.as_uri(), "version": None}, "edits": [text_edit]}]}
    plan = _matlab_plan(edit, {target.as_uri(): hashlib.sha256(original).hexdigest()})

    def respond(method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "matlab/validatePlanFreshness":
            text_edit["newText"] = "wrong"
            return {"outcome": "fresh", "sealedPlanId": "pid"}
        assert method == "matlab/syncAfterWorkspaceMutation"
        return {"outcome": "synced", "workspaceEpoch": 1, "pathEpoch": 1}

    server.send_request.side_effect = respond
    if when == "before_seal":
        text_edit["newText"] = "wrong"
        with pytest.raises(SolidLSPException, match="editDigest"):
            editor._apply_workspace_edit_plan(ls, plan)
        assert target.read_bytes() == original
    else:
        editor._apply_workspace_edit_plan(ls, plan)
        assert target.read_bytes() == b"newFn()\n"


@pytest.mark.parametrize("operation", ["rename", "safeDelete"])
def test_matlab_named_mutation_binds_original_source_and_selector(tmp_path: Path, operation: str) -> None:
    path = tmp_path / "main.m"
    original = b"function main()\r\nend\r\nfunction f0()\r\nend\r\n"
    replacement = original.replace(b"f0", b"f2")
    path.write_bytes(original)
    ls, server = _make_started_matlab_ls(tmp_path)
    editor, _ = _make_code_editor(tmp_path, ls)

    def receive(method: str, params: dict[str, Any]) -> None:
        # change the identifier after capture and before the server can resolve it
        path.write_bytes(replacement)
        raise SolidLSPException("ContentModified")

    server.send_request.side_effect = receive
    with pytest.raises(SolidLSPException, match="ContentModified"):
        if operation == "rename":
            editor.rename_symbol("/f0", path.name, "freshName")
        else:
            editor.safe_delete_symbol("/f0", path.name)

    expected: dict[str, Any] = {
        "operation": operation,
        "target": {
            "kind": "name",
            "source": {"uri": path.as_uri(), "lifecycleState": "closed", "rawByteSha256": hashlib.sha256(original).hexdigest()},
            "selector": {"kind": "namePath", "matchMode": "exact", "segments": [{"name": "f0"}]},
        },
    }
    if operation == "rename":
        expected["newName"] = "freshName"
    server.send_request.assert_called_once_with("matlab/planMutation", expected)
    assert path.read_bytes() == replacement


def _safe_delete_at_declaration(ls: MatlabLanguageServer, relative_path: str) -> MutationPlan | SafeDeleteRefusal:
    snapshot, _ = ls.get_authoritative_navigation().capture_source_view(relative_path)
    target = BoundPositionTarget(source=snapshot, position=NavigationPosition(line=0, character=9))
    return ls.get_authoritative_mutations().plan_safe_delete(target)


def test_matlab_safe_delete_capability_gate_and_strict_schema_validation(tmp_path: pathlib.Path) -> None:
    target = tmp_path / "unused.m"
    target.write_text("function unused()\nend\n", encoding="utf-8")

    # refuse locally when workspace indexing is disabled
    ls, server = _make_started_matlab_ls(tmp_path, index_workspace=False)
    disabled_res = _safe_delete_at_declaration(ls, "unused.m")
    assert isinstance(disabled_res, SafeDeleteRefusal)
    assert disabled_res.code == "unsupported"
    assert "index_workspace" in disabled_res.reason

    # Verify LspApi.safe_delete_symbol refuses cleanly when index_workspace=False and NEVER calls generic delete_symbol()!
    agent = MagicMock()
    project = MagicMock()
    project.project_root = str(tmp_path)
    api = LspApi(agent)
    api._get_project = lambda: project  # type: ignore[method-assign]
    sym = MagicMock()
    sym.relative_path = "unused.m"
    sym.line = 0
    sym.column = 9
    sym.get_name_path.return_value = "unused"
    retriever = MagicMock()
    retriever.project = project
    retriever.find_unique.return_value = sym
    retriever.get_language_server.return_value = ls
    api._create_symbol_retriever = lambda: retriever  # type: ignore[method-assign]

    editor_spy = LanguageServerCodeEditor(retriever)
    delete_spy = MagicMock()
    editor_spy.delete_symbol = delete_spy  # type: ignore[method-assign]
    api._create_ls_code_editor = lambda _sr=None: editor_spy  # type: ignore[method-assign]

    msg = api.safe_delete_symbol("unused", relative_path="unused.m")
    assert "Cannot safely delete" in msg
    assert "index_workspace" in msg
    delete_spy.assert_not_called()

    # refuse inconsistent plans and unexpected evidence fields
    ls, server = _make_started_matlab_ls(tmp_path, index_workspace=True)
    planned = {
        "outcome": "planned",
        "workspaceEdit": {"documentChanges": [{"kind": "delete", "uri": target.as_uri()}]},
        "planToken": {"planId": "p", "editDigest": "a" * 64, "resources": {"files": {}, "directories": []}},
    }
    refused = {
        "outcome": "refused",
        "code": "unsupported",
        "reasonCode": "constructor_only_delete",
        "scan": "complete",
        "blockingSites": [],
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedCandidates": [],
    }
    blocker = {
        "uri": target.as_uri(),
        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}},
        "role": "identifier",
    }
    for bad in (
        {**planned, "code": "partial"},
        {**planned, "blockingSites": [blocker]},
        {**refused, "workspaceEdit": planned["workspaceEdit"]},
        {**refused, "planToken": planned["planToken"]},
        {**refused, "collisions": []},
        {**{k: v for k, v in refused.items() if k not in ("reasonCode", "scan")}, "reason": "Constructor deletion is forbidden"},
    ):
        server.send_request.return_value = bad
        with pytest.raises(SolidLSPException, match="Invalid matlab/planMutation"):
            _safe_delete_at_declaration(ls, "unused.m")

    # preserve contract refusals and reference locations
    server.send_request.return_value = refused
    contract_refusal = _safe_delete_at_declaration(ls, "unused.m")
    assert isinstance(contract_refusal, SafeDeleteRefusal)
    assert contract_refusal.code == "unsupported"
    assert contract_refusal.reason_code == "constructor_only_delete"
    assert contract_refusal.scan == "complete"

    server.send_request.return_value = {
        **refused,
        "code": "rejected",
        "reasonCode": "blocking_references",
        "blockingSites": [blocker],
    }
    refused_with_references = _safe_delete_at_declaration(ls, "unused.m")
    assert isinstance(refused_with_references, SafeDeleteRefusal)
    assert refused_with_references.code == "rejected"
    assert refused_with_references.reason_code == "blocking_references"
    assert len(refused_with_references.blocking_sites) == 1
    assert refused_with_references.blocking_sites[0].role == "identifier"

    # InitializeParams advertises workspace.workspaceEdit documentChanges + delete + retryOnContentModified
    init_params = ls._create_base_initialize_params()
    ws_edit_cap = init_params["capabilities"]["workspace"]["workspaceEdit"]
    assert ws_edit_cap["documentChanges"] is True
    assert "delete" in ws_edit_cap["resourceOperations"]
    retries = init_params["capabilities"]["general"]["staleRequestSupport"]["retryOnContentModified"]
    assert "matlab/planMutation" not in retries
    assert "matlab/validatePlanFreshness" in retries
    assert "matlab/syncAfterWorkspaceMutation" in retries


# =============================================================================
# 5. Round-1 Adversarial Review Regressions (Critical #1-#2, High #1-#11, Med #1-#8, Low #1)
# =============================================================================


def test_review_r1_unterminated_final_line_same_offset_insertions_overlap_and_crlf(tmp_path: pathlib.Path) -> None:
    # Critical #1: unterminated final lines (single-line and multi-line, including astral chars)
    assert TextUtils.get_line_text_at_line("abc", 0) == "abc"
    assert TextUtils.get_line_text_at_line("a\nbc", 1) == "bc"
    assert TextUtils.get_line_text_at_line("a\n😀bc", 1) == "😀bc"
    assert (
        TextUtils.apply_lsp_text_edits(
            "abc",
            [{"range": {"start": {"line": 0, "character": 1}, "end": {"line": 0, "character": 2}}, "newText": "X"}],
        )
        == "aXc"
    )
    assert (
        TextUtils.apply_lsp_text_edits(
            "a\n😀bc",
            [{"range": {"start": {"line": 1, "character": 2}, "end": {"line": 1, "character": 3}}, "newText": "Z"}],
        )
        == "a\n😀Zc"
    )

    # Med #1 + High #8: same-position zero-width insertions preserve LSP array order ("AB"),
    # and overlapping edits fail BEFORE mutating buffer or notifying LS!
    f = tmp_path / "inc.m"
    f.write_text("xy", encoding="utf-8")
    ls, server = _make_dummy_ls(tmp_path)
    with ls.open_file("inc.m") as fb:
        with pytest.raises(ValueError, match="Overlapping TextEdits"):
            ls.apply_text_edits_to_file(
                "inc.m",
                [
                    ls_types.TextEdit(
                        range=ls_types.Range(start=ls_types.Position(line=0, character=0), end=ls_types.Position(line=0, character=2)),
                        newText="1",
                    ),
                    ls_types.TextEdit(
                        range=ls_types.Range(start=ls_types.Position(line=0, character=1), end=ls_types.Position(line=0, character=2)),
                        newText="2",
                    ),
                ],
            )
        assert fb.contents == "xy"
        assert server.notify.did_change_text_document.call_count == 0

        ls.apply_text_edits_to_file(
            "inc.m",
            [
                ls_types.TextEdit(
                    range=ls_types.Range(start=ls_types.Position(line=0, character=1), end=ls_types.Position(line=0, character=1)),
                    newText="A",
                ),
                ls_types.TextEdit(
                    range=ls_types.Range(start=ls_types.Position(line=0, character=1), end=ls_types.Position(line=0, character=1)),
                    newText="B",
                ),
            ],
        )
        assert fb.contents == "xABy"

    # High #7: CRLF `newText` and mixed line endings do NOT produce `\r\r\n`
    mixed_file = tmp_path / "mixed.m"
    mixed_file.write_bytes(b"a = 1;\r\nb = 2;\nc = 3;")
    editor, _project = _make_code_editor(tmp_path, ls)
    editor._apply_workspace_edit_plan(
        ls,
        WorkspaceEditPlan(
            workspace_edit={
                "documentChanges": [
                    {
                        "textDocument": {"uri": mixed_file.as_uri(), "version": None},
                        "edits": [
                            {
                                "range": {"start": {"line": 1, "character": 0}, "end": {"line": 1, "character": 6}},
                                "newText": "x = 10;\r\ny = 20;",
                            }
                        ],
                    }
                ]
            }
        ),
    )
    assert mixed_file.read_bytes() == b"a = 1;\r\nx = 10;\r\ny = 20;\nc = 3;"


def test_review_r1_nested_root_strict_bools_case_only_rename_and_hash_coverage(tmp_path: pathlib.Path) -> None:
    proj = tmp_path / "proj"
    nested_lib = proj / "lib"
    nested_lib.mkdir(parents=True)
    foo = nested_lib / "Foo.m"
    foo.write_text("function Foo()\nend\n", encoding="utf-8")

    ls, _server = _make_dummy_ls(proj, extra_roots=[str(nested_lib)])
    editor, _project = _make_code_editor(proj, ls)

    # High #1: deleting nested allowed root P/lib MUST be refused even though it is inside P!
    with pytest.raises(ValueError, match="Refusing to delete or rename workspace root"):
        editor._apply_workspace_edit_plan(
            ls,
            WorkspaceEditPlan(
                workspace_edit={"documentChanges": [{"kind": "delete", "uri": nested_lib.as_uri(), "options": {"recursive": True}}]}
            ),
        )
    assert nested_lib.exists()

    # High #10: non-boolean option strings like "false" MUST be rejected!
    with pytest.raises(ValueError, match="must be a boolean"):
        editor._apply_workspace_edit_plan(
            ls,
            WorkspaceEditPlan(
                workspace_edit={"documentChanges": [{"kind": "delete", "uri": foo.as_uri(), "options": {"recursive": "false"}}]}
            ),
        )

    # High #5: an incomplete resource inventory MUST fail closed!
    token_missing_hash = MutationPlanToken(plan_id="p", edit_digest="b" * 64, resources=_inventory())
    ls.validate_plan_freshness = MagicMock(return_value=SealedPlan(sealed_plan_id="p"))  # type: ignore[method-assign]
    missing_hash_edit: ls_types.WorkspaceEdit = {"documentChanges": [{"kind": "delete", "uri": foo.as_uri()}]}
    with pytest.raises(ValueError, match="missing 1 touched file"):
        editor._apply_workspace_edit_plan(
            ls,
            MutationPlan(
                workspace_edit=missing_hash_edit,
                plan_token=token_missing_hash,
                operations=_decode_operations(missing_hash_edit),
            ),
        )
    assert foo.exists()

    # High #3: case-only rename Foo.m -> foo.m with overwrite=True succeeds cleanly via temp sibling without unlinking itself!
    lower_foo = nested_lib / "foo.m"
    editor._apply_workspace_edit_plan(
        ls,
        WorkspaceEditPlan(
            workspace_edit={
                "documentChanges": [
                    {"kind": "rename", "oldUri": foo.as_uri(), "newUri": lower_foo.as_uri(), "options": {"overwrite": True}}
                ]
            }
        ),
    )
    assert lower_foo.exists()
    assert "foo.m" in os.listdir(nested_lib)
    assert lower_foo.read_text(encoding="utf-8") == "function Foo()\nend\n"


def test_review_r1_rollback_preserves_failed_backup_and_emits_changed_for_restored_overwrite(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = tmp_path / "a.m"
    dst = tmp_path / "b.m"
    boom = tmp_path / "c.m"
    src.write_text("function a()\nend\n", encoding="utf-8")
    dst.write_text("function b()\nend\n", encoding="utf-8")
    boom.write_text("function c()\nend\n", encoding="utf-8")

    ls, server = _make_dummy_ls(tmp_path)
    editor, _project = _make_code_editor(tmp_path, ls)

    # High #6: overwrite rename a -> b followed by failed delete of c restores BOTH a and b
    # and MUST emit Changed(b) — NEVER Deleted(b)!
    real_unlink = os.unlink

    def _fail_c(p: str) -> None:
        if os.path.normcase(os.path.realpath(p)) == os.path.normcase(os.path.realpath(str(boom))):
            raise PermissionError("locked c.m")
        real_unlink(p)

    monkeypatch.setattr(os, "unlink", _fail_c)
    with pytest.raises(PermissionError, match="locked c.m"):
        editor._apply_workspace_edit_plan(
            ls,
            WorkspaceEditPlan(
                workspace_edit={
                    "documentChanges": [
                        {"kind": "rename", "oldUri": src.as_uri(), "newUri": dst.as_uri(), "options": {"overwrite": True}},
                        {"kind": "delete", "uri": boom.as_uri()},
                    ]
                }
            ),
        )
    assert src.read_text(encoding="utf-8") == "function a()\nend\n"
    assert dst.read_text(encoding="utf-8") == "function b()\nend\n"
    changes = server.notify.did_change_watched_files.call_args.args[0]["changes"]
    assert not any(ev["uri"] == dst.as_uri() and ev["type"] == FileChangeType.Deleted for ev in changes)
    assert any(ev["uri"] == dst.as_uri() and ev["type"] == FileChangeType.Changed for ev in changes)

    # Critical #2: failed recursive-delete rollback preserves backup dir and names it in WorkspaceEditRollbackError!
    monkeypatch.setattr(os, "unlink", real_unlink)
    target_dir = tmp_path / "keep_tree"
    target_dir.mkdir()
    (target_dir / "inside.m").write_text("x = 1;\n", encoding="utf-8")

    real_rename = os.rename
    calls = {"count": 0}

    def _fail_restore_rename(s: str, d: str) -> None:
        calls["count"] += 1
        if calls["count"] >= 2:
            raise PermissionError("cannot restore dir")
        real_rename(s, d)

    monkeypatch.setattr(os, "rename", _fail_restore_rename)
    monkeypatch.setattr(os, "unlink", _fail_c)
    with pytest.raises(WorkspaceEditRollbackError) as rb_err:
        editor._apply_workspace_edit_plan(
            ls,
            WorkspaceEditPlan(
                workspace_edit={
                    "documentChanges": [
                        {"kind": "delete", "uri": target_dir.as_uri(), "options": {"recursive": True}},
                        {"kind": "delete", "uri": boom.as_uri()},
                    ]
                }
            ),
        )
    assert "backup preserved at" in str(rb_err.value)
    # Verify backup actually survived on disk!
    staged_dirs = [p for p in tmp_path.iterdir() if p.name.startswith(".serena_rollback_")]
    assert len(staged_dirs) == 1
    assert (staged_dirs[0] / "keep_tree" / "inside.m").read_text(encoding="utf-8") == "x = 1;\n"


def test_review_r1_matlab_freshness_and_sync_strict_validation_and_ignore_owner_reservation(tmp_path: pathlib.Path) -> None:
    ls, server = _make_started_matlab_ls(tmp_path, index_workspace=True)

    # Med #8: ignore_owner=True sees reservations even on the transaction's own thread
    f = tmp_path / "own.m"
    f.write_text("function own()\nend\n", encoding="utf-8")
    with ls.reserve_paths([f]):
        assert ls.is_path_reserved(f) is False  # same owner allowed for reentrant open_file
        assert ls.is_path_reserved(f, ignore_owner=True) is True  # polling sees it as reserved!

    # High #11 & Low #1: contradictory freshness / sync payloads rejected!
    plan = _matlab_plan({"documentChanges": [{"kind": "delete", "uri": f.as_uri()}]})
    server.send_request.return_value = {"outcome": "fresh", "sealedPlanId": "pid", "affectedUris": [f.as_uri()]}
    with pytest.raises(SolidLSPException):
        ls.validate_plan_freshness(plan)

    server.send_request.return_value = {"outcome": "stale", "sealedPlanId": "pid", "reasonCode": "disk_content_changed", "affectedUris": []}
    with pytest.raises(SolidLSPException):
        ls.validate_plan_freshness(plan)

    server.send_request.return_value = {"outcome": "stale"}
    with pytest.raises(SolidLSPException):
        ls.validate_plan_freshness(plan)

    server.send_request.return_value = {"outcome": "failed"}
    with pytest.raises(SolidLSPException):
        ls.sync_after_workspace_mutation([f.as_uri()])

    # reject empty text edits in a plan
    server.send_request.return_value = {
        "outcome": "planned",
        "workspaceEdit": {"documentChanges": [{"textDocument": {"uri": f.as_uri(), "version": None}, "edits": []}]},
        "planToken": {"planId": "pid", "editDigest": "d" * 64, "resources": {"files": {}, "directories": []}},
    }
    with pytest.raises(SolidLSPException, match="edits must be a non-empty list"):
        _safe_delete_at_declaration(ls, "own.m")


# =============================================================================
# 6. Round-2 Adversarial Review Regressions (High #1-#5, Med #1-#8, Low #1)
# =============================================================================


def test_review_r2_cr_lf_merge_batch_and_one_past_eof_terminated_docs(tmp_path: pathlib.Path) -> None:
    # High #1: bare CR + adjacent LF insertion in apply_text_edits_to_file must match LSP batch ("\nb", NOT "b")
    f = tmp_path / "cr.m"
    f.write_bytes(b"a\rb")
    ls, server = _make_dummy_ls(tmp_path)
    with ls.open_file("cr.m") as fb:
        fb.contents = "a\rb"
        ls.apply_text_edits_to_file(
            "cr.m",
            [
                ls_types.TextEdit(
                    range=ls_types.Range(start=ls_types.Position(line=0, character=0), end=ls_types.Position(line=1, character=0)),
                    newText="",
                ),
                ls_types.TextEdit(
                    range=ls_types.Range(start=ls_types.Position(line=1, character=0), end=ls_types.Position(line=1, character=0)),
                    newText="\n",
                ),
            ],
        )
        assert fb.contents == "\nb"

    # Med #1: one-past-EOF insertion and deletion on newline-terminated documents ("a\n" and "a\r")
    f2 = tmp_path / "nl.m"
    f2.write_text("a\n", encoding="utf-8")
    with ls.open_file("nl.m") as fb2:
        ls.insert_text_at_position("nl.m", 2, 0, "X")
        assert fb2.contents == "a\n\nX"
    f3 = tmp_path / "nl_del.m"
    f3.write_text("a\n", encoding="utf-8")
    with ls.open_file("nl_del.m") as fb3:
        deleted = ls.delete_text_between_positions(
            "nl_del.m", ls_types.Position(line=0, character=0), ls_types.Position(line=2, character=0)
        )
        assert deleted == "a\n"
        assert fb3.contents == ""


def test_review_r2_chained_dir_rename_reservations_and_token_identity_propagation(tmp_path: pathlib.Path) -> None:
    # High #3: chained RenameFile(A->B), RenameFile(B->C, overwrite=True) must detect open buffer inside C/child.m!
    dir_a = tmp_path / "dirA"
    dir_b = tmp_path / "dirB"
    dir_c = tmp_path / "dirC"
    dir_a.mkdir()
    dir_c.mkdir()
    a_child = dir_a / "fromA.m"
    c_child = dir_c / "child.m"
    a_child.write_text("x = 1;\n", encoding="utf-8")
    c_child.write_text("y = 2;\n", encoding="utf-8")

    ls, server = _make_dummy_ls(tmp_path)
    editor, _project = _make_code_editor(tmp_path, ls)
    edit: Any = {
        "documentChanges": [
            {"kind": "rename", "oldUri": dir_a.as_uri(), "newUri": dir_b.as_uri()},
            {"kind": "rename", "oldUri": dir_b.as_uri(), "newUri": dir_c.as_uri(), "options": {"overwrite": True}},
        ]
    }
    with ls.open_file("dirC/child.m"):
        with pytest.raises(ValueError, match="still open"):
            editor._apply_workspace_edit_plan(ls, WorkspaceEditPlan(workspace_edit=edit))

    # Med #3: token-bound RenameFile(src.m -> dst.m) followed by TextDocumentEdit(dst.m) carries verified source hash identity!
    src = tmp_path / "orig.m"
    dst = tmp_path / "moved.m"
    src.write_text("function orig()\nend\n", encoding="utf-8")
    src_sha = hashlib.sha256(src.read_bytes()).hexdigest()
    ls.validate_plan_freshness = MagicMock(return_value=SealedPlan(sealed_plan_id="p_ren"))  # type: ignore[method-assign]
    ls.sync_after_workspace_mutation = MagicMock(return_value=MutationSynced(workspace_epoch=1, path_epoch=1))  # type: ignore[method-assign]
    token_edit: Any = {
        "documentChanges": [
            {"kind": "rename", "oldUri": src.as_uri(), "newUri": dst.as_uri()},
            {
                "textDocument": {"uri": dst.as_uri(), "version": None},
                "edits": [
                    {
                        "range": {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 13}},
                        "newText": "moved",
                    }
                ],
            },
        ]
    }
    plan = MutationPlan(
        workspace_edit=token_edit,
        plan_token=MutationPlanToken(plan_id="p_ren", edit_digest="e" * 64, resources=_inventory({src.as_uri(): src_sha})),
        operations=_decode_operations(token_edit),
    )
    res = editor._apply_workspace_edit_plan(ls, plan)
    assert len(res.executed_operations) == 2
    assert not src.exists()
    assert dst.read_text(encoding="utf-8") == "function moved()\nend\n"


def test_review_r2_utf8_sig_bom_fidelity_rollback_events_and_baseexception_safety(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Med #4: utf-8-sig projects must NOT duplicate BOM on BOM-present files OR inject BOM on BOM-less files!
    ls, server = _make_dummy_ls(tmp_path)
    editor, _project = _make_code_editor(tmp_path, ls)
    editor.encoding = "utf-8-sig"

    bom_file = tmp_path / "with_bom.m"
    bom_file.write_bytes(b"\xef\xbb\xbfa = 1;\r\n")
    no_bom_file = tmp_path / "no_bom.m"
    no_bom_file.write_bytes(b"b = 2;\r\n")

    bom_edit: Any = {
        "documentChanges": [
            {
                "textDocument": {"uri": bom_file.as_uri(), "version": None},
                "edits": [{"range": {"start": {"line": 0, "character": 4}, "end": {"line": 0, "character": 5}}, "newText": "9"}],
            },
            {
                "textDocument": {"uri": no_bom_file.as_uri(), "version": None},
                "edits": [{"range": {"start": {"line": 0, "character": 4}, "end": {"line": 0, "character": 5}}, "newText": "8"}],
            },
        ]
    }
    editor._apply_workspace_edit_plan(ls, WorkspaceEditPlan(workspace_edit=bom_edit))
    assert bom_file.read_bytes() == b"\xef\xbb\xbfa = 9;\r\n"
    assert no_bom_file.read_bytes() == b"b = 8;\r\n"

    # Med #2: rolled-back CreateFile (absent before AND absent after) must emit NO Deleted event!
    editor.encoding = "utf-8"
    created_file = tmp_path / "temp_created.m"
    boom_file = tmp_path / "boom.m"
    boom_file.write_text("x = 1;\n", encoding="utf-8")
    server.notify.did_change_watched_files.reset_mock()

    real_unlink = os.unlink

    def _fail_unlink_boom(p: str | os.PathLike[str]) -> None:
        if os.path.basename(str(p)) == "boom.m":
            raise PermissionError("simulated failure")
        real_unlink(p)

    monkeypatch.setattr(os, "unlink", _fail_unlink_boom)
    rb_create_edit: Any = {
        "documentChanges": [
            {"kind": "create", "uri": created_file.as_uri()},
            {"kind": "delete", "uri": boom_file.as_uri()},
        ]
    }
    with pytest.raises(PermissionError):
        editor._apply_workspace_edit_plan(ls, WorkspaceEditPlan(workspace_edit=rb_create_edit))
    monkeypatch.setattr(os, "unlink", real_unlink)
    assert not created_file.exists()
    assert boom_file.exists()
    for call in server.notify.did_change_watched_files.call_args_list:
        for ev in call.args[0]["changes"]:
            assert ev["uri"] != created_file.as_uri(), f"Absent->absent rolled-back create must not emit event: {ev}"

    # High #5: KeyboardInterrupt raised right AFTER os.unlink completes on disk still triggers rollback!
    interrupted_file = tmp_path / "interrupt_me.m"
    interrupted_file.write_text("keep me\n", encoding="utf-8")

    def _unlink_then_interrupt(p: str | os.PathLike[str]) -> None:
        real_unlink(p)
        if os.path.basename(str(p)) == "interrupt_me.m":
            raise KeyboardInterrupt("interrupted immediately after unlink")

    monkeypatch.setattr(os, "unlink", _unlink_then_interrupt)
    int_edit: Any = {"documentChanges": [{"kind": "delete", "uri": interrupted_file.as_uri()}]}
    with pytest.raises(KeyboardInterrupt):
        editor._apply_workspace_edit_plan(ls, WorkspaceEditPlan(workspace_edit=int_edit))
    monkeypatch.setattr(os, "unlink", real_unlink)
    assert interrupted_file.exists()
    assert interrupted_file.read_text(encoding="utf-8") == "keep me\n"

    # Med #7: failed rollback backup remains persistently excluded from polling!
    keep_dir = tmp_path / "keep_excl"
    keep_dir.mkdir()
    (keep_dir / "in.m").write_text("v = 1;\n", encoding="utf-8")
    del_fail = tmp_path / "fail_second.m"
    del_fail.write_text("v = 2;\n", encoding="utf-8")

    real_rename = editor._rename_with_retry
    rename_calls = {"n": 0}

    def _fail_second_rename(src: str, dst: str) -> None:
        rename_calls["n"] += 1
        if rename_calls["n"] >= 2:
            raise PermissionError("restore blocked")
        real_rename(src, dst)

    monkeypatch.setattr(editor, "_rename_with_retry", _fail_second_rename)
    monkeypatch.setattr(os, "unlink", lambda p: (_ for _ in ()).throw(PermissionError("boom")))
    excl_edit: Any = {
        "documentChanges": [
            {"kind": "delete", "uri": keep_dir.as_uri(), "options": {"recursive": True}},
            {"kind": "delete", "uri": del_fail.as_uri()},
        ]
    }
    with pytest.raises(WorkspaceEditRollbackError):
        editor._apply_workspace_edit_plan(ls, WorkspaceEditPlan(workspace_edit=excl_edit))
    monkeypatch.setattr(os, "unlink", real_unlink)
    monkeypatch.setattr(editor, "_rename_with_retry", real_rename)
    staged = [p for p in tmp_path.iterdir() if p.name.startswith(".serena_rollback_")]
    assert len(staged) == 1
    assert ls.is_path_reserved(staged[0] / "keep_excl" / "in.m", ignore_owner=True) is True


def test_review_r2_freshness_null_sealed_id_and_missing_reason_rejected(tmp_path: pathlib.Path) -> None:
    ls, server = _make_started_matlab_ls(tmp_path, index_workspace=True)

    f = tmp_path / "a.m"
    f.write_text("function a()\nend\n", encoding="utf-8")
    plan = _matlab_plan({"documentChanges": [{"kind": "delete", "uri": f.as_uri()}]})

    # require a reason code and keep seals exclusive to successful validation
    for bad_fresh in [
        {"outcome": "stale", "sealedPlanId": None, "reasonCode": "plan_inactive", "affectedUris": []},
        {"outcome": "stale", "affectedUris": [f.as_uri()]},
    ]:
        server.send_request.return_value = bad_fresh
        with pytest.raises(SolidLSPException):
            ls.validate_plan_freshness(plan)

    server.send_request.return_value = {"outcome": "failed", "affectedUris": [f.as_uri()]}
    with pytest.raises(SolidLSPException):
        ls.sync_after_workspace_mutation([f.as_uri()])


def test_review_r2_external_ignored_ancestor_baseline_and_poll_lock_serialization(tmp_path: pathlib.Path) -> None:
    # Med #6: external exact-file baseline update must skip files inside ignored ancestor dirs (e.g. `codegen/live.m`)
    project_root = tmp_path / "proj"
    project_root.mkdir()
    ext_root = tmp_path / "ext"
    ignored_dir = ext_root / "codegen"
    ignored_dir.mkdir(parents=True)
    ignored_file = ignored_dir / "live.m"
    ignored_file.write_text("function live()\nend\n", encoding="utf-8")
    good_file = ext_root / "real.m"
    good_file.write_text("function real()\nend\n", encoding="utf-8")

    ls = MagicMock()
    ls._abs_workspace_folders_additional = [str(ext_root)]
    ls.is_ignored_dirname.side_effect = lambda name: name == "codegen"
    ls.get_source_fn_matcher.return_value.is_relevant_filename.side_effect = lambda name: name.endswith(".m")
    ls.is_path_reserved.return_value = False
    ls.server.notify.did_change_watched_files = MagicMock()

    project = MagicMock()
    project.project_root = str(project_root)
    project.ls_file_system_sync_strategy = LanguageServerFileSystemSyncStrategy.FULL
    project.is_trusted.return_value = True
    project.gather_source_files.return_value = []
    project.is_ignored_path.return_value = False

    ls_manager = MagicMock()
    ls_manager.iter_configured_language_servers.return_value = [ls]
    ls_manager.iter_running_language_servers.return_value = [ls]

    notifier = LanguageServerFileChangeNotifier(project, ls_manager, initial_poll=True)
    assert notifier._freshness_last_seen_stats is not None
    assert len(notifier._freshness_last_seen_stats) == 1  # only real.m, NOT codegen/live.m

    # Calling update_baseline_for_paths directly on external ignored descendant must NOT insert codegen/live.m
    notifier.update_baseline_for_paths([ignored_file, good_file])
    assert len(notifier._freshness_last_seen_stats) == 1
    assert notifier.poll_and_notify() == 0  # zero phantom Deleted events!

    # Med #5: holding _poll_lock blocks concurrent poll_and_notify until transaction releases it
    poll_finished = threading.Event()
    notifier._poll_lock.acquire()
    try:
        t = threading.Thread(target=lambda: (notifier.poll_and_notify(), poll_finished.set()))
        t.start()
        assert not poll_finished.wait(timeout=0.05)
    finally:
        notifier._poll_lock.release()
    assert poll_finished.wait(timeout=2.0)
    t.join(timeout=2.0)


def test_review_r3_bom_coordinates_generic_vs_matlab_and_safedelete_op_whitelist(tmp_path: pathlib.Path) -> None:
    # High #1: Plain utf-8 generic server keeps U+FEFF at col 0 (so editing col 1..2 replaces 'a' in BOM+"abc" -> BOM+"Xbc")
    ls_generic, _ = _make_dummy_ls(tmp_path)
    editor, _ = _make_code_editor(tmp_path, ls_generic)
    editor.encoding = "utf-8"

    f_gen = tmp_path / "generic_bom.txt"
    f_gen.write_bytes(b"\xef\xbb\xbfabc\n")
    gen_edit: Any = {
        "documentChanges": [
            {
                "textDocument": {"uri": f_gen.as_uri(), "version": None},
                "edits": [{"range": {"start": {"line": 0, "character": 1}, "end": {"line": 0, "character": 2}}, "newText": "X"}],
            }
        ]
    }
    editor._apply_workspace_edit_plan(ls_generic, WorkspaceEditPlan(workspace_edit=gen_edit))
    assert f_gen.read_bytes() == b"\xef\xbb\xbfXbc\n"

    # High #1: MATLAB LS strips UTF-8 BOM in document positions (so col 0..1 replaces 'a' -> BOM+"Xbc")
    ls_matlab, matlab_server = _make_started_matlab_ls(tmp_path, index_workspace=True)
    ls_matlab._published_diagnostics = {}
    ls_matlab._published_diagnostics_generation_by_uri = {}
    ls_matlab._published_diagnostics_generation = 0
    ls_matlab._published_diagnostics_condition = threading.Condition()
    cast(Any, ls_matlab).sync_after_workspace_mutation = MagicMock(return_value=MutationSynced(workspace_epoch=1, path_epoch=1))

    f_mat = tmp_path / "matlab_bom.m"
    f_mat.write_bytes(b"\xef\xbb\xbfabc\n")
    mat_edit: Any = {
        "documentChanges": [
            {
                "textDocument": {"uri": f_mat.as_uri(), "version": None},
                "edits": [{"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}}, "newText": "X"}],
            }
        ]
    }
    editor._apply_workspace_edit_plan(ls_matlab, WorkspaceEditPlan(workspace_edit=mat_edit))
    assert f_mat.read_bytes() == b"\xef\xbb\xbfXbc\n"

    # reject create and rename operations in a delete plan
    (tmp_path / "unused.m").write_text("function unused()\nend\n", encoding="utf8")
    for bad_op in [
        {"kind": "create", "uri": (tmp_path / "new.m").as_uri()},
        {"kind": "rename", "oldUri": f_mat.as_uri(), "newUri": (tmp_path / "moved.m").as_uri()},
    ]:
        bad_payload = {
            "outcome": "planned",
            "workspaceEdit": {"documentChanges": [bad_op]},
            "planToken": {"planId": "p1", "editDigest": "a" * 64, "resources": {"files": {}, "directories": []}},
        }
        matlab_server.send_request.return_value = bad_payload
        with pytest.raises(SolidLSPException, match=f"unexpected resource operation '{bad_op['kind']}'"):
            _safe_delete_at_declaration(ls_matlab, "unused.m")


def test_review_r3_hash_reverify_walk_errors_commit_events_preflight_and_state_aware_restore(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ls, server = _make_dummy_ls(tmp_path)
    editor, _ = _make_code_editor(tmp_path, ls)
    ls.validate_plan_freshness = MagicMock(return_value=SealedPlan(sealed_plan_id="p_r3"))  # type: ignore[method-assign]

    # High #3a: _collect_descendant_file_paths_lexical raises on os.walk errors rather than silently omitting dirs
    d_err = tmp_path / "err_dir"
    d_err.mkdir()

    def _walk_with_error(_p: str, *, followlinks: bool = False, onerror: Any = None) -> Any:
        if onerror is not None:
            onerror(PermissionError("unreadable subdir"))
        return iter(())

    monkeypatch.setattr(os, "walk", _walk_with_error)
    with pytest.raises(PermissionError, match="unreadable subdir"):
        editor._collect_descendant_file_paths_lexical(str(d_err))
    monkeypatch.undo()

    # High #3b: External write to renamed destination B BEFORE TextDocumentEdit(B) MUST fail hash verification!
    src = tmp_path / "a_r3.m"
    dst = tmp_path / "b_r3.m"
    src.write_text("function a_r3()\nend\n", encoding="utf-8")
    src_sha = hashlib.sha256(src.read_bytes()).hexdigest()

    real_rename = editor._rename_with_retry

    def _tamper_after_rename(s: str, d: str) -> None:
        real_rename(s, d)
        if os.path.basename(d) == "b_r3.m":
            Path(d).write_text("function TAMPERED()\nend\n", encoding="utf-8")

    monkeypatch.setattr(editor, "_rename_with_retry", _tamper_after_rename)
    tamper_edit: Any = {
        "documentChanges": [
            {"kind": "rename", "oldUri": src.as_uri(), "newUri": dst.as_uri()},
            {
                "textDocument": {"uri": dst.as_uri(), "version": None},
                "edits": [{"range": {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 13}}, "newText": "b_r3"}],
            },
        ]
    }
    plan = MutationPlan(
        workspace_edit=tamper_edit,
        plan_token=MutationPlanToken(plan_id="p_r3", edit_digest="b" * 64, resources=_inventory({src.as_uri(): src_sha})),
        operations=_decode_operations(tamper_edit),
    )
    with pytest.raises(ValueError, match="Pre-write content hash mismatch"):
        editor._apply_workspace_edit_plan(ls, plan)
    monkeypatch.undo()
    assert src.exists() and not dst.exists()

    # Med #1: CreateFile(X) + DeleteFile(X) emits ZERO events; Edit(A) + Rename(A->B) emits ONLY Deleted(A) + Created(B)
    x_tmp = tmp_path / "ephemeral.m"
    server.notify.did_change_watched_files.reset_mock()
    cancel_edit: Any = {
        "documentChanges": [
            {"kind": "create", "uri": x_tmp.as_uri()},
            {"kind": "delete", "uri": x_tmp.as_uri()},
        ]
    }
    editor._apply_workspace_edit_plan(ls, WorkspaceEditPlan(workspace_edit=cancel_edit))
    assert not x_tmp.exists()
    assert server.notify.did_change_watched_files.call_count == 0

    src_m1 = tmp_path / "edit_then_move.m"
    dst_m1 = tmp_path / "moved_dest.m"
    src_m1.write_text("x = 1;\n", encoding="utf-8")
    server.notify.did_change_watched_files.reset_mock()
    edit_move: Any = {
        "documentChanges": [
            {
                "textDocument": {"uri": src_m1.as_uri(), "version": None},
                "edits": [{"range": {"start": {"line": 0, "character": 4}, "end": {"line": 0, "character": 5}}, "newText": "2"}],
            },
            {"kind": "rename", "oldUri": src_m1.as_uri(), "newUri": dst_m1.as_uri()},
        ]
    }
    editor._apply_workspace_edit_plan(ls, WorkspaceEditPlan(workspace_edit=edit_move))
    events = [ev for call in server.notify.did_change_watched_files.call_args_list for ev in call.args[0]["changes"]]
    assert {"uri": src_m1.as_uri(), "type": FileChangeType.Deleted} in events
    assert {"uri": dst_m1.as_uri(), "type": FileChangeType.Created} in events
    assert {"uri": src_m1.as_uri(), "type": FileChangeType.Changed} not in events

    # Med #3: DeleteFile(D, recursive=True) followed by CreateFile(D/f.m) & Edit(D/f.m) passes preflight and commits cleanly!
    rec_dir = tmp_path / "recreate_dir"
    rec_dir.mkdir()
    rec_file = rec_dir / "f.m"
    rec_file.write_text("old = 1;\n", encoding="utf-8")
    recreate_edit: Any = {
        "documentChanges": [
            {"kind": "delete", "uri": rec_dir.as_uri(), "options": {"recursive": True}},
            {"kind": "create", "uri": rec_file.as_uri()},
            {
                "textDocument": {"uri": rec_file.as_uri(), "version": None},
                "edits": [{"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 0}}, "newText": "new = 2;\n"}],
            },
        ]
    }
    editor._apply_workspace_edit_plan(ls, WorkspaceEditPlan(workspace_edit=recreate_edit))
    assert rec_file.read_text(encoding="utf-8") == "new = 2;\n"

    # Med #5: Failed write before mutating disk skips no-op restore and raises original OSError (not WorkspaceEditRollbackError)
    ro_file = tmp_path / "fail_write.m"
    ro_file.write_text("orig = 1;\n", encoding="utf-8")
    monkeypatch.setattr("serena.code_editor.write_bytes_atomic", lambda *_a, **_kw: (_ for _ in ()).throw(PermissionError("disk blocked")))
    ro_edit: Any = {
        "documentChanges": [
            {
                "textDocument": {"uri": ro_file.as_uri(), "version": None},
                "edits": [{"range": {"start": {"line": 0, "character": 7}, "end": {"line": 0, "character": 8}}, "newText": "9"}],
            }
        ]
    }
    with pytest.raises(PermissionError, match="disk blocked"):
        editor._apply_workspace_edit_plan(ls, WorkspaceEditPlan(workspace_edit=ro_edit))
    monkeypatch.undo()
    assert ro_file.read_text(encoding="utf-8") == "orig = 1;\n"


def test_review_r3_baseexception_case_only_and_rollback_baseline_sync(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ls, _ = _make_dummy_ls(tmp_path)
    editor, project = _make_code_editor(tmp_path, ls)
    synced_baseline_paths: list[list[Path]] = []
    project.language_server_manager = MagicMock()
    project.language_server_manager.hold_file_change_poll_lock.return_value = nullcontext()
    project.language_server_manager.update_file_change_baseline.side_effect = lambda paths, **_kw: synced_baseline_paths.append(
        [Path(p) for p in paths]
    )

    # Low #1: KeyboardInterrupt right after os.unlink (before mutated_abs_paths.add) STILL updates polling baseline!
    f_low = tmp_path / "low1_target.m"
    f_low.write_text("v = 1;\n", encoding="utf-8")
    real_unlink = os.unlink

    def _unlink_then_ki(p: str | os.PathLike[str]) -> None:
        real_unlink(p)
        if os.path.basename(str(p)) == "low1_target.m":
            raise KeyboardInterrupt("post-unlink interrupt")

    monkeypatch.setattr(os, "unlink", _unlink_then_ki)
    with pytest.raises(KeyboardInterrupt):
        editor._apply_workspace_edit_plan(
            ls, WorkspaceEditPlan(workspace_edit={"documentChanges": [{"kind": "delete", "uri": f_low.as_uri()}]})
        )
    monkeypatch.undo()
    assert f_low.exists()
    assert synced_baseline_paths and any(p.name == "low1_target.m" for p in synced_baseline_paths[-1])

    # High #2a: Case-only rename interrupted right AFTER step 2 syscall completes still undoes back to original casing!
    if sys.platform == "win32":
        c_old = tmp_path / "caseFile.m"
        c_new = tmp_path / "CaseFile.m"
        c_old.write_text("c = 1;\n", encoding="utf-8")
        real_rename = editor._rename_with_retry
        step_count = {"n": 0}

        def _ki_after_step2(s: str, d: str) -> None:
            real_rename(s, d)
            step_count["n"] += 1
            if step_count["n"] == 2:
                raise KeyboardInterrupt("interrupted immediately after step 2")

        monkeypatch.setattr(editor, "_rename_with_retry", _ki_after_step2)
        with pytest.raises(KeyboardInterrupt):
            editor._apply_workspace_edit_plan(
                ls,
                WorkspaceEditPlan(
                    workspace_edit={"documentChanges": [{"kind": "rename", "oldUri": c_old.as_uri(), "newUri": c_new.as_uri()}]}
                ),
            )
        monkeypatch.undo()
        assert "caseFile.m" in os.listdir(tmp_path)


def test_review_r3_symlink_descendant_reservations_and_nested_external_roots(tmp_path: pathlib.Path) -> None:
    # High #4: Open symlinked descendant `Class/alias.m -> outside/real.m` MUST be caught by dir prefix reservation!
    proj_root = tmp_path / "proj"
    cls_dir = proj_root / "Class"
    outside_dir = tmp_path / "outside"
    cls_dir.mkdir(parents=True)
    outside_dir.mkdir(parents=True)
    real_outside = outside_dir / "real.m"
    real_outside.write_text("function real()\nend\n", encoding="utf-8")

    # Use directory junction on Windows (works without admin privileges) to link Class/sub -> outside
    linked_sub = cls_dir / "sub"
    if sys.platform == "win32":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(linked_sub), str(outside_dir)], check=True, capture_output=True)
    else:
        os.symlink(outside_dir, linked_sub)

    ls, _ = _make_dummy_ls(proj_root)
    with ls.open_file(os.path.join("Class", "sub", "real.m"), open_in_ls=False):
        with pytest.raises(ValueError, match="still open"):
            with ls.reserve_paths([cls_dir], [cls_dir], require_no_open_buffers=True):
                pass

    # Med #4: Nested external roots (`LS1` owns `ext/`, `LS2` owns `ext/nested/`) BOTH get `notify_files_created`!
    ext_outer = tmp_path / "ext"
    ext_nested = ext_outer / "nested"
    ext_nested.mkdir(parents=True)

    ls1 = MagicMock()
    ls1._abs_workspace_folders_additional = [str(ext_outer)]
    ls1.is_ignored_dirname.return_value = False
    ls1.get_source_fn_matcher.return_value.is_relevant_filename.side_effect = lambda name: name.endswith(".py")
    ls1.is_path_reserved.return_value = False
    ls1.server.notify.did_change_watched_files = MagicMock()
    ls1.notify_files_created = MagicMock()

    ls2 = MagicMock()
    ls2._abs_workspace_folders_additional = [str(ext_nested)]
    ls2.is_ignored_dirname.return_value = False
    ls2.get_source_fn_matcher.return_value.is_relevant_filename.side_effect = lambda name: name.endswith(".py")
    ls2.is_path_reserved.return_value = False
    ls2.server.notify.did_change_watched_files = MagicMock()
    ls2.notify_files_created = MagicMock()

    project = MagicMock()
    project.project_root = str(proj_root)
    project.ls_file_system_sync_strategy = LanguageServerFileSystemSyncStrategy.FULL
    project.is_trusted.return_value = True
    project.gather_source_files.return_value = []
    project.is_ignored_path.return_value = False

    ls_manager = MagicMock()
    ls_manager.iter_configured_language_servers.return_value = [ls1, ls2]
    ls_manager.iter_running_language_servers.return_value = [ls1, ls2]

    notifier = LanguageServerFileChangeNotifier(project, ls_manager, initial_poll=True)
    new_py = ext_nested / "fresh.py"
    new_py.write_text("x = 1\n", encoding="utf-8")
    assert notifier.poll_and_notify() == 1
    assert ls1.notify_files_created.call_count == 1
    assert ls2.notify_files_created.call_count == 1


def test_review_r4_file_dir_replacement_case_aliases_and_preflight_simulation(tmp_path: pathlib.Path) -> None:
    ls, server = _make_dummy_ls(tmp_path)
    editor, _ = _make_code_editor(tmp_path, ls)

    # High #1a: Same-path file -> dir replacement (`DeleteFile(a.m)` + `RenameFile(d -> a.m)`) emits Deleted(a.m) + Created(a.m) + Created(a.m/x.m)
    a_file = tmp_path / "swap.m"
    a_file.write_text("file = 1;\n", encoding="utf-8")
    d_src = tmp_path / "swap_dir"
    d_src.mkdir()
    (d_src / "x.m").write_text("inside = 1;\n", encoding="utf-8")
    server.notify.did_change_watched_files.reset_mock()

    file_to_dir_edit: Any = {
        "documentChanges": [
            {"kind": "delete", "uri": a_file.as_uri()},
            {"kind": "rename", "oldUri": d_src.as_uri(), "newUri": a_file.as_uri()},
        ]
    }
    editor._apply_workspace_edit_plan(ls, WorkspaceEditPlan(workspace_edit=file_to_dir_edit))
    assert a_file.is_dir() and (a_file / "x.m").is_file()
    evs = [ev for call in server.notify.did_change_watched_files.call_args_list for ev in call.args[0]["changes"]]
    assert {"uri": a_file.as_uri(), "type": FileChangeType.Deleted} in evs
    assert {"uri": a_file.as_uri(), "type": FileChangeType.Created} in evs
    assert {"uri": (a_file / "x.m").as_uri(), "type": FileChangeType.Created} in evs

    # High #1b: Same-path dir -> file replacement (`DeleteFile(a.m, recursive=True)` + `CreateFile(a.m)`) emits Deleted(a.m) + Created(a.m)
    server.notify.did_change_watched_files.reset_mock()
    dir_to_file_edit: Any = {
        "documentChanges": [
            {"kind": "delete", "uri": a_file.as_uri(), "options": {"recursive": True}},
            {"kind": "create", "uri": a_file.as_uri()},
        ]
    }
    editor._apply_workspace_edit_plan(ls, WorkspaceEditPlan(workspace_edit=dir_to_file_edit))
    assert a_file.is_file()
    evs2 = [ev for call in server.notify.did_change_watched_files.call_args_list for ev in call.args[0]["changes"]]
    assert {"uri": a_file.as_uri(), "type": FileChangeType.Deleted} in evs2
    assert {"uri": a_file.as_uri(), "type": FileChangeType.Created} in evs2

    # High #2: Windows multi-component case-only dir rename (`@Foo -> @foo`) AND case-alias edit/delete (`CaseTarget.m` via `casetarget.m`)
    if sys.platform == "win32":
        old_dir = tmp_path / "@FooCls"
        new_dir = tmp_path / "@foocls"
        old_dir.mkdir()
        old_child = old_dir / "Class.m"
        old_child.write_text("classdef FooCls\nend\n", encoding="utf-8")
        server.notify.did_change_watched_files.reset_mock()
        editor._apply_workspace_edit_plan(
            ls,
            WorkspaceEditPlan(
                workspace_edit={"documentChanges": [{"kind": "rename", "oldUri": old_dir.as_uri(), "newUri": new_dir.as_uri()}]}
            ),
        )
        dir_evs = [ev for call in server.notify.did_change_watched_files.call_args_list for ev in call.args[0]["changes"]]
        assert {"uri": old_child.as_uri(), "type": FileChangeType.Deleted} in dir_evs
        assert {"uri": (new_dir / "Class.m").as_uri(), "type": FileChangeType.Created} in dir_evs
        assert {"uri": old_child.as_uri(), "type": FileChangeType.Changed} not in dir_evs
        assert {"uri": (new_dir / "Class.m").as_uri(), "type": FileChangeType.Changed} not in dir_evs

        alias_real = tmp_path / "CaseTarget.m"
        alias_lower = tmp_path / "casetarget.m"
        alias_real.write_text("x = 1;\n", encoding="utf-8")
        server.notify.did_change_watched_files.reset_mock()
        editor._apply_workspace_edit_plan(
            ls,
            WorkspaceEditPlan(
                workspace_edit={
                    "documentChanges": [
                        {
                            "textDocument": {"uri": alias_lower.as_uri(), "version": None},
                            "edits": [
                                {"range": {"start": {"line": 0, "character": 4}, "end": {"line": 0, "character": 5}}, "newText": "7"}
                            ],
                        }
                    ]
                }
            ),
        )
        edit_evs = [ev for call in server.notify.did_change_watched_files.call_args_list for ev in call.args[0]["changes"]]
        assert {"uri": alias_real.as_uri(), "type": FileChangeType.Changed} in edit_evs

        server.notify.did_change_watched_files.reset_mock()
        editor._apply_workspace_edit_plan(
            ls,
            WorkspaceEditPlan(workspace_edit={"documentChanges": [{"kind": "delete", "uri": alias_lower.as_uri()}]}),
        )
        del_evs = [ev for call in server.notify.did_change_watched_files.call_args_list for ev in call.args[0]["changes"]]
        assert {"uri": alias_real.as_uri(), "type": FileChangeType.Deleted} in del_evs

    # Med #1a: Sequential TextDocumentEdits on empty file: insert "\n\n", then insert "x" at (2, 0)
    seq_file = tmp_path / "seq_empty.m"
    seq_file.write_text("", encoding="utf-8")
    seq_edit: Any = {
        "documentChanges": [
            {
                "textDocument": {"uri": seq_file.as_uri(), "version": None},
                "edits": [{"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 0}}, "newText": "\n\n"}],
            },
            {
                "textDocument": {"uri": seq_file.as_uri(), "version": None},
                "edits": [{"range": {"start": {"line": 2, "character": 0}, "end": {"line": 2, "character": 0}}, "newText": "x"}],
            },
        ]
    }
    editor._apply_workspace_edit_plan(ls, WorkspaceEditPlan(workspace_edit=seq_edit))
    assert seq_file.read_text(encoding="utf-8") == "\n\nx"

    # Med #1b: RenameFile(a->b, ignoreIfExists=True) when b exists skips without deleting a; subsequent edit of a succeeds!
    ign_a = tmp_path / "ign_a.m"
    ign_b = tmp_path / "ign_b.m"
    ign_a.write_text("a = 1;\n", encoding="utf-8")
    ign_b.write_text("b = 2;\n", encoding="utf-8")
    ign_edit: Any = {
        "documentChanges": [
            {"kind": "rename", "oldUri": ign_a.as_uri(), "newUri": ign_b.as_uri(), "options": {"ignoreIfExists": True}},
            {
                "textDocument": {"uri": ign_a.as_uri(), "version": None},
                "edits": [{"range": {"start": {"line": 0, "character": 4}, "end": {"line": 0, "character": 5}}, "newText": "9"}],
            },
        ]
    }
    editor._apply_workspace_edit_plan(ls, WorkspaceEditPlan(workspace_edit=ign_edit))
    assert ign_a.read_text(encoding="utf-8") == "a = 9;\n"
    assert ign_b.read_text(encoding="utf-8") == "b = 2;\n"

    # Med #1c: DeleteFile(A/x.m) + RenameFile(B->A, overwrite=True) where B lacks x.m + Edit(A/x.m) fails in PREFLIGHT (zero disk mutation)!
    dir_a = tmp_path / "dirA"
    dir_b = tmp_path / "dirB"
    dir_a.mkdir()
    dir_b.mkdir()
    ax = dir_a / "x.m"
    ax.write_text("orig = 1;\n", encoding="utf-8")
    (dir_b / "other.m").write_text("other = 2;\n", encoding="utf-8")
    bad_tree_edit: Any = {
        "documentChanges": [
            {"kind": "delete", "uri": ax.as_uri()},
            {"kind": "rename", "oldUri": dir_b.as_uri(), "newUri": dir_a.as_uri(), "options": {"overwrite": True}},
            {
                "textDocument": {"uri": ax.as_uri(), "version": None},
                "edits": [{"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 0}}, "newText": "z"}],
            },
        ]
    }
    with pytest.raises(FileNotFoundError):
        editor._apply_workspace_edit_plan(ls, WorkspaceEditPlan(workspace_edit=bad_tree_edit))
    assert ax.exists() and (dir_b / "other.m").exists()


def test_review_r4_polling_case_rename_alias_uris_multi_buffer_resync_and_post_commit_ki(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # High #3 + Med #2a: Polling detects external Windows case-only rename (`PollCase.m -> pollcase.m`),
    # emits lexical URIs on symlink deletion, and resyncs ALL matching open alias buffers!
    proj = tmp_path / "proj"
    proj.mkdir()
    if sys.platform == "win32":
        p_upper = proj / "PollCase.m"
        p_lower = proj / "pollcase.m"
        p_upper.write_text("x = 1;\n", encoding="utf-8")

        class _FakeEntry:
            def __init__(self, rel: str, full: Path) -> None:
                self.rel_path = rel
                self._full = full
                self.dir_entry = MagicMock()
                self.dir_entry.stat.side_effect = lambda: os.stat(self._full)

        ls_poll = MagicMock()
        ls_poll._abs_workspace_folders_additional = []
        ls_poll.is_path_reserved.return_value = False
        ls_poll.is_ignored_path.return_value = False
        ls_poll.server.notify.did_change_watched_files = MagicMock()
        ls_poll.notify_files_created = MagicMock()

        project = MagicMock()
        project.project_root = str(proj)
        project.ls_file_system_sync_strategy = LanguageServerFileSystemSyncStrategy.FULL
        project.is_trusted.return_value = True
        project.gather_source_files.side_effect = lambda: [
            _FakeEntry(name, proj / name) for name in os.listdir(proj) if name.endswith(".m")
        ]
        ls_mgr = MagicMock()
        ls_mgr.iter_configured_language_servers.return_value = [ls_poll]
        ls_mgr.iter_running_language_servers.return_value = [ls_poll]

        notifier = LanguageServerFileChangeNotifier(project, ls_mgr, initial_poll=True)
        # External case-only rename keeping identical stat_sig!
        tmp_mid = proj / "tmp_mid_case.m"
        os.rename(p_upper, tmp_mid)
        os.rename(tmp_mid, p_lower)
        count = notifier.poll_and_notify()
        assert count == 2
        changes = ls_poll.server.notify.did_change_watched_files.call_args.args[0]["changes"]
        assert changes[0] == {"uri": p_upper.as_uri(), "type": FileChangeType.Deleted}
        assert changes[1] == {"uri": p_lower.as_uri(), "type": FileChangeType.Created}

    # Med #2b: resync_open_buffer_for_path resynchronizes EVERY matching open alias buffer!
    out_dir = tmp_path / "out_target"
    out_dir.mkdir()
    real_f = out_dir / "shared.m"
    real_f.write_text("v = 1;\n", encoding="utf-8")
    link1 = proj / "link1"
    link2 = proj / "link2"
    if sys.platform == "win32":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link1), str(out_dir)], check=True, capture_output=True)
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link2), str(out_dir)], check=True, capture_output=True)
    else:
        os.symlink(out_dir, link1)
        os.symlink(out_dir, link2)

    ls_multi, srv_multi = _make_dummy_ls(proj)
    with (
        ls_multi.open_file(os.path.join("link1", "shared.m"), open_in_ls=True),
        ls_multi.open_file(os.path.join("link2", "shared.m"), open_in_ls=True),
    ):
        srv_multi.notify.did_change_text_document.reset_mock()
        real_f.write_text("v = 999;\n", encoding="utf-8")
        assert ls_multi.resync_open_buffer_for_path(real_f) is True
        assert srv_multi.notify.did_change_text_document.call_count == 2

    # Med #3: KeyboardInterrupt during post-commit shutil.rmtree STILL runs sync + persistent exclusion and raises CommittedSyncFailedError!
    ls_pc, srv_pc = _make_dummy_ls(tmp_path)
    editor_pc, _ = _make_code_editor(tmp_path, ls_pc)
    del_dir = tmp_path / "post_commit_ki_dir"
    del_dir.mkdir()
    (del_dir / "m.m").write_text("m = 1;\n", encoding="utf-8")

    def _rmtree_ki(_p: Any, *_a: Any, **_kw: Any) -> None:
        raise KeyboardInterrupt("post-commit cleanup interrupted")

    monkeypatch.setattr("serena.code_editor.shutil.rmtree", _rmtree_ki)
    with pytest.raises(CommittedSyncFailedError) as exc_info:
        editor_pc._apply_workspace_edit_plan(
            ls_pc,
            WorkspaceEditPlan(
                workspace_edit={"documentChanges": [{"kind": "delete", "uri": del_dir.as_uri(), "options": {"recursive": True}}]}
            ),
        )
    monkeypatch.undo()
    assert not del_dir.exists()
    assert isinstance(exc_info.value.__cause__, KeyboardInterrupt)
    assert len(exc_info.value.executed_operations) == 1
    assert srv_pc.notify.did_change_watched_files.call_count == 1
    staged_pc = [p for p in tmp_path.iterdir() if p.name.startswith(".serena_rollback_")]
    assert len(staged_pc) == 1
    assert ls_pc.is_path_reserved(staged_pc[0] / "post_commit_ki_dir" / "m.m", ignore_owner=True) is True


def test_review_r5_case_alias_overwrite_noop_post_commit_and_preflight(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ls, server = _make_dummy_ls(tmp_path)
    editor, _ = _make_code_editor(tmp_path, ls)

    # High #1a + #1b (Windows): case-alias overwrite (`a.m -> b.m` over `B.m`) emits Deleted(a.m), Deleted(B.m), Created(b.m)
    # and passes surviving `b.m` to sync_after_workspace_mutation; rollback restores exact `B.m`; identical lexical URI is no-op!
    if sys.platform == "win32":
        f_a = tmp_path / "a.m"
        f_B = tmp_path / "B.m"
        f_b = tmp_path / "b.m"
        f_a.write_text("a = 1;\n", encoding="utf-8")
        f_B.write_text("B = 2;\n", encoding="utf-8")

        sync_calls: list[list[str]] = []
        orig_sync = ls.sync_after_workspace_mutation

        def _capture_sync(uris: list[str]) -> Any:
            sync_calls.append(list(uris))
            return orig_sync(uris)

        ls.sync_after_workspace_mutation = _capture_sync  # type: ignore[method-assign]
        server.notify.did_change_watched_files.reset_mock()

        editor._apply_workspace_edit_plan(
            ls,
            WorkspaceEditPlan(
                workspace_edit={
                    "documentChanges": [
                        {"kind": "rename", "oldUri": f_a.as_uri(), "newUri": f_b.as_uri(), "options": {"overwrite": True}},
                    ]
                }
            ),
        )
        assert "b.m" in os.listdir(tmp_path)
        assert "B.m" not in os.listdir(tmp_path)
        assert "a.m" not in os.listdir(tmp_path)
        assert f_b.read_text(encoding="utf-8") == "a = 1;\n"
        evs = [ev for call in server.notify.did_change_watched_files.call_args_list for ev in call.args[0]["changes"]]
        assert {"uri": f_a.as_uri(), "type": FileChangeType.Deleted} in evs
        assert {"uri": f_B.as_uri(), "type": FileChangeType.Deleted} in evs
        assert {"uri": f_b.as_uri(), "type": FileChangeType.Created} in evs
        assert len(sync_calls) == 1
        assert f_b.as_uri() in sync_calls[0]
        assert f_B.as_uri() in sync_calls[0]
        assert f_a.as_uri() in sync_calls[0]

        # Rollback of Windows case-alias overwrite restores exact original casing `B.m` AND `a.m`!
        f_a2 = tmp_path / "ra.m"
        f_B2 = tmp_path / "RB.m"
        f_b2 = tmp_path / "rb.m"
        f_a2.write_text("ra = 1;\n", encoding="utf-8")
        f_B2.write_text("RB = 2;\n", encoding="utf-8")
        orig_rename = editor._rename_with_retry
        rename_count = 0

        def _fail_second_rename(src: str, dst: str) -> None:
            nonlocal rename_count
            rename_count += 1
            if rename_count == 2:
                raise OSError("injected rollback failure")
            orig_rename(src, dst)

        monkeypatch.setattr(editor, "_rename_with_retry", _fail_second_rename)
        f_c2 = tmp_path / "rc.m"
        f_c2.write_text("rc = 3;\n", encoding="utf-8")
        with pytest.raises(OSError, match="injected rollback failure"):
            editor._apply_workspace_edit_plan(
                ls,
                WorkspaceEditPlan(
                    workspace_edit={
                        "documentChanges": [
                            {"kind": "rename", "oldUri": f_a2.as_uri(), "newUri": f_b2.as_uri(), "options": {"overwrite": True}},
                            {"kind": "rename", "oldUri": f_c2.as_uri(), "newUri": (tmp_path / "rc_moved.m").as_uri()},
                        ]
                    }
                ),
            )
        monkeypatch.undo()
        names_after_rb = set(os.listdir(tmp_path))
        assert "ra.m" in names_after_rb and "RB.m" in names_after_rb and "rb.m" not in names_after_rb
        assert f_B2.read_text(encoding="utf-8") == "RB = 2;\n"

        # High #1b: Identical lexical URI `RenameFile(foo.m -> foo.m)` when disk has `Foo.m` is a TRUE NO-OP!
        f_Foo = tmp_path / "FooNoop.m"
        f_foo = tmp_path / "foonoop.m"
        f_Foo.write_text("noop = 1;\n", encoding="utf-8")
        server.notify.did_change_watched_files.reset_mock()
        res_noop = editor._apply_workspace_edit_plan(
            ls,
            WorkspaceEditPlan(workspace_edit={"documentChanges": [{"kind": "rename", "oldUri": f_foo.as_uri(), "newUri": f_foo.as_uri()}]}),
        )
        assert res_noop.executed_operations == []
        assert "FooNoop.m" in os.listdir(tmp_path)
        assert "foonoop.m" not in os.listdir(tmp_path)
        assert server.notify.did_change_watched_files.call_count == 0

    # High #3a: Post-commit interrupt inside `_derive_final_state_events()` MUST raise CommittedSyncFailedError with fallback URIs!
    f_pc = tmp_path / "pc_derive.m"
    f_pc.write_text("x = 1;\n", encoding="utf-8")

    def _boom_derive(_state: Any) -> Any:
        raise KeyboardInterrupt("interrupted during event synthesis")

    monkeypatch.setattr(editor, "_derive_final_state_events", _boom_derive)
    with pytest.raises(CommittedSyncFailedError) as exc_derive:
        editor._apply_workspace_edit_plan(
            ls,
            WorkspaceEditPlan(workspace_edit={"documentChanges": [{"kind": "delete", "uri": f_pc.as_uri()}]}),
        )
    monkeypatch.undo()
    assert not f_pc.exists()
    assert isinstance(exc_derive.value.__cause__, KeyboardInterrupt)
    assert len(exc_derive.value.executed_operations) == 1
    assert f_pc.as_uri() in exc_derive.value.failed_uris

    # High #3b + R6 High #1: Post-commit failure during backup/dynamic reservation release MUST still
    # run watched-file notification + sync_after_workspace_mutation AND raise CommittedSyncFailedError!
    del_dir = tmp_path / "pc_res_dir"
    del_dir.mkdir()
    (del_dir / "z.m").write_text("z = 1;\n", encoding="utf-8")
    sync_r6_calls: list[list[str]] = []
    orig_sync_r6 = ls.sync_after_workspace_mutation

    def _capture_sync_r6(uris: list[str]) -> Any:
        sync_r6_calls.append(list(uris))
        return orig_sync_r6(uris)

    monkeypatch.setattr(ls, "sync_after_workspace_mutation", _capture_sync_r6)
    server.notify.did_change_watched_files.reset_mock()
    orig_remove_res = ls.remove_reserved_prefix
    remove_calls = 0

    def _fail_remove_res(token: Any, pfx: Any) -> None:
        nonlocal remove_calls
        remove_calls += 1
        if remove_calls == 1:
            raise KeyboardInterrupt("interrupted releasing reservation")
        orig_remove_res(token, pfx)

    monkeypatch.setattr(ls, "remove_reserved_prefix", _fail_remove_res)
    with pytest.raises(CommittedSyncFailedError) as exc_res:
        editor._apply_workspace_edit_plan(
            ls,
            WorkspaceEditPlan(
                workspace_edit={"documentChanges": [{"kind": "delete", "uri": del_dir.as_uri(), "options": {"recursive": True}}]}
            ),
        )
    monkeypatch.undo()
    assert not del_dir.exists()
    assert isinstance(exc_res.value.__cause__, KeyboardInterrupt)
    assert len(exc_res.value.executed_operations) == 1
    assert len(exc_res.value.failed_uris) >= 1
    assert server.notify.did_change_watched_files.call_count == 1
    assert len(sync_r6_calls) == 1

    # Med #2a: Preflight rejects `CreateFile(node/child.m)` when `node` is an existing or simulated file -> ZERO disk writes!
    done_file = tmp_path / "must_not_be_created.m"
    node_file = tmp_path / "node_is_file"
    node_file.write_text("not a dir\n", encoding="utf-8")
    with pytest.raises(NotADirectoryError):
        editor._apply_workspace_edit_plan(
            ls,
            WorkspaceEditPlan(
                workspace_edit={
                    "documentChanges": [
                        {"kind": "create", "uri": done_file.as_uri()},
                        {"kind": "create", "uri": (node_file / "child.m").as_uri()},
                    ]
                }
            ),
        )
    assert not done_file.exists()

    sim_node = tmp_path / "sim_node_file"
    with pytest.raises(NotADirectoryError):
        editor._apply_workspace_edit_plan(
            ls,
            WorkspaceEditPlan(
                workspace_edit={
                    "documentChanges": [
                        {"kind": "create", "uri": done_file.as_uri()},
                        {"kind": "create", "uri": sim_node.as_uri()},
                        {"kind": "create", "uri": (sim_node / "child.m").as_uri()},
                    ]
                }
            ),
        )
    assert not done_file.exists()
    assert not sim_node.exists()

    # Med #2b: Preflight rejects `CreateFile(existing_dir, overwrite=True)` and `ignoreIfExists=True` -> ZERO disk writes!
    existing_dir = tmp_path / "existing_dir_target"
    existing_dir.mkdir()
    for opts in ({"overwrite": True}, {"overwrite": False}, {"ignoreIfExists": True}):
        with pytest.raises(IsADirectoryError):
            editor._apply_workspace_edit_plan(
                ls,
                WorkspaceEditPlan(
                    workspace_edit={
                        "documentChanges": [
                            {"kind": "create", "uri": done_file.as_uri()},
                            {"kind": "create", "uri": existing_dir.as_uri(), "options": opts},
                        ]
                    }
                ),
            )
        assert not done_file.exists()
        assert existing_dir.is_dir()


def test_review_r5_baseline_alias_retarget_order_and_windows_ancestor_case(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    class _WalkEntry:
        def __init__(self, rel: str, full: Path) -> None:
            self.rel_path = rel
            self._full = full
            self.dir_entry = MagicMock()
            self.dir_entry.stat.side_effect = lambda: os.stat(self._full)

    def _gather_m_files() -> list[_WalkEntry]:
        out: list[_WalkEntry] = []
        for root, _dirs, files in os.walk(proj, followlinks=True):
            for fname in sorted(files):
                if fname.endswith(".m"):
                    full = Path(root, fname)
                    out.append(_WalkEntry(os.path.relpath(full, proj), full))
        return out

    ls_mock = MagicMock()
    ls_mock._abs_workspace_folders_additional = []
    ls_mock.is_path_reserved.return_value = False
    ls_mock.is_ignored_path.side_effect = lambda rel, **_kw: not str(rel).endswith(".m")
    ls_mock.is_ignored_dirname.return_value = False
    ls_mock.get_source_fn_matcher.return_value.is_relevant_filename.side_effect = lambda name: name.endswith(".m")
    ls_mock.server.notify.did_change_watched_files = MagicMock()
    ls_mock.notify_files_created = MagicMock()

    project = MagicMock()
    project.project_root = str(proj)
    project.ls_file_system_sync_strategy = LanguageServerFileSystemSyncStrategy.FULL
    project.is_trusted.return_value = True
    project.gather_source_files.side_effect = _gather_m_files
    project.is_ignored_path.side_effect = lambda rel: not str(rel).endswith(".m")

    ls_mgr = MagicMock()
    ls_mgr.iter_configured_language_servers.return_value = [ls_mock]
    ls_mgr.iter_running_language_servers.return_value = [ls_mock]

    # High #2b: Renamed symlink/junction directory `[newlink, oldlink]` (new BEFORE old) leaves ZERO spurious poll events!
    ext_dir = outside / "shared_dir"
    ext_dir.mkdir()
    (ext_dir / "helper.m").write_text("function helper()\nend\n", encoding="utf-8")
    oldlink = proj / "oldlink"
    newlink = proj / "newlink"
    if sys.platform == "win32":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(oldlink), str(ext_dir)], check=True, capture_output=True)
    else:
        os.symlink(ext_dir, oldlink)

    notifier = LanguageServerFileChangeNotifier(project, ls_mgr, initial_poll=True)
    assert notifier.poll_and_notify() == 0

    # Rename directory link `oldlink -> newlink`, then update baseline with `[newlink, oldlink]` (new first!)
    os.rename(oldlink, newlink)
    notifier.update_baseline_for_paths([newlink, oldlink])
    assert notifier.poll_and_notify() == 0
    assert ls_mock.server.notify.did_change_watched_files.call_count == 0

    # High #2a: Retargeted symlink file `alias.m` (`old.txt` -> `new.txt`) evicts old-target key -> 0 phantom Deleted events!
    old_txt = outside / "old.txt"
    new_txt = outside / "new.txt"
    old_txt.write_text("old = 1;\n", encoding="utf-8")
    new_txt.write_text("new = 2;\n", encoding="utf-8")
    alias_m = proj / "alias.m"
    file_symlink_supported = False
    try:
        os.symlink(old_txt, alias_m)
        file_symlink_supported = True
    except OSError:
        file_symlink_supported = False

    if file_symlink_supported:
        notifier.update_baseline_for_paths([alias_m])
        assert notifier.poll_and_notify() == 0
        os.unlink(alias_m)
        os.symlink(new_txt, alias_m)
        notifier.update_baseline_for_paths([alias_m])
        assert os.path.normcase(str(old_txt.resolve())) not in (notifier._freshness_last_seen_stats or {})
        assert os.path.normcase(str(new_txt.resolve())) in (notifier._freshness_last_seen_stats or {})
        assert notifier.poll_and_notify() == 0
        os.unlink(alias_m)
        notifier.update_baseline_for_paths([alias_m])
    else:
        # Even without Windows file-symlink privilege, verify direct retargeting of a baseline entry whose
        # lexical_path is `alias.m` (previously pointing to `old.txt`) replaced by `alias.m` on disk!
        alias_m.write_text("real = 1;\n", encoding="utf-8")
        from serena.ls_manager import _TrackedSourceFile

        old_key = os.path.normcase(str(old_txt.resolve()))
        assert notifier._freshness_last_seen_stats is not None
        notifier._freshness_last_seen_stats[old_key] = _TrackedSourceFile(
            resolved_path=old_txt.resolve(),
            lexical_path=alias_m,
            open_path="alias.m",
            lexical_name="alias.m",
            is_project_file=True,
            external_root=None,
            stat_sig=(1, 1),
        )
        notifier.update_baseline_for_paths([alias_m])
        assert old_key not in notifier._freshness_last_seen_stats
        assert os.path.normcase(str(alias_m.resolve())) in notifier._freshness_last_seen_stats
        assert notifier.poll_and_notify() == 0
        alias_m.unlink()
        notifier.update_baseline_for_paths([alias_m])

    # Med #1 (Windows): Stale ancestor casing (`@FooCls/Class.m -> @foocls/Class.m`) is rejected across ALL components!
    if sys.platform == "win32":
        old_cls = proj / "@FooCls"
        new_cls = proj / "@foocls"
        old_cls.mkdir()
        (old_cls / "Class.m").write_text("classdef FooCls\nend\n", encoding="utf-8")
        notifier.update_baseline_for_paths([old_cls])
        assert notifier.poll_and_notify() == 0

        tmp_cls = proj / "@tmp_cls_swap"
        os.rename(old_cls, tmp_cls)
        os.rename(tmp_cls, new_cls)
        # Pass stale ancestor inputs AFTER live inputs (worst-case order!) — must NEVER repopulate `@FooCls/Class.m`!
        notifier.update_baseline_for_paths([new_cls, new_cls / "Class.m", old_cls, old_cls / "Class.m"])
        assert notifier._freshness_last_seen_stats is not None
        cls_key = os.path.normcase(str((new_cls / "Class.m").resolve()))
        assert cls_key in notifier._freshness_last_seen_stats
        assert "@foocls" in str(notifier._freshness_last_seen_stats[cls_key].lexical_path)
        assert "@FooCls" not in str(notifier._freshness_last_seen_stats[cls_key].lexical_path)
        assert notifier.poll_and_notify() == 0
        assert ls_mock.server.notify.did_change_watched_files.call_count == 0

    # R6 High #2: Retargeting alias to an independently tracked in-project target keeps direct target
    # as canonical winner (matching polling's deterministic deduplication -> 0 phantom events!).
    dir_old = proj / "direct_old"
    dir_new = proj / "direct_new"
    dir_old.mkdir()
    dir_new.mkdir()
    (dir_old / "old_direct.m").write_text("o = 1;\n", encoding="utf-8")
    new_direct_file = dir_new / "new_direct.m"
    new_direct_file.write_text("n = 2;\n", encoding="utf-8")
    alias_dir = proj / "a_alias_dir"
    if sys.platform == "win32":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(alias_dir), str(dir_old)], check=True, capture_output=True)
    else:
        os.symlink(dir_old, alias_dir)

    notifier_r6 = LanguageServerFileChangeNotifier(project, ls_mgr, initial_poll=True)
    assert notifier_r6.poll_and_notify() == 0
    if sys.platform == "win32":
        os.rmdir(alias_dir)
        subprocess.run(["cmd", "/c", "mklink", "/J", str(alias_dir), str(dir_new)], check=True, capture_output=True)
    else:
        os.unlink(alias_dir)
        os.symlink(dir_new, alias_dir)
    notifier_r6.update_baseline_for_paths([alias_dir])
    assert notifier_r6._freshness_last_seen_stats is not None
    new_direct_key = os.path.normcase(str(new_direct_file.resolve()))
    assert new_direct_key in notifier_r6._freshness_last_seen_stats
    assert notifier_r6._freshness_last_seen_stats[new_direct_key].lexical_path == new_direct_file.resolve()
    assert notifier_r6.poll_and_notify() == 0
    assert ls_mock.server.notify.did_change_watched_files.call_count == 0

    # R6 Med #1: Untrusted project (`is_trusted=False`) rejects symlinked/junctioned ancestors in baseline updates!
    untrusted_proj = tmp_path / "untrusted_proj"
    untrusted_proj.mkdir()
    real_sub = untrusted_proj / "real"
    real_sub.mkdir()
    real_x = real_sub / "x.m"
    real_x.write_text("x = 1;\n", encoding="utf-8")
    alias_sub = untrusted_proj / "alias"
    if sys.platform == "win32":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(alias_sub), str(real_sub)], check=True, capture_output=True)
    else:
        os.symlink(real_sub, alias_sub)

    def _gather_untrusted() -> list[_WalkEntry]:
        out: list[_WalkEntry] = []
        for root, dirs, files in os.walk(untrusted_proj, followlinks=False):
            dirs[:] = [d for d in dirs if not (Path(root, d).is_symlink() or getattr(Path(root, d), "is_junction", lambda: False)())]
            for fname in sorted(files):
                if fname.endswith(".m"):
                    full = Path(root, fname)
                    out.append(_WalkEntry(os.path.relpath(full, untrusted_proj), full))
        return out

    untrusted_project = MagicMock()
    untrusted_project.project_root = str(untrusted_proj)
    untrusted_project.ls_file_system_sync_strategy = LanguageServerFileSystemSyncStrategy.FULL
    untrusted_project.is_trusted.return_value = False
    untrusted_project.gather_source_files.side_effect = _gather_untrusted
    untrusted_project.is_ignored_path.side_effect = lambda rel: not str(rel).endswith(".m")
    ls_untrusted = MagicMock()
    ls_untrusted._abs_workspace_folders_additional = []
    ls_untrusted.is_path_reserved.return_value = False
    ls_untrusted.is_ignored_path.side_effect = lambda rel, **_kw: not str(rel).endswith(".m")
    ls_untrusted.is_ignored_dirname.return_value = False
    ls_untrusted.server.notify.did_change_watched_files = MagicMock()
    ls_untrusted.notify_files_created = MagicMock()
    ls_mgr_untrusted = MagicMock()
    ls_mgr_untrusted.iter_configured_language_servers.return_value = [ls_untrusted]
    ls_mgr_untrusted.iter_running_language_servers.return_value = [ls_untrusted]

    notifier_untrusted = LanguageServerFileChangeNotifier(untrusted_project, ls_mgr_untrusted, initial_poll=True)
    assert notifier_untrusted.poll_and_notify() == 0
    # Pass aliased child path AND aliased directory in untrusted project -> must NOT replace `real/x.m` with `alias/x.m`!
    notifier_untrusted.update_baseline_for_paths([alias_sub / "x.m"])
    notifier_untrusted.update_baseline_for_paths([alias_sub])
    assert notifier_untrusted._freshness_last_seen_stats is not None
    rx_key = os.path.normcase(str(real_x.resolve()))
    assert rx_key in notifier_untrusted._freshness_last_seen_stats
    assert notifier_untrusted._freshness_last_seen_stats[rx_key].lexical_path == real_x.resolve()
    assert notifier_untrusted.poll_and_notify() == 0
    assert ls_untrusted.server.notify.did_change_watched_files.call_count == 0

    # R7 High #1: Updating a non-winning alias (`z_link`) or direct ineligible target (`blob.txt`)
    # MUST retain & refresh the deterministic winning alias (`a_link`) rather than discarding it!
    shared_ext = outside / "shared_r7"
    shared_ext.mkdir()
    blob_m = shared_ext / "blob.m"
    blob_m.write_text("v = 1;\n", encoding="utf-8")
    a_link = proj / "a_r7_link"
    z_link = proj / "z_r7_link"
    if sys.platform == "win32":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(a_link), str(shared_ext)], check=True, capture_output=True)
        subprocess.run(["cmd", "/c", "mklink", "/J", str(z_link), str(shared_ext)], check=True, capture_output=True)
    else:
        os.symlink(shared_ext, a_link)
        os.symlink(shared_ext, z_link)

    notifier_r7 = LanguageServerFileChangeNotifier(project, ls_mgr, initial_poll=True)
    assert notifier_r7.poll_and_notify() == 0
    blob_key = os.path.normcase(str(blob_m.resolve()))
    assert notifier_r7._freshness_last_seen_stats is not None
    assert notifier_r7._freshness_last_seen_stats[blob_key].lexical_path == a_link / "blob.m"

    # Update ONLY the losing alias (`z_link/blob.m`) -> winner MUST remain `a_link/blob.m`, 0 poll events!
    notifier_r7.update_baseline_for_paths([z_link / "blob.m"])
    assert notifier_r7._freshness_last_seen_stats[blob_key].lexical_path == a_link / "blob.m"
    assert notifier_r7.poll_and_notify() == 0

    # Modify ineligible outside direct target (`blob.m`) and update baseline via `blob.m` ->
    # refreshes winning alias `a_link/blob.m` stat_sig cleanly, 0 poll events!
    blob_m.write_text("v = 222;\n", encoding="utf-8")
    notifier_r7.update_baseline_for_paths([blob_m])
    assert blob_key in notifier_r7._freshness_last_seen_stats
    assert notifier_r7._freshness_last_seen_stats[blob_key].lexical_path == a_link / "blob.m"
    assert notifier_r7.poll_and_notify() == 0
    assert ls_mock.server.notify.did_change_watched_files.call_count == 0

    # R7 High #2: Real production `walk_dir_entries` + `Project.gather_source_files` in an untrusted
    # project excludes Windows junctions AND Python 3.11 `IO_REPARSE_TAG_MOUNT_POINT` fallback works!
    from serena.config.serena_config import ProjectConfig, SerenaConfig
    from serena.project import Project
    from serena.util.file_system import is_symlink_or_junction, walk_dir_entries

    walked_files = [Path(root, f.name) for root, _dirs, files in walk_dir_entries(str(untrusted_proj), followlinks=False) for f in files]
    assert real_x in walked_files
    assert (alias_sub / "x.m") not in walked_files

    real_proj = Project(
        project_root=str(untrusted_proj),
        project_config=ProjectConfig(
            project_name="untrusted_r7",
            language_servers=[LanguageServerId.MATLAB],
            ignored_paths=[],
            read_only=False,
            ignore_all_files_in_gitignore=False,
        ),
        serena_config=SerenaConfig(gui_log_window=False, web_dashboard=False),
    )
    monkeypatch.setattr(real_proj, "is_trusted", lambda: False)
    gathered_rels = {pf.rel_path.replace("\\", "/") for pf in real_proj.gather_source_files()}
    assert "real/x.m" in gathered_rels
    assert "alias/x.m" not in gathered_rels
    # End-to-end real Project + LanguageServerFileChangeNotifier parity on untrusted junction!
    real_notifier = LanguageServerFileChangeNotifier(real_proj, ls_mgr_untrusted, initial_poll=True)
    real_notifier.update_baseline_for_paths([alias_sub / "x.m", alias_sub])
    assert real_notifier.poll_and_notify() == 0
    assert ls_untrusted.server.notify.did_change_watched_files.call_count == 0

    # Verify cross-version `is_symlink_or_junction` works on real junction AND when `isjunction`/`is_junction` is absent (Py 3.11)
    assert is_symlink_or_junction(alias_sub) is True
    assert is_symlink_or_junction(real_sub) is False
    if sys.platform == "win32":
        with os.scandir(untrusted_proj) as it:
            entries_by_name = {e.name: e for e in it}
        assert is_symlink_or_junction(entries_by_name["alias"]) is True
        assert is_symlink_or_junction(entries_by_name["real"]) is False
        monkeypatch.delattr(os.path, "isjunction", raising=False)
        assert is_symlink_or_junction(alias_sub) is True
        assert is_symlink_or_junction(real_sub) is False
        monkeypatch.undo()


def test_wave6_class_folder_rename_ordering_case_only_and_rollback(tmp_path: pathlib.Path) -> None:
    """End-to-end Wave 6 transactional @Class folder rename: TextDocumentEdits -> inner file -> @Class dir, case-only, and rollback."""
    ls, server = _make_dummy_ls(tmp_path)
    editor, _project = _make_code_editor(tmp_path, ls)

    old_dir = tmp_path / "@MyClass"
    old_dir.mkdir()
    old_cls = old_dir / "MyClass.m"
    old_helper = old_dir / "extStatic.m"
    caller = tmp_path / "useCls.m"

    old_cls.write_text("classdef MyClass\n    methods\n        function obj = MyClass()\n        end\n    end\nend\n", encoding="utf-8")
    old_helper.write_text("function y = extStatic(x)\n    y = x;\nend\n", encoding="utf-8")
    caller.write_text("function o = useCls()\n    o = MyClass();\nend\n", encoding="utf-8")

    # 1. Full @MyClass -> @RenamedClass rename with a token-bound resource inventory (including untouched sibling extStatic.m!)
    token = MutationPlanToken(
        plan_id="rename-cls-1",
        edit_digest="d" * 64,
        resources=_inventory(
            {
                old_cls.as_uri(): hashlib.sha256(old_cls.read_bytes()).hexdigest(),
                old_helper.as_uri(): hashlib.sha256(old_helper.read_bytes()).hexdigest(),
                caller.as_uri(): hashlib.sha256(caller.read_bytes()).hexdigest(),
            }
        ),
    )
    ls.validate_plan_freshness = MagicMock(return_value=SealedPlan(sealed_plan_id="rename-cls-1"))  # type: ignore[method-assign]

    new_inner_cls = old_dir / "RenamedClass.m"
    new_dir = tmp_path / "@RenamedClass"
    edit: Any = {
        "documentChanges": [
            {
                "textDocument": {"uri": old_cls.as_uri(), "version": None},
                "edits": [
                    {"range": {"start": {"line": 2, "character": 23}, "end": {"line": 2, "character": 30}}, "newText": "RenamedClass"},
                    {"range": {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 16}}, "newText": "RenamedClass"},
                ],
            },
            {
                "textDocument": {"uri": caller.as_uri(), "version": None},
                "edits": [
                    {"range": {"start": {"line": 1, "character": 8}, "end": {"line": 1, "character": 15}}, "newText": "RenamedClass"},
                ],
            },
            {
                "kind": "rename",
                "oldUri": old_cls.as_uri(),
                "newUri": new_inner_cls.as_uri(),
                "options": {"overwrite": False, "ignoreIfExists": False},
            },
            {
                "kind": "rename",
                "oldUri": old_dir.as_uri(),
                "newUri": new_dir.as_uri(),
                "options": {"overwrite": False, "ignoreIfExists": False},
            },
        ]
    }

    res = editor._apply_workspace_edit_plan(ls, MutationPlan(workspace_edit=edit, plan_token=token, operations=_decode_operations(edit)))
    assert len(res.executed_operations) == 4
    assert not old_dir.exists()
    assert (new_dir / "RenamedClass.m").exists()
    assert (new_dir / "extStatic.m").exists()
    assert "classdef RenamedClass" in (new_dir / "RenamedClass.m").read_text(encoding="utf-8")
    assert "o = RenamedClass();" in caller.read_text(encoding="utf-8")

    # Verify Deleted events preceded Created events in single watched-files batch
    watched_calls = server.notify.did_change_watched_files.call_args_list
    assert len(watched_calls) == 1
    events = watched_calls[0][0][0]["changes"]
    deleted_indices = [i for i, ev in enumerate(events) if ev["type"] == 3]
    created_indices = [i for i, ev in enumerate(events) if ev["type"] == 1]
    assert deleted_indices and created_indices and max(deleted_indices) < min(created_indices)

    # 2. Windows case-only @RenamedClass -> @renamedClass two-step rename
    server.notify.did_change_watched_files.reset_mock()
    cur_cls = new_dir / "RenamedClass.m"
    cur_helper = new_dir / "extStatic.m"
    case_dir = tmp_path / "@renamedClass"
    case_token = MutationPlanToken(
        plan_id="rename-case-2",
        edit_digest="e" * 64,
        resources=_inventory(
            {
                cur_cls.as_uri(): hashlib.sha256(cur_cls.read_bytes()).hexdigest(),
                cur_helper.as_uri(): hashlib.sha256(cur_helper.read_bytes()).hexdigest(),
                caller.as_uri(): hashlib.sha256(caller.read_bytes()).hexdigest(),
            }
        ),
    )
    ls.validate_plan_freshness = MagicMock(return_value=SealedPlan(sealed_plan_id="rename-case-2"))  # type: ignore[method-assign]
    case_edit: Any = {
        "documentChanges": [
            {
                "textDocument": {"uri": cur_cls.as_uri(), "version": None},
                "edits": [
                    {"range": {"start": {"line": 2, "character": 23}, "end": {"line": 2, "character": 35}}, "newText": "renamedClass"},
                    {"range": {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 21}}, "newText": "renamedClass"},
                ],
            },
            {
                "textDocument": {"uri": caller.as_uri(), "version": None},
                "edits": [
                    {"range": {"start": {"line": 1, "character": 8}, "end": {"line": 1, "character": 20}}, "newText": "renamedClass"},
                ],
            },
            {
                "kind": "rename",
                "oldUri": cur_cls.as_uri(),
                "newUri": (new_dir / "renamedClass.m").as_uri(),
                "options": {"overwrite": False, "ignoreIfExists": False},
            },
            {
                "kind": "rename",
                "oldUri": new_dir.as_uri(),
                "newUri": case_dir.as_uri(),
                "options": {"overwrite": False, "ignoreIfExists": False},
            },
        ]
    }
    editor._apply_workspace_edit_plan(
        ls, MutationPlan(workspace_edit=case_edit, plan_token=case_token, operations=_decode_operations(case_edit))
    )
    assert "@renamedClass" in os.listdir(tmp_path)
    assert "renamedClass.m" in os.listdir(case_dir)
    assert "extStatic.m" in os.listdir(case_dir)
    assert "classdef renamedClass" in (case_dir / "renamedClass.m").read_text(encoding="utf-8")

    # 3. Medium #2: applier itself MUST reject mixed TextDocumentEdit + RenameFile entries
    mixed_edit: Any = {
        "documentChanges": [
            {
                "kind": "rename",
                "oldUri": (case_dir / "renamedClass.m").as_uri(),
                "newUri": (case_dir / "mixed.m").as_uri(),
                "textDocument": {"uri": (case_dir / "renamedClass.m").as_uri(), "version": None},
                "edits": [{"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}}, "newText": "X"}],
            }
        ]
    }
    with pytest.raises(ValueError, match="mixing TextDocumentEdit and resource-operation"):
        editor._apply_workspace_edit_plan(ls, WorkspaceEditPlan(workspace_edit=mixed_edit))

    # 4. Low #5: Real failure-injection rollback tests AFTER inner-file rename AND AFTER outer @Class dir rename
    orig_cls_bytes = (case_dir / "renamedClass.m").read_bytes()
    orig_helper_bytes = (case_dir / "extStatic.m").read_bytes()
    orig_caller_bytes = caller.read_bytes()

    rb_dir_dest = tmp_path / "@RollbackCls"
    rb_edit: Any = {
        "documentChanges": [
            {
                "textDocument": {"uri": (case_dir / "renamedClass.m").as_uri(), "version": None},
                "edits": [
                    {"range": {"start": {"line": 2, "character": 23}, "end": {"line": 2, "character": 35}}, "newText": "RollbackCls"},
                    {"range": {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 21}}, "newText": "RollbackCls"},
                ],
            },
            {
                "textDocument": {"uri": caller.as_uri(), "version": None},
                "edits": [
                    {"range": {"start": {"line": 1, "character": 8}, "end": {"line": 1, "character": 20}}, "newText": "RollbackCls"},
                ],
            },
            {"kind": "rename", "oldUri": (case_dir / "renamedClass.m").as_uri(), "newUri": (case_dir / "RollbackCls.m").as_uri()},
            {"kind": "rename", "oldUri": case_dir.as_uri(), "newUri": rb_dir_dest.as_uri()},
        ]
    }

    # 4a. Inject failure on the 2nd rename (outer @Class dir rename, AFTER inner file rename succeeded)
    orig_rename_retry = editor._rename_with_retry
    rename_calls = 0

    def fail_on_outer_dir_rename(src: str, dst: str) -> None:
        nonlocal rename_calls
        rename_calls += 1
        if rename_calls == 2:
            raise OSError("Simulated outer @Class dir rename failure")
        orig_rename_retry(src, dst)

    sync_mock = MagicMock(return_value=MutationSynced(workspace_epoch=1, path_epoch=1))
    ls.sync_after_workspace_mutation = sync_mock  # type: ignore[method-assign]
    server.notify.did_change_watched_files.reset_mock()
    editor._rename_with_retry = fail_on_outer_dir_rename  # type: ignore[method-assign]
    try:
        with pytest.raises(OSError, match="Simulated outer @Class dir rename failure"):
            editor._apply_workspace_edit_plan(ls, WorkspaceEditPlan(workspace_edit=rb_edit))
    finally:
        editor._rename_with_retry = orig_rename_retry

    # Verify complete restoration of directory, filenames, casing, file bytes, and rollback sync barrier!
    assert "@renamedClass" in os.listdir(tmp_path)
    assert not rb_dir_dest.exists()
    assert "renamedClass.m" in os.listdir(case_dir)
    assert "extStatic.m" in os.listdir(case_dir)
    assert (case_dir / "renamedClass.m").read_bytes() == orig_cls_bytes
    assert (case_dir / "extStatic.m").read_bytes() == orig_helper_bytes
    assert caller.read_bytes() == orig_caller_bytes
    assert sync_mock.call_count == 1

    # 4b. Inject failure AFTER outer @Class dir rename succeeded (on a trailing op)
    trailing_file = tmp_path / "trailing.m"
    trailing_file.write_text("function trailing()\nend\n", encoding="utf-8")
    rb_after_outer_edit: Any = {
        "documentChanges": [
            *rb_edit["documentChanges"],
            {"kind": "rename", "oldUri": trailing_file.as_uri(), "newUri": (tmp_path / "trailingMoved.m").as_uri()},
        ]
    }
    rename_calls = 0

    def fail_after_outer_dir_rename(src: str, dst: str) -> None:
        nonlocal rename_calls
        rename_calls += 1
        if rename_calls == 3:
            raise OSError("Simulated failure after outer @Class dir rename")
        orig_rename_retry(src, dst)

    server.notify.did_change_watched_files.reset_mock()
    sync_mock.reset_mock()
    editor._rename_with_retry = fail_after_outer_dir_rename  # type: ignore[method-assign]
    try:
        with pytest.raises(OSError, match="Simulated failure after outer @Class dir rename"):
            editor._apply_workspace_edit_plan(ls, WorkspaceEditPlan(workspace_edit=rb_after_outer_edit))
    finally:
        editor._rename_with_retry = orig_rename_retry

    assert "@renamedClass" in os.listdir(tmp_path)
    assert not rb_dir_dest.exists()
    assert "renamedClass.m" in os.listdir(case_dir)
    assert (case_dir / "renamedClass.m").read_bytes() == orig_cls_bytes
    assert (case_dir / "extStatic.m").read_bytes() == orig_helper_bytes
    assert caller.read_bytes() == orig_caller_bytes
    assert trailing_file.exists()
    assert not (tmp_path / "trailingMoved.m").exists()
    assert sync_mock.call_count == 1


def test_apply_safe_delete_plan_formats_repo_relative_paths(tmp_path: pathlib.Path) -> None:
    """Format safe-delete operation summaries with POSIX repo-relative paths while preserving raw executed_operations."""
    repo = tmp_path / "repo"
    class_dir = repo / "@Solo"
    class_dir.mkdir(parents=True)
    target = class_dir / "Solo.m"
    target.write_text("classdef Solo\nend\n", encoding="utf-8")
    outside = tmp_path / "external.m"
    outside.write_text("function external()\nend\n", encoding="utf-8")

    ls, _server = _make_dummy_ls(repo)
    editor, _project = _make_code_editor(repo, ls)

    raw_ops = [
        f"edit:{repo / 'caller.m'}",
        f"delete:{target}",
        f"delete_dir:{class_dir}",
        f"rename:{repo / 'old.m'}->{repo / 'sub' / 'new.m'}",
        f"delete:{outside}",
    ]
    editor._apply_workspace_edit_plan = MagicMock(  # type: ignore[method-assign]
        return_value=LanguageServerCodeEditor.WorkspaceEditApplyResult(
            executed_operations=list(raw_ops),
            changed_uris=[],
        )
    )

    plan = MutationPlan(
        workspace_edit={"documentChanges": []},
        plan_token=MutationPlanToken(plan_id="p1", edit_digest="a" * 64),
    )
    summary = editor.apply_safe_delete_plan(ls, "Solo", plan)
    assert summary == (
        f"OK (5 operation(s) applied: edit:caller.m, delete:@Solo/Solo.m, delete_dir:@Solo, rename:old.m->sub/new.m, delete:{outside})"
    )
