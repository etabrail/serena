# SPDX-License-Identifier: GPL-3.0-or-later

from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from serena.code_editor import LanguageServerCodeEditor
from serena.config.serena_config import ProjectConfig, SerenaConfig
from serena.project import Project
from serena.symbol import LanguageServerSymbolRetriever
from solidlsp.ls import CodeActionItem, SolidLanguageServer
from solidlsp.ls_config import LanguageServerId
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.lsp_protocol_handler.lsp_types import ErrorCodes
from solidlsp.lsp_protocol_handler.server import LSPError


def _make_editor_and_server(tmp_path: Path, filename: str, raw_bytes: bytes) -> tuple[LanguageServerCodeEditor, MagicMock, Path]:
    file_path = tmp_path / filename
    file_path.write_bytes(raw_bytes)

    project = Project(
        project_root=str(tmp_path),
        project_config=ProjectConfig(
            project_name="fmt_ca_test",
            language_servers=[LanguageServerId.MATLAB],
            ignored_paths=[],
            read_only=False,
            ignore_all_files_in_gitignore=False,
        ),
        serena_config=SerenaConfig(gui_log_window=False, web_dashboard=False),
    )

    ls_mock = MagicMock(spec=SolidLanguageServer)
    ls_mock.server = MagicMock()
    ls_mock.repository_root_path = str(tmp_path)
    ls_mock.is_running.return_value = True
    ls_mock.server_started = True
    ls_mock.strips_utf8_bom_in_document_positions.return_value = True
    ls_mock._abs_workspace_folders_additional = []
    ls_mock.sync_after_workspace_mutation.return_value = None

    import threading

    tx_lock = threading.RLock()
    res_lock = threading.Lock()
    ls_mock._ensure_reservation_state.return_value = (tx_lock, res_lock, {}, {})

    @contextmanager
    def _reserve_paths(*_args, **_kwargs):
        yield "tx-token"

    ls_mock.reserve_paths.side_effect = _reserve_paths

    retriever = MagicMock(spec=LanguageServerSymbolRetriever)
    retriever.get_language_server.return_value = ls_mock
    retriever._project = project
    retriever.project = project

    editor = LanguageServerCodeEditor(retriever)
    return editor, ls_mock, file_path


def test_format_file_preserves_crlf_supports_dry_run_and_short_circuits_noop(tmp_path: Path) -> None:
    orig_bytes = b"if true\r\nx = 1;\r\nend\r\n"
    editor, ls_mock, file_path = _make_editor_and_server(tmp_path, "demo.m", orig_bytes)

    # Server returns LF-only replacement text (simulating formatCode.m on an unpatched server)
    ls_mock.request_document_formatting.return_value = [
        {
            "range": {"start": {"line": 0, "character": 0}, "end": {"line": 3, "character": 0}},
            "newText": "if true\n    x = 1;\nend\n",
        }
    ]

    # Dry run previews diff without mutating disk
    dry = editor.format_file("demo.m", dry_run=True)
    assert dry.changed is True
    assert dry.dry_run is True
    assert "+    x = 1;" in dry.diff
    assert file_path.read_bytes() == orig_bytes

    # Apply formats and preserves uniform CRLF
    applied = editor.format_file("demo.m", dry_run=False)
    assert applied.changed is True
    assert applied.dry_run is False
    assert file_path.read_bytes() == b"if true\r\n    x = 1;\r\nend\r\n"

    # Second pass with identical formatted result is a zero-write no-op
    ls_mock.server.notify.did_change_watched_files.reset_mock()
    noop = editor.format_file("demo.m", dry_run=False)
    assert noop.changed is False
    assert noop.num_edits == 0
    ls_mock.server.notify.did_change_watched_files.assert_not_called()


def test_format_file_rejects_toctou_disk_modification(tmp_path: Path) -> None:
    orig_bytes = b"if true\nx = 1;\nend\n"
    editor, ls_mock, file_path = _make_editor_and_server(tmp_path, "race.m", orig_bytes)

    def _mutate_during_request(*_args, **_kwargs):
        file_path.write_bytes(b"if true\nx = 999;\nend\n")
        return [
            {
                "range": {"start": {"line": 0, "character": 0}, "end": {"line": 3, "character": 0}},
                "newText": "if true\n    x = 1;\nend\n",
            }
        ]

    ls_mock.request_document_formatting.side_effect = _mutate_during_request
    with pytest.raises(ValueError, match="hash|modified|mismatch|changed"):
        editor.format_file("race.m", dry_run=False)
    # Concurrent disk write was preserved, not clobbered!
    assert file_path.read_bytes() == b"if true\nx = 999;\nend\n"


def test_apply_code_action_dry_run_apply_and_refusals(tmp_path: Path) -> None:
    orig_bytes = b"\xef\xbb\xbfx = 1\n"  # UTF-8 BOM + missing semicolon
    editor, ls_mock, file_path = _make_editor_and_server(tmp_path, "fixme.m", orig_bytes)
    uri = file_path.as_uri()

    fix_action = CodeActionItem(
        action_id="a1b2c3d4e5f6",
        title="Add semicolon",
        kind="quickfix",
        is_preferred=True,
        diagnostic_messages=("Terminate statement with semicolon",),
        workspace_edit={
            "documentChanges": [
                {
                    "textDocument": {"uri": uri, "version": 1},
                    "edits": [
                        {
                            # Standard LSP TextDocument coordinates count leading U+FEFF on line 0:
                            # "\ufeffx = 1" -> index 6 is immediately after "1".
                            "range": {"start": {"line": 0, "character": 6}, "end": {"line": 0, "character": 6}},
                            "newText": ";",
                        }
                    ],
                }
            ]
        },
    )
    cmd_only_action = CodeActionItem(
        action_id="deadbeef0001",
        title="Suppress message NOPRT on this line",
        kind="quickfix",
        command_title="Suppress message NOPRT on this line",
        command_id="matlabls.mlint.suppressOnLine",
    )
    dup_a = CodeActionItem(action_id="dup000000001", title="Duplicate", kind="quickfix", workspace_edit=fix_action.workspace_edit)
    dup_b = CodeActionItem(action_id="dup000000002", title="Duplicate", kind="quickfix", workspace_edit=fix_action.workspace_edit)
    ls_mock.request_code_actions.return_value = [fix_action, cmd_only_action, dup_a, dup_b]

    # Refuses command-only action lacking WorkspaceEdit
    with pytest.raises(ValueError, match="WorkspaceEdit"):
        editor.apply_code_action("fixme.m", action_id="deadbeef0001")

    # Refuses ambiguous title without action_id
    with pytest.raises(ValueError, match="Multiple code actions"):
        editor.apply_code_action("fixme.m", title="Duplicate")

    # Refuses unknown action_id
    with pytest.raises(ValueError, match="No code action matched"):
        editor.apply_code_action("fixme.m", action_id="nonexistent")

    # Dry-run previews change without touching disk
    dry = editor.apply_code_action("fixme.m", action_id="a1b2c3d4e5f6", dry_run=True)
    assert dry.changed is True
    assert dry.dry_run is True
    assert "x = 1;" in dry.diff
    assert file_path.read_bytes() == orig_bytes

    # Real apply commits transactionally and preserves UTF-8 BOM
    applied = editor.apply_code_action("fixme.m", action_id="a1b2c3d4e5f6", dry_run=False)
    assert applied.changed is True
    assert applied.dry_run is False
    assert file_path.read_bytes() == b"\xef\xbb\xbfx = 1;\n"


def test_apply_code_action_rejects_toctou_disk_modification(tmp_path: Path) -> None:
    orig_bytes = b"x = 1\n"
    editor, ls_mock, file_path = _make_editor_and_server(tmp_path, "race_ca.m", orig_bytes)
    uri = file_path.as_uri()
    fix_action = CodeActionItem(
        action_id="a1b2c3d4e5f6",
        title="Add semicolon",
        kind="quickfix",
        workspace_edit={
            "changes": {uri: [{"range": {"start": {"line": 0, "character": 5}, "end": {"line": 0, "character": 5}}, "newText": ";"}]}
        },
    )

    def _mutate_during_code_actions(*_args, **_kwargs):
        file_path.write_bytes(b"x = 999\n")
        return [fix_action]

    ls_mock.request_code_actions.side_effect = _mutate_during_code_actions
    with pytest.raises(ValueError, match="hash|modified|mismatch|changed"):
        editor.apply_code_action("race_ca.m", action_id="a1b2c3d4e5f6", dry_run=False)
    assert file_path.read_bytes() == b"x = 999\n"


class _DummyLS(SolidLanguageServer):
    def _create_base_initialize_params(self) -> dict:
        return {}

    def _start_server(self) -> None:
        pass


def test_request_code_actions_pulls_raw_diagnostics_with_source_inside_same_open_file(tmp_path: Path) -> None:
    src = "x = 1\ny = 2;\n"
    file_path = tmp_path / "linted.m"
    file_path.write_text(src, encoding="utf-8")

    ls = object.__new__(_DummyLS)
    ls.repository_root_path = str(tmp_path)
    ls.server_started = True
    ls._published_diagnostics = {}
    ls._raw_published_diagnostics = {}
    ls._published_diagnostics_generation_by_uri = {}
    ls._published_diagnostics_generation = 0

    import threading

    ls._published_diagnostics_condition = threading.Condition()

    events: list[str] = []
    raw_diag = {
        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 5}},
        "severity": 2,
        "code": "NOPRT",
        "source": "MATLAB",
        "message": "Terminate statement with semicolon",
        "data": {"rule": "noprt"},
    }

    @contextmanager
    def _open_file(rel: str):
        events.append(f"open:{rel}")
        yield SimpleNamespace(contents=src, uri=file_path.as_uri())
        events.append(f"close:{rel}")

    def _pull_diag(_params):
        events.append("pull_diag")
        return {"kind": "full", "items": [raw_diag]}

    captured_code_action_params: dict = {}

    def _code_action(params):
        events.append("code_action")
        captured_code_action_params.update(params)
        return [
            {
                "title": "Add semicolon",
                "kind": "quickfix",
                "diagnostics": [raw_diag],
                "edit": {
                    "changes": {
                        file_path.as_uri(): [
                            {"range": {"start": {"line": 0, "character": 5}, "end": {"line": 0, "character": 5}}, "newText": ";"}
                        ]
                    }
                },
            }
        ]

    ls.open_file = _open_file
    ls._is_pull_diagnostics_authoritative = lambda: True
    ls.server = SimpleNamespace(
        send=SimpleNamespace(text_document_diagnostic=_pull_diag, code_action=_code_action),
        server_capabilities={
            "codeActionProvider": True,
            "diagnosticProvider": True,
            "documentFormattingProvider": True,
            "documentRangeFormattingProvider": True,
        },
    )

    actions = ls.request_code_actions("linted.m", start_line=0, end_line=0)
    assert events == ["open:linted.m", "pull_diag", "code_action", "close:linted.m"]
    assert captured_code_action_params["context"]["diagnostics"] == [raw_diag]
    assert captured_code_action_params["context"]["triggerKind"] == 1
    assert captured_code_action_params["range"] == {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 5}}
    assert len(actions) == 1
    assert actions[0].title == "Add semicolon"
    assert actions[0].is_applicable_edit is True


def test_request_document_formatting_maps_inclusive_line_range(tmp_path: Path) -> None:
    src = "a = 1;\nb = 2;\nc = 3;\n"
    file_path = tmp_path / "range_fmt.m"
    file_path.write_text(src, encoding="utf-8")

    ls = object.__new__(_DummyLS)
    ls.repository_root_path = str(tmp_path)
    ls.server_started = True

    @contextmanager
    def _open_file(_rel: str):
        yield SimpleNamespace(contents=src, uri=file_path.as_uri())

    captured_params: dict = {}

    def _range_formatting(params):
        captured_params.update(params)
        return []

    ls.open_file = _open_file
    ls.server = SimpleNamespace(
        send=SimpleNamespace(range_formatting=_range_formatting),
        server_capabilities={"documentFormattingProvider": True, "documentRangeFormattingProvider": True},
    )

    ls.request_document_formatting("range_fmt.m", start_line=1, end_line=1, tab_size=4, insert_spaces=True)
    assert captured_params["range"] == {"start": {"line": 1, "character": 0}, "end": {"line": 2, "character": 0}}
    assert captured_params["options"] == {"tabSize": 4, "insertSpaces": True}


def test_format_file_never_double_prepends_utf8_bom_and_preserves_uniform_lf(tmp_path: Path) -> None:
    # C2: MATLAB BOM file when formatter returns newText still starting with U+FEFF
    orig_bytes = b"\xef\xbb\xbfif true\nx = 1;\nend\n"
    editor, ls_mock, file_path = _make_editor_and_server(tmp_path, "bom_demo.m", orig_bytes)
    ls_mock.request_document_formatting.return_value = [
        {
            "range": {"start": {"line": 0, "character": 0}, "end": {"line": 3, "character": 0}},
            # Server emits leading U+FEFF AND CRLF on a uniform-LF file!
            "newText": "\ufeffif true\r\n    x = 1;\r\nend\r\n",
        }
    ]
    applied = editor.format_file("bom_demo.m", dry_run=False)
    assert applied.changed is True
    written = file_path.read_bytes()
    assert written == b"\xef\xbb\xbfif true\n    x = 1;\nend\n"
    assert not written.startswith(b"\xef\xbb\xbf\xef\xbb\xbf")


def test_format_file_dry_run_rejects_toctou_modification(tmp_path: Path) -> None:
    orig_bytes = b"if true\nx = 1;\nend\n"
    editor, ls_mock, file_path = _make_editor_and_server(tmp_path, "dry_race.m", orig_bytes)

    def _mutate(*_args, **_kwargs):
        file_path.write_bytes(b"if true\nx = 2;\nend\n")
        return [
            {
                "range": {"start": {"line": 0, "character": 0}, "end": {"line": 3, "character": 0}},
                "newText": "if true\n    x = 1;\nend\n",
            }
        ]

    ls_mock.request_document_formatting.side_effect = _mutate
    with pytest.raises(ValueError, match="hash|mismatch|changed"):
        editor.format_file("dry_race.m", dry_run=True)


def test_capability_gate_accepts_empty_options_dicts_and_dynamic_registration(tmp_path: Path) -> None:
    from solidlsp.ls_process import LanguageServerInterface

    # C3: empty dict `{}` means supported per LSP 3.17, and dynamic registration works
    ls = object.__new__(_DummyLS)
    ls.repository_root_path = str(tmp_path)
    ls.server_started = True
    (tmp_path / "a.go").write_text("package main\n", encoding="utf-8")

    class _FakeInterface(LanguageServerInterface):
        def __init__(self) -> None:
            super().__init__("go", lambda _s: 20)
            self.sent: list[dict] = []

        def is_running(self) -> bool:
            return True

        def _start(self) -> None:
            pass

        def _stop(self, timeout: float) -> None:
            pass

        def _send_payload(self, payload: dict) -> None:
            self.sent.append(payload)

    iface = _FakeInterface()
    iface.server_capabilities = {
        "documentFormattingProvider": {},
        "documentRangeFormattingProvider": False,
        "codeActionProvider": {},
    }
    iface.on_request("client/registerCapability", lambda _p: None)
    iface.on_request("client/unregisterCapability", lambda _p: None)
    ls.server = iface

    assert ls.supports_document_formatting() is True
    assert ls.supports_code_actions() is True
    assert ls.supports_document_range_formatting() is False

    # Dynamic registration enables rangeFormatting and unregistration disables it again
    iface._request_handler(
        {
            "id": 99,
            "method": "client/registerCapability",
            "params": {"registrations": [{"id": "reg-1", "method": "textDocument/rangeFormatting"}]},
        }
    )
    assert ls.supports_document_range_formatting() is True

    iface._request_handler(
        {
            "id": 100,
            "method": "client/unregisterCapability",
            "params": {"unregisterations": [{"id": "reg-1", "method": "textDocument/rangeFormatting"}]},
        }
    )
    assert ls.supports_document_range_formatting() is False


def test_apply_code_action_multi_op_create_and_edit_disabled_confirmation_and_resolve(tmp_path: Path) -> None:
    orig_bytes = b"x = 1;\r\n"
    editor, ls_mock, file_path = _make_editor_and_server(tmp_path, "main.m", orig_bytes)
    new_file_path = tmp_path / "helper.m"

    # H5: CreateFile + TextDocumentEdit in same WorkspaceEdit works in both dry_run and apply without FileNotFoundError!
    multi_op_action = CodeActionItem(
        action_id="multi0000001",
        title="Extract helper file",
        kind="refactor.extract",
        workspace_edit={
            "documentChanges": [
                {"kind": "create", "uri": new_file_path.as_uri()},
                {
                    "textDocument": {"uri": new_file_path.as_uri(), "version": None},
                    "edits": [
                        {
                            "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 0}},
                            "newText": "function helper()\nend\n",
                        }
                    ],
                },
                {
                    "textDocument": {"uri": file_path.as_uri(), "version": 1},
                    "edits": [
                        {
                            "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 6}},
                            "newText": "x = 1;\nhelper();",
                        }
                    ],
                },
            ]
        },
    )
    disabled_action = CodeActionItem(
        action_id="dis000000001",
        title="Disabled fix",
        kind="quickfix",
        disabled_reason="Not applicable here",
        workspace_edit={"changes": {file_path.as_uri(): []}},
    )
    confirm_action = CodeActionItem(
        action_id="conf00000001",
        title="Destructive fix",
        kind="quickfix",
        requires_confirmation=True,
        confirmation_descriptions=("Delete unused module: Removes file permanently",),
        workspace_edit={"changes": {file_path.as_uri(): []}},
    )
    dual_action = CodeActionItem(
        action_id="dual00000001",
        title="Edit plus command",
        kind="quickfix",
        command_id="server.postEdit",
        workspace_edit={"changes": {file_path.as_uri(): []}},
    )
    lazy_action = CodeActionItem(
        action_id="lazy00000001",
        title="Lazy fix",
        kind="quickfix",
        is_resolvable=True,
        raw_action_={"title": "Lazy fix", "data": {"id": 1}},
    )
    ls_mock.request_code_actions.return_value = [multi_op_action, disabled_action, confirm_action, dual_action, lazy_action]

    # Disabled, confirmation-requiring, and dual edit+command actions are refused and report is_applicable_edit=False (M4)
    assert disabled_action.is_applicable_edit is False
    assert confirm_action.is_applicable_edit is False
    assert dual_action.is_applicable_edit is False
    with pytest.raises(ValueError, match="disabled"):
        editor.apply_code_action("main.m", action_id="dis000000001")
    with pytest.raises(ValueError, match="confirmation"):
        editor.apply_code_action("main.m", action_id="conf00000001")
    with pytest.raises(ValueError, match="server command"):
        editor.apply_code_action("main.m", action_id="dual00000001")

    # Lazy action resolves via resolve_code_action
    ls_mock.resolve_code_action.return_value = CodeActionItem(
        action_id="lazy00000001",
        title="Lazy fix",
        kind="quickfix",
        workspace_edit={
            "changes": {
                file_path.as_uri(): [{"range": {"start": {"line": 0, "character": 4}, "end": {"line": 0, "character": 5}}, "newText": "2"}]
            }
        },
    )
    lazy_dry = editor.apply_code_action("main.m", action_id="lazy00000001", dry_run=True)
    assert lazy_dry.changed is True
    assert "+x = 2;" in lazy_dry.diff

    # Multi-op CreateFile + TextDocumentEdit dry_run and apply succeed AND preserve CRLF on main.m!
    dry = editor.apply_code_action("main.m", action_id="multi0000001", dry_run=True)
    assert dry.changed is True
    assert "helper.m" in dry.affected_files
    assert "function helper()" in dry.diff
    assert not new_file_path.exists()

    applied = editor.apply_code_action("main.m", action_id="multi0000001", dry_run=False)
    assert applied.changed is True
    assert new_file_path.read_text(encoding="utf-8") == "function helper()\nend\n"
    assert file_path.read_bytes() == b"x = 1;\r\nhelper();\r\n"


def test_lsp_text_edit_batch_clamps_whole_file_past_eof_end_sentinel() -> None:
    from solidlsp.ls_utils import TextUtils

    # M8: formatters like black/pylsp, yaml-ls, marksman emit end.line = 2147483647
    updated = TextUtils.apply_lsp_text_edits(
        "a=1\nb=2\n",
        [{"range": {"start": {"line": 0, "character": 0}, "end": {"line": 2147483647, "character": 0}}, "newText": "a = 1\nb = 2\n"}],
    )
    assert updated == "a = 1\nb = 2\n"


def test_code_action_normalization_only_kinds_utf16_range_and_renderer_truncation() -> None:
    import json

    from serena.repl.api.lsp_api import LspCodeActions, LspCodeActionsRenderer, LspFormatFileRenderer, LspFormatFileResult

    # H6: UTF-16 EOL length on astral line (😀 is 2 UTF-16 code units -> "😀x" has UTF-16 length 3)
    rng = SolidLanguageServer._compute_inclusive_line_range("😀x\nnext\n", 0, 0, exclusive_next_line=False)
    assert rng == {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 3}}

    # M6: distinct command arguments produce distinct action_ids; client-side only_kinds filters prefixes
    actions = SolidLanguageServer._normalize_code_action_items(
        [
            {"title": "Apply fix", "kind": "quickfix.lint", "command": {"title": "Fix", "command": "cmd", "arguments": [1]}},
            {"title": "Apply fix", "kind": "quickfix.lint", "command": {"title": "Fix", "command": "cmd", "arguments": [2]}},
            {"title": "Refactor", "kind": "refactor.extract", "edit": {"changes": {}}},
        ],
        only_kinds=["quickfix"],
    )
    assert len(actions) == 2
    assert actions[0].action_id != actions[1].action_id

    # M10: dual edit+command exposes command_id; LspFormatFileRenderer keeps header on diff truncation
    fake_agent = SimpleNamespace(serena_config=SimpleNamespace(default_max_tool_answer_chars=20000))
    dual = CodeActionItem(
        action_id="abc123",
        title="Dual action",
        kind="quickfix",
        workspace_edit={"changes": {}},
        command_id="server.postHook",
    )
    rendered_actions = LspCodeActions([dual], LspCodeActionsRenderer(fake_agent, -1)).represent()
    parsed = json.loads(rendered_actions)
    assert parsed[0]["command_id"] == "server.postHook"

    huge_diff = "\n".join(f"+line {i}" for i in range(200))
    fmt_res = LanguageServerCodeEditor.FormatFileResult(
        relative_path="big.m",
        changed=True,
        dry_run=True,
        num_edits=1,
        diff=huge_diff,
    )
    short_fmt = LspFormatFileResult(fmt_res, LspFormatFileRenderer(fake_agent, 180)).represent()
    assert "Dry-run formatting preview for 'big.m'" in short_fmt
    assert len(short_fmt) <= 180


def test_type_hierarchy_enabled_by_default_for_non_matlab_servers(tmp_path: Path) -> None:
    # C1: SolidLanguageServer with default supports_type_hierarchy_request() == False still probes prepareTypeHierarchy
    ls = object.__new__(_DummyLS)
    ls.repository_root_path = str(tmp_path)
    ls.server_started = True
    ls.ls_id = "java"
    (tmp_path / "Base.java").write_text("class Base {}\n", encoding="utf-8")

    called = {"prepare": 0}

    @contextmanager
    def _open_file(_rel: str):
        yield SimpleNamespace(contents="class Base {}\n", uri=(tmp_path / "Base.java").as_uri())

    def _prepare(_params):
        called["prepare"] += 1
        return []

    ls.open_file = _open_file
    ls.server = SimpleNamespace(send=SimpleNamespace(prepare_type_hierarchy=_prepare))

    assert ls.supports_type_hierarchy_request() is False
    subtypes, supported = ls.request_type_hierarchy_subtypes_with_status("Base.java", 0, 6)
    assert subtypes == []
    assert supported is True
    assert called["prepare"] == 1


def test_type_hierarchy_failure_of_supporting_server_is_not_reported_as_unsupported(tmp_path: Path) -> None:
    (tmp_path / "Base.java").write_text("class Base {}\n", encoding="utf-8")

    @contextmanager
    def _open_file(_rel: str):
        yield SimpleNamespace(contents="class Base {}\n", uri=(tmp_path / "Base.java").as_uri())

    def _prepare(_params):
        raise SolidLSPException("rejected", cause=LSPError(ErrorCodes.InvalidRequest, "Invalid request"))

    def _server(capabilities: dict) -> _DummyLS:
        ls = object.__new__(_DummyLS)
        ls.repository_root_path = str(tmp_path)
        ls.server_started = True
        ls.ls_id = "java"
        ls.open_file = _open_file
        ls.server = SimpleNamespace(send=SimpleNamespace(prepare_type_hierarchy=_prepare), get_server_capabilities=lambda: capabilities)
        return ls

    with pytest.raises(SolidLSPException, match="rejected"):
        _server({"typeHierarchyProvider": True}).request_type_hierarchy_subtypes("Base.java", 0, 6)

    result = _server({"hoverProvider": True}).request_type_hierarchy_subtypes_with_coverage("Base.java", 0, 6)
    assert result.coverage.status == "unsupported"


def test_apply_code_action_blocks_ignored_create_and_rename_destinations(tmp_path: Path) -> None:
    # C9: CreateFile and RenameFile targeting ignored non-existent paths (.env, ignored_dir/*) must be rejected
    orig_bytes = b"x = 1;\n"
    file_path = tmp_path / "main.m"
    file_path.write_bytes(orig_bytes)

    project = Project(
        project_root=str(tmp_path),
        project_config=ProjectConfig(
            project_name="ignore_guard_test",
            language_servers=[LanguageServerId.MATLAB],
            ignored_paths=[".env", "ignored_dir/**"],
            read_only=False,
            ignore_all_files_in_gitignore=False,
        ),
        serena_config=SerenaConfig(gui_log_window=False, web_dashboard=False),
    )
    ls_mock = MagicMock(spec=SolidLanguageServer)
    ls_mock.server = MagicMock()
    ls_mock.repository_root_path = str(tmp_path)
    ls_mock.is_running.return_value = True
    ls_mock.server_started = True
    ls_mock.strips_utf8_bom_in_document_positions.return_value = True
    ls_mock._abs_workspace_folders_additional = []
    ls_mock.sync_after_workspace_mutation.return_value = None

    @contextmanager
    def _reserve_paths(*_args, **_kwargs):
        yield "tx-token"

    ls_mock.reserve_paths.side_effect = _reserve_paths
    retriever = MagicMock(spec=LanguageServerSymbolRetriever)
    retriever.get_language_server.return_value = ls_mock
    retriever._project = project
    retriever.project = project
    editor = LanguageServerCodeEditor(retriever)

    create_env = CodeActionItem(
        action_id="create_env_1",
        title="Create .env",
        kind="quickfix",
        workspace_edit={"documentChanges": [{"kind": "create", "uri": (tmp_path / ".env").as_uri()}]},
    )
    rename_ignored = CodeActionItem(
        action_id="rename_ign_1",
        title="Move to ignored dir",
        kind="refactor",
        workspace_edit={
            "documentChanges": [
                {
                    "kind": "rename",
                    "oldUri": file_path.as_uri(),
                    "newUri": (tmp_path / "ignored_dir" / "moved.m").as_uri(),
                }
            ]
        },
    )
    ls_mock.request_code_actions.return_value = [create_env, rename_ignored]

    for action_id in ("create_env_1", "rename_ign_1"):
        for dry_run in (True, False):
            with pytest.raises(ValueError, match="ignored"):
                editor.apply_code_action("main.m", action_id=action_id, dry_run=dry_run)
    assert not (tmp_path / ".env").exists()
    assert not (tmp_path / "ignored_dir" / "moved.m").exists()
    assert file_path.exists()


def test_resolve_code_action_opens_file_empty_only_kinds_and_non_text_dry_run_renderer(tmp_path: Path) -> None:
    from serena.repl.api.lsp_api import LspApplyCodeActionRenderer, LspApplyCodeActionResult

    src_file = tmp_path / "demo.m"
    src_file.write_text("x = 1\n", encoding="utf-8")

    # H5: _normalize_code_action_items allows data=None for resolvable actions; L3: only_kinds=[""] matches kind=None
    items = SolidLanguageServer._normalize_code_action_items(
        [{"title": "Untyped lazy fix"}],
        only_kinds=[""],
        resolve_supported=True,
    )
    assert len(items) == 1
    assert items[0].is_resolvable is True

    # H5: resolve_code_action opens relative_file_path while sending codeAction/resolve
    events: list[str] = []
    ls = object.__new__(_DummyLS)
    ls.repository_root_path = str(tmp_path)
    ls.server_started = True

    @contextmanager
    def _open_file(rel: str):
        events.append(f"open:{rel}")
        yield SimpleNamespace(contents="x = 1\n", uri=src_file.as_uri())
        events.append(f"close:{rel}")

    def _resolve(raw: dict):
        events.append("resolve")
        return {**raw, "edit": {"changes": {src_file.as_uri(): []}}}

    ls.open_file = _open_file
    ls.server = SimpleNamespace(
        send=SimpleNamespace(resolve_code_action=_resolve),
        get_server_capabilities=lambda: {"codeActionProvider": {"resolveProvider": True}},
        has_dynamic_registration=lambda _m: False,
    )

    resolved = ls.resolve_code_action(items[0], relative_file_path="demo.m")
    assert events == ["open:demo.m", "resolve", "close:demo.m"]
    assert resolved.workspace_edit is not None

    # L4: non-text dry-run header has no dangling colon
    fake_agent = SimpleNamespace(serena_config=SimpleNamespace(default_max_tool_answer_chars=20000))
    res = LanguageServerCodeEditor.ApplyCodeActionResult(
        relative_path="demo.m",
        action_id="a1",
        title="Delete file",
        changed=True,
        dry_run=True,
        affected_files=("demo.m",),
        diff="",
    )
    rendered = LspApplyCodeActionResult(res, LspApplyCodeActionRenderer(fake_agent, -1)).represent()
    assert not rendered.endswith(":")
    assert "no textual diff" in rendered
