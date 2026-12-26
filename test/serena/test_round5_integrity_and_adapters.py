"""Round 5 behavior-anchored regression tests for Serena core, config, memories, REPL, and SolidLSP adapters."""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from serena.analytics import ReplFacadeMethodUsageStats
from serena.config import serena_config as serena_config_module
from serena.config.serena_config import LineEnding, ProjectConfig, RegisteredProject, SerenaConfig
from serena.memories.memory_manager import MemoryManager
from serena.memories.memory_reference_analysis import (
    MemoryReferenceAnalyzer,
    add_bare_occurrences_prefix,
    find_bare_occurrences,
    iter_long_bare_tokens,
    iter_referenced_names_in_content,
)
from serena.project import Project
from serena.repl.api.lsp_api import LspApi
from serena.repl.facade import ApiScope, Facade
from serena.repl.repl import SerenaRepl
from serena.util.text_utils import MultiFileReplacement
from serena.util.thread import ExecutionResult, execute_with_timeout
from solidlsp.language_servers.clangd_language_server import ClangdLanguageServer
from solidlsp.language_servers.jedi_server import JediServer
from solidlsp.language_servers.msl_lsp_server import _find_symbol_at_position, parse_symbols
from solidlsp.language_servers.some_sass_language_server import SOMESASS_INIT_OPTIONS, SomeSassLanguageServer
from solidlsp.ls import CodeActionItem
from solidlsp.ls_config import LanguageServerId
from solidlsp.ls_process import LanguageServerInterface
from solidlsp.ls_utils import TextUtils
from solidlsp.util.metals_db_utils import MetalsDbStatus, check_metals_db_status
from test.serena.test_code_actions_and_formatting import _make_editor_and_server


def _make_project(tmp_path: Path, *, line_ending: LineEnding = LineEnding.NATIVE) -> Project:
    serena_cfg = SerenaConfig(line_ending=line_ending, gui_log_window=False, web_dashboard=False)
    proj_cfg = ProjectConfig(
        project_name="round5_proj",
        language_servers=[LanguageServerId.PYTHON],
        ignored_paths=[],
        ignore_all_files_in_gitignore=False,
    )
    return Project(project_root=str(tmp_path), project_config=proj_cfg, serena_config=serena_cfg)


def test_line_ending_native_preserves_utf16_crlf(tmp_path: Path) -> None:
    target = tmp_path / "utf16_crlf.txt"
    target.write_bytes("alpha\r\nbeta\r\n".encode("utf-16"))
    assert LineEnding.NATIVE.get_newline_str_for_write(str(target), encoding="utf-16") == "\r\n"


def test_execute_with_timeout_first_terminal_status_wins_and_handles_base_exception() -> None:
    release = threading.Event()
    finished = threading.Event()

    def slow() -> str:
        release.wait(timeout=2.0)
        finished.set()
        return "late_value"

    res = execute_with_timeout(slow, timeout=0.05, function_name="slow")
    assert res.status == ExecutionResult.Status.TIMEOUT

    release.set()
    finished.wait(timeout=2.0)
    time.sleep(0.05)
    assert res.status == ExecutionResult.Status.TIMEOUT
    assert res.result_value is None

    def abort() -> None:
        raise SystemExit(7)

    aborted = execute_with_timeout(abort, timeout=1.0, function_name="abort")
    assert aborted.status == ExecutionResult.Status.EXCEPTION
    assert isinstance(aborted.exception, SystemExit)


def test_repl_isolates_external_project_and_renders_cyclic_or_failing_values() -> None:
    stats = ReplFacadeMethodUsageStats()
    facade = Facade.from_api(LspApi(MagicMock()), ApiScope(), stats=stats)
    repl = SerenaRepl([facade], stats)

    # state set by one execution and never reset must not leak into the next execution
    assert repl.execute(f"s.{facade.name}.set_external_project_('leaked')\ns.{facade.name}.get_external_project_()") == "leaked"
    assert repl.execute(f"s.{facade.name}.get_external_project_()") == "None"

    cyclic_out = repl.execute("a = [1]\na.append(a)\na")
    assert "[...]" in cyclic_out

    bad_str_out = repl.execute("class Bad:\n    def __str__(self):\n        raise RuntimeError('boom')\nBad()")
    assert "RuntimeError" in bad_str_out and "boom" in bad_str_out


def test_memory_dotted_boundaries_global_collision_and_windows_topic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project_serena = tmp_path / ".serena"
    global_dir = tmp_path / "global_memories"
    project_mem_dir = project_serena / "memories"
    (project_mem_dir / "global").mkdir(parents=True)
    (global_dir / "sub").mkdir(parents=True)

    (project_mem_dir / "global.md").write_text("local hijack root", encoding="utf-8")
    (project_mem_dir / "global" / "hijack.md").write_text("local hijack child", encoding="utf-8")
    (project_mem_dir / "v1.md").write_text("Version 1 notes.", encoding="utf-8")
    (project_mem_dir / "v1.2.md").write_text("Version 1.2 notes.", encoding="utf-8")
    (global_dir / "sub" / "note.md").write_text("Global subtopic note.", encoding="utf-8")
    (global_dir / "memory_maintenance.md").write_text("Example mem:nonexistent_placeholder.", encoding="utf-8")

    monkeypatch.setattr(MemoryManager, "_global_memory_dir", global_dir)
    mgr = MemoryManager(serena_data_folder=str(project_serena), project_root=str(tmp_path))

    project_list = mgr.list_project_memories().get_full_list()
    assert "global" not in project_list
    assert "global/hijack" not in project_list
    assert "v1" in project_list

    assert mgr.list_memories(topic="global\\sub").get_full_list() == ["global/sub/note"]

    sample = "See mem:v1.2 and mem:v1. Also auth/login.py and auth/login."
    assert list(iter_referenced_names_in_content(sample)) == ["v1.2", "v1"]
    updated, count = mgr.rename_references_to_memory(sample, "v1", "v1_renamed")
    assert count == 1
    assert "mem:v1.2" in updated
    assert "mem:v1_renamed." in updated

    assert find_bare_occurrences(sample, "auth/login") == 1
    prefixed, pcount = add_bare_occurrences_prefix(sample, "auth/login")
    assert pcount == 1
    assert "auth/login.py" in prefixed
    assert "mem:auth/login." in prefixed
    long_tokens = dict(iter_long_bare_tokens("Check auth/login.py and some_long_memory_name."))
    assert "auth/login.py" in long_tokens
    assert "auth/login" not in long_tokens

    report = MemoryReferenceAnalyzer(mgr).validate_referential_integrity(include_unmarked=False)
    assert all(ref.source_memory != "global/memory_maintenance" for ref in report.stale_references)


def test_config_null_coalescing_duplicate_remove_and_transactional_save(tmp_path: Path) -> None:
    project_dir = tmp_path / "proj_a"
    serena_dir = project_dir / ".serena"
    serena_dir.mkdir(parents=True)
    yml_path = serena_dir / "project.yml"
    yml_path.write_text(
        "project_name: proj_a\n"
        "language_servers: null\n"
        "ls_workspace_folders: null\n"
        "read_only_memory_patterns: null\n"
        "ignored_memory_patterns: null\n"
        "ls_specific_settings: null\n"
        "initial_prompt: null\n"
        "added_modes: null\n"
        "read_only: null\n"
        "ignore_all_files_in_gitignore: null\n"
        "encoding: null\n",
        encoding="utf-8",
    )
    serena_cfg = SerenaConfig(gui_log_window=False, web_dashboard=False)
    cfg = ProjectConfig.load(project_dir, serena_config=serena_cfg)
    assert cfg.language_servers == []
    assert cfg.ls_workspace_folders == ["."]
    assert cfg.read_only_memory_patterns == []
    assert cfg.ignored_memory_patterns == []
    assert cfg.ls_specific_settings == {}
    assert cfg.initial_prompt == ""
    assert cfg.added_modes == []

    # a failure writing project.local.yml must roll back project.yml
    (serena_dir / "project.local.yml").write_text("read_only: true\n", encoding="utf-8")
    loaded = ProjectConfig.load(project_dir, serena_config=serena_cfg)
    original_bytes = yml_path.read_bytes()
    loaded.initial_prompt = "updated prompt"
    real_save_yaml = serena_config_module.save_yaml
    calls: list[str] = []

    def failing_local_save(path: str, data: Any) -> None:
        calls.append(path)
        if path.endswith("project.local.yml"):
            raise OSError("simulated disk full on project.local.yml")
        real_save_yaml(path, data)

    with patch("serena.config.serena_config.save_yaml", side_effect=failing_local_save):
        with pytest.raises(OSError, match="simulated disk full"):
            loaded.save(str(yml_path))
    assert len(calls) == 2
    assert yml_path.read_bytes() == original_bytes

    # ambiguous duplicate project names are rejected rather than removing an arbitrary entry
    p1 = tmp_path / "dup1"
    p2 = tmp_path / "dup2"
    p1.mkdir()
    p2.mkdir()
    sc = SerenaConfig(gui_log_window=False, web_dashboard=False)
    sc.projects = [
        RegisteredProject(str(p1), ProjectConfig(project_name="same", language_servers=[])),
        RegisteredProject(str(p2), ProjectConfig(project_name="same", language_servers=[])),
    ]
    with pytest.raises(ValueError, match="Multiple projects found"):
        sc.remove_project("same")
    assert len(sc.projects) == 2

    # legacy migration never overwrites an existing project.yml and keeps the legacy file intact
    legacy_file = tmp_path / "legacy.yml"
    legacy_text = f"project_root: {project_dir.as_posix()}\n"
    legacy_file.write_text(legacy_text, encoding="utf-8")
    assert SerenaConfig._migrate_out_of_project_config_file(legacy_file) is None
    assert legacy_file.read_text(encoding="utf-8") == legacy_text


class _CrlfPreservingEditor:
    """A minimal code editor which reads raw text and fails on the second write."""

    def __init__(self, project: Project) -> None:
        self.project = project
        self.project_root = project.project_root
        self._write_count = 0

    class _EditedFile:
        def __init__(self, path: Path, editor: _CrlfPreservingEditor) -> None:
            self._path = path
            self._editor = editor
            self._content = path.read_bytes().decode("utf-8")

        def get_contents(self) -> str:
            return self._content

        def set_contents(self, content: str) -> None:
            self._editor._write_count += 1
            if self._editor._write_count == 2:
                raise OSError("disk failure on second file")
            # deliberately rewrite with LF line endings so that rollback must restore exact bytes
            self._path.write_bytes(content.replace("\r\n", "\n").encode("utf-8"))

    @contextmanager
    def edited_file_context(self, relative_path: str) -> Iterator[_EditedFile]:
        yield self._EditedFile(Path(self.project_root) / relative_path, self)

    def restore_raw_bytes(self, relative_path: str, raw_bytes: bytes) -> None:
        (Path(self.project_root) / relative_path).write_bytes(raw_bytes)


def test_multifile_replacement_restores_exact_bytes_after_mid_batch_failure(tmp_path: Path) -> None:
    f1 = tmp_path / "a.txt"
    f2 = tmp_path / "b.txt"
    orig_f1_bytes = b"foo\r\nbar\r\n"
    orig_f2_bytes = b"foo\r\nbaz\r\n"
    f1.write_bytes(orig_f1_bytes)
    f2.write_bytes(orig_f2_bytes)

    project = _make_project(tmp_path)
    plan = MultiFileReplacement(project, needle="foo", repl="qux", mode="literal")
    occurrences = plan.select_all_guarded(expected_count=2)
    with pytest.raises(OSError, match="disk failure on second file"):
        plan.apply(_CrlfPreservingEditor(project), occurrences)

    assert f1.read_bytes() == orig_f1_bytes
    assert f2.read_bytes() == orig_f2_bytes


def test_format_file_and_apply_code_action_use_bom_inclusive_lsp_coordinates(tmp_path: Path) -> None:
    orig_bytes = b"\xef\xbb\xbfx=1;\n"
    editor, ls_mock, file_path = _make_editor_and_server(tmp_path, "bom.m", orig_bytes)
    # standard LSP coordinates count the leading U+FEFF: "\ufeffx=1;" -> [1, 4) is "x=1"
    lsp_edit = {"range": {"start": {"line": 0, "character": 1}, "end": {"line": 0, "character": 4}}, "newText": "x = 1"}
    ls_mock.request_document_formatting.return_value = [lsp_edit]

    dry = editor.format_file("bom.m", dry_run=True)
    assert "+\ufeffx = 1;" in dry.diff
    editor.format_file("bom.m", dry_run=False)
    assert file_path.read_bytes() == b"\xef\xbb\xbfx = 1;\n"

    file_path.write_bytes(orig_bytes)
    ls_mock.request_code_actions.return_value = [
        CodeActionItem(
            action_id="a1",
            title="Space around =",
            kind="quickfix",
            workspace_edit={"changes": {file_path.as_uri(): [lsp_edit]}},
        )
    ]
    ca_dry = editor.apply_code_action("bom.m", action_id="a1", dry_run=True)
    assert "+\ufeffx = 1;" in ca_dry.diff
    editor.apply_code_action("bom.m", action_id="a1", dry_run=False)
    assert file_path.read_bytes() == b"\xef\xbb\xbfx = 1;\n"


def test_text_utils_get_index_clamps_to_line_end_without_splitting_crlf() -> None:
    text = "ab\r\ncd\r\n"
    assert TextUtils.get_index_from_line_col(text, 0, 10) == 2
    assert TextUtils.get_index_from_line_col(text, 1, 99) == 6


def test_metals_unreadable_lock_is_treated_as_active(tmp_path: Path) -> None:
    metals_dir = tmp_path / ".metals"
    metals_dir.mkdir()
    (metals_dir / "metals.mv.db").write_bytes(b"db")
    (metals_dir / "metals.mv.db.lock.db").write_bytes(b"locked")

    with patch("solidlsp.util.metals_db_utils.parse_h2_lock_file", return_value=None):
        status, info = check_metals_db_status(tmp_path)
    assert status == MetalsDbStatus.ACTIVE_INSTANCE
    assert info is not None and info.is_stale is False


def test_msl_symbols_crlf_inline_semicolon_and_ctcp() -> None:
    src = "alias one_liner\r\nalias with_semi {\r\n  echo a ; b\r\n  ; real comment }\r\n}\r\nctcp *:VERSION:*: echo v1\r\n"
    by_name = {s.name: s for s in parse_symbols(src)}
    assert by_name["one_liner"].range.start.line == 0
    assert by_name["one_liner"].range.end.line == 0
    assert by_name["with_semi"].range.start.line == 1
    assert by_name["with_semi"].range.end.line == 4
    ctcp_names = [name for name in by_name if name.startswith("ctcp ")]
    assert len(ctcp_names) == 1
    assert _find_symbol_at_position(src, 5, 2) == ctcp_names[0]


def test_ls_process_generation_guard_prevents_stale_transport_close() -> None:
    class DummyTransport(LanguageServerInterface):
        def _start(self) -> None:
            pass

        def _stop(self, timeout: float) -> None:
            pass

        def _send_payload(self, payload: Any) -> None:
            pass

        def is_running(self) -> bool:
            return True

    transport = DummyTransport(LanguageServerId.PYTHON, determine_log_level=lambda _line: 20)
    transport._session_generation = 2
    transport._transport_closed = False
    transport._mark_transport_closed_and_cancel(RuntimeError("old"), expected_generation=1)
    assert transport._transport_closed is False
    transport._mark_transport_closed_and_cancel(RuntimeError("current"), expected_generation=2)
    assert transport._transport_closed is True


def test_jedi_bom_decorators_clangd_original_db_and_somesass_isolation(tmp_path: Path) -> None:
    assert JediServer._find_decorator_starts("\ufeff@dec\ndef foo():\n    pass\n") == {(1, 4): (0, 1)}

    orig_raw = json.dumps([{"directory": "sub", "command": "cc -c a.c", "file": "a.c"}])
    cc_path = tmp_path / "compile_commands.json"
    cc_path.write_text(orig_raw, encoding="utf-8")
    clangd = object.__new__(ClangdLanguageServer)
    clangd.repository_root_path = str(tmp_path)
    clangd._custom_settings = {"compile_commands_dir": "."}
    out_dir = clangd._prepare_compile_commands()
    assert out_dir is not None
    assert Path(out_dir).resolve() == (tmp_path / ".serena").resolve()
    assert cc_path.read_text(encoding="utf-8") == orig_raw
    transformed = json.loads((tmp_path / ".serena" / "compile_commands.json").read_text(encoding="utf-8"))
    assert os.path.isabs(transformed[0]["directory"])

    resp = SomeSassLanguageServer._handle_workspace_configuration({"items": [{"section": "somesass"}]})
    resp[0]["mutated_marker"] = True
    assert "mutated_marker" not in SOMESASS_INIT_OPTIONS["somesass"]
