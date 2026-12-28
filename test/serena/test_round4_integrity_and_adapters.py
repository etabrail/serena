"""Behavior-anchored Round 4 regression tests for Serena core, dashboard, REPL, and SolidLSP adapters."""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

from serena.agent import SerenaAgent
from serena.code_editor import LanguageServerCodeEditor
from serena.config.serena_config import ProjectConfig, RegisteredProject, SerenaConfig
from serena.dashboard.dashboard_api import RequestRenameMemory, SerenaDashboardAPI
from serena.dashboard.dashboard_tray_manager import SerenaDashboardTrayManager
from serena.project import Project
from serena.tools.query_project_tools import QueryProjectTool
from solidlsp.language_servers.astro_language_server import AstroLanguageServer
from solidlsp.language_servers.basedpyright_server import BasedPyrightLanguageServer
from solidlsp.language_servers.cue_language_server import CueLanguageServer
from solidlsp.language_servers.nixd_ls import NixLanguageServer
from solidlsp.language_servers.pascal_server import PascalLanguageServer
from solidlsp.language_servers.ruby_lsp import RubyLsp
from solidlsp.language_servers.svelte_language_server import SvelteLanguageServer
from solidlsp.language_servers.vue_language_server import VueLanguageServer
from solidlsp.ls import SolidLanguageServer
from solidlsp.ls_config import FilenameMatcher, LanguageServerConfig, LanguageServerId
from solidlsp.ls_process import TCPLanguageServer
from solidlsp.util import metals_db_utils


def test_tray_manager_register_accepts_iso_string_started_at_and_rejects_invalid_payloads() -> None:
    mgr = SerenaDashboardTrayManager(auth_secret="test-secret")
    mgr._update_menu = MagicMock()  # type: ignore[method-assign]
    headers = {"Authorization": "Bearer test-secret"}
    with mgr._app.test_client() as client:
        ok_resp = client.post(
            "/register",
            headers=headers,
            json={
                "port": 24282,
                "pid": os.getpid(),
                "dashboard_url": "http://127.0.0.1:24282/dashboard/index.html",
                "project": "demo",
                "started_at": "2026-12-26T04:00:00",
                "open_viewer": False,
            },
        )
        assert ok_resp.status_code == 200
        assert ok_resp.get_json() == {"status": "registered"}
        assert mgr._instances[24282].started_at == "2026-12-26T04:00:00"

        # Non-string or blank started_at and malformed JSON must return 400 (never 500)
        assert (
            client.post(
                "/register",
                headers=headers,
                json={"port": 24283, "pid": os.getpid(), "dashboard_url": "http://127.0.0.1:24283/dashboard", "started_at": 12345},
            ).status_code
            == 400
        )
        assert (
            client.post(
                "/register",
                headers=headers,
                json={"port": 24283, "pid": os.getpid(), "dashboard_url": "http://127.0.0.1:24283/dashboard", "started_at": "   "},
            ).status_code
            == 400
        )
        assert client.post("/register", headers={**headers, "Content-Type": "application/json"}, data="not-json").status_code == 400


def test_external_project_context_enforces_nesting_and_read_only_in_repl_and_override_contexts(tmp_path: Path) -> None:
    proj_a = tmp_path / "proj_a"
    proj_b = tmp_path / "proj_b"
    proj_c = tmp_path / "proj_c"
    for p in (proj_a, proj_b, proj_c):
        p.mkdir()
    (proj_b / "note.txt").write_text("hello\n", encoding="utf-8")

    cfg = SerenaConfig(gui_log_window=False, web_dashboard=False, included_apis=["ext"])
    cfg.projects = [
        RegisteredProject(str(proj_a), ProjectConfig(project_name="proj_a", language_servers=[])),
        RegisteredProject(str(proj_b), ProjectConfig(project_name="proj_b", language_servers=[])),
        RegisteredProject(str(proj_c), ProjectConfig(project_name="proj_c", language_servers=[])),
    ]
    agent = SerenaAgent(serena_config=cfg)
    try:
        agent.activate_project_from_path_or_name("proj_a")
        repl = agent.get_repl()

        # Nested external project contexts must be rejected on the active executing REPL
        nested_out = repl.execute(
            'with s.ext.read_project_context("proj_b"):\n    with s.ext.read_project_context("proj_c"):\n        pass\n'
        )
        assert "External project contexts cannot be nested" in nested_out
        assert repl.entrypoint.get_external_project_() is None

        # Even inside an outer active_project_context override, s.ext.read_project_context must bind
        # onto the executing REPL entrypoint so read_only is enforced.
        proj_a_inst = agent.get_active_project_or_raise()
        with agent.active_project_context(proj_a_inst):
            override_repl = agent.get_repl()
            ro_out = override_repl.execute('with s.ext.read_project_context("proj_b"):\n    s.fs.create_text_file("blocked.txt", "nope")\n')
            assert not (proj_b / "blocked.txt").exists()
            assert "read-only" in ro_out.lower() or "cannot" in ro_out.lower() or "error" in ro_out.lower()
            assert override_repl.entrypoint.get_external_project_() is None
    finally:
        agent.on_shutdown()


def test_dashboard_save_config_preserves_omitted_auth_secret_and_rename_memory_propagates_refs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(SerenaDashboardAPI, "_fetch_news", lambda self: None)
    monkeypatch.setattr(SerenaDashboardAPI, "_determine_newer_serena_version", lambda self: None)

    cfg_file = tmp_path / "serena_config.yml"
    cfg_file.write_text("web_dashboard: true\nauth_secret: live-secret-1234\n", encoding="utf-8")

    proj_dir = tmp_path / "proj"
    proj_dir.mkdir()
    serena_cfg = SerenaConfig(gui_log_window=False, web_dashboard=False)
    serena_cfg._config_file_path = str(cfg_file)
    serena_cfg.auth_secret = "live-secret-1234"
    proj = Project(
        project_root=str(proj_dir),
        project_config=ProjectConfig(project_name="proj", language_servers=[]),
        serena_config=serena_cfg,
    )
    proj.memory_manager.save_memory("alpha", "Alpha content", is_tool_context=False)
    proj.memory_manager.save_memory("beta", "See `mem:alpha` for details.", is_tool_context=False)

    agent = MagicMock()
    agent.serena_config = serena_cfg
    agent.get_active_project.return_value = proj
    agent.execute_task.side_effect = lambda fn, **_kw: fn()

    dashboard = SerenaDashboardAPI(memory_log_handler=MagicMock(), tool_names=[], agent=agent)
    with dashboard._app.test_client() as client:
        # Omitting auth_secret completely must still preserve live auth_secret on disk
        resp = client.post("/save_serena_config", json={"content": "web_dashboard: true\ngui_log_window: false\n"})
        assert resp.status_code == 200
        assert resp.get_json()["status"] == "success"
    assert "live-secret-1234" in cfg_file.read_text(encoding="utf-8")

    # Dashboard rename_memory must propagate mem: references
    dashboard._rename_memory(RequestRenameMemory(old_name="alpha", new_name="alpha_v2"))
    assert "`mem:alpha_v2`" in proj.memory_manager.load_memory("beta")


def test_serena_config_project_mutations_roll_back_on_persist_failure(tmp_path: Path) -> None:
    p1 = tmp_path / "p1"
    p2 = tmp_path / "p2"
    p1.mkdir()
    p2.mkdir()
    reg1 = RegisteredProject(str(p1), ProjectConfig(project_name="p1", language_servers=[]))
    reg2 = RegisteredProject(str(p2), ProjectConfig(project_name="p2", language_servers=[]))

    cfg = SerenaConfig(gui_log_window=False, web_dashboard=False, included_apis=["ext"])
    cfg.projects = [reg1]
    cfg._persist_projects = MagicMock(side_effect=OSError("read-only fs"))  # type: ignore[method-assign]

    with pytest.raises(OSError, match="read-only fs"):
        cfg.add_registered_project(reg2)
    assert cfg.projects == [reg1]

    with pytest.raises(OSError, match="read-only fs"):
        cfg.remove_registered_project(reg1)
    assert cfg.projects == [reg1]

    with pytest.raises(OSError, match="read-only fs"):
        cfg.remove_project("p1")
    assert cfg.projects == [reg1]


def test_global_memory_manager_respects_ignored_memory_patterns(tmp_path: Path) -> None:
    cfg = SerenaConfig(gui_log_window=False, web_dashboard=False, ignored_memory_patterns=["global/secret*"])
    agent = SerenaAgent(serena_config=cfg)
    try:
        mm = agent._create_global_memory_manager()
        assert [p.pattern for p in mm._ignored_memory_patterns] == ["global/secret*"]
    finally:
        agent.on_shutdown()


def test_query_project_local_branch_applies_effective_toolset_context(tmp_path: Path) -> None:
    proj_a = tmp_path / "proj_a"
    proj_b = tmp_path / "proj_b"
    proj_a.mkdir()
    proj_b.mkdir()
    cfg = SerenaConfig(gui_log_window=False, web_dashboard=False, included_apis=["ext"])
    cfg.projects = [
        RegisteredProject(str(proj_a), ProjectConfig(project_name="proj_a", language_servers=[])),
        RegisteredProject(
            str(proj_b),
            ProjectConfig(project_name="proj_b", language_servers=[], excluded_tools=["execute_shell_command"]),
        ),
    ]
    agent = SerenaAgent(serena_config=cfg)
    try:
        agent.activate_project_from_path_or_name("proj_a")
        tool = agent.get_tool(QueryProjectTool)
        overview = tool.apply("proj_b", "get_current_config", "{}")
        assert "proj_b" in overview
        active_section = overview.split("Available but not active tools:")[0]
        assert "execute_shell_command" not in active_section
    finally:
        agent.on_shutdown()


def test_save_edited_file_forces_sibling_resync_and_exception_discards_noop_dirty_flag(tmp_path: Path) -> None:
    sample = tmp_path / "demo.py"
    sample.write_text("x = 1\n", encoding="utf-8")

    proj = Project(
        project_root=str(tmp_path),
        project_config=ProjectConfig(project_name="p", language_servers=[]),
        serena_config=SerenaConfig(gui_log_window=False, web_dashboard=False),
    )
    sibling_ls = MagicMock()
    ls_mgr = MagicMock()
    ls_mgr.iter_running_language_servers.return_value = [sibling_ls]
    proj.language_server_manager = ls_mgr

    primary_ls = MagicMock()
    fb = MagicMock()
    fb.contents = "x = 1\n"
    fb._is_dirty_in_memory = False
    primary_ls.open_file.return_value.__enter__.return_value = fb
    primary_ls.open_file.return_value.__exit__.return_value = False
    ls_mgr.iter_running_language_servers.return_value = [primary_ls, sibling_ls]

    def _set_contents(_rel: str, val: str) -> None:
        fb.contents = val
        fb._is_dirty_in_memory = True

    primary_ls.set_file_buffer_contents.side_effect = _set_contents
    retriever = MagicMock()
    retriever.project = proj
    retriever.get_language_server.return_value = primary_ls

    editor = LanguageServerCodeEditor(retriever)
    with editor.edited_file_context("demo.py") as ef:
        ef.set_contents("x = 2\n")
    sibling_ls.resync_open_buffer_for_path.assert_called_once_with(sample, force=True)

    # Net-no-op mutation followed by exception on a clean buffer must discard the dirty flag
    fb.contents = "x = 2\n"
    fb._is_dirty_in_memory = False
    with pytest.raises(RuntimeError, match="boom"):
        with editor.edited_file_context("demo.py") as ef:
            ef.set_contents("x = 2\n")
            raise RuntimeError("boom")
    primary_ls.reload_file_buffer_from_disk.assert_called_once_with("demo.py")


@pytest.mark.parametrize("trusted", [True, False])
def test_workspace_folder_ignore_evaluates_against_matched_root_for_both_repo_and_external(tmp_path: Path, trusted: bool) -> None:
    repo = tmp_path / "repo"
    ext = tmp_path / "repo-other"
    (repo / "generated").mkdir(parents=True)
    (ext / "generated").mkdir(parents=True)
    (ext / "src").mkdir(parents=True)
    (ext / "node_modules").mkdir(parents=True)
    (repo / "generated" / "a.py").write_text("x = 1\n", encoding="utf-8")
    (ext / "generated" / "b.py").write_text("x = 2\n", encoding="utf-8")
    (ext / "src" / "ok.py").write_text("x = 4\n", encoding="utf-8")
    (ext / "node_modules" / "c.py").write_text("x = 3\n", encoding="utf-8")

    class _DummyLS(SolidLanguageServer):
        def __init__(self) -> None:
            self.repository_root_path = str(repo)
            self.config = LanguageServerConfig(
                ls_id=LanguageServerId.PYTHON,
                ignored_paths=["/generated/**"],
                additional_workspace_folders=[str(ext)],
                is_project_trusted=trusted,
            )

        def _create_base_initialize_params(self) -> dict:
            return {}

        def _start_server(self) -> None:
            pass

        def get_source_fn_matcher(self) -> FilenameMatcher:
            return FilenameMatcher(".py")

        def is_ignored_dirname(self, dirname: str) -> bool:
            return super().is_ignored_dirname(dirname) or dirname == "node_modules"

    import pathspec

    ls = _DummyLS()
    ls._ignore_spec = pathspec.PathSpec.from_lines("gitwildmatch", ["/generated/**"])
    ls._abs_workspace_folders_indexed = [str(repo.resolve())]
    ls._abs_workspace_folders_additional = [str(ext.resolve())]
    ls._abs_workspace_folders_all = ls._abs_workspace_folders_indexed + ls._abs_workspace_folders_additional

    assert ls._is_ignored_in_workspace_folder(str(repo / "generated" / "a.py"), str(repo)) is True
    assert ls._is_ignored_in_workspace_folder(str(ext / "generated" / "b.py"), str(ext)) is True
    assert ls._is_ignored_in_workspace_folder(str(ext / "src" / "ok.py"), str(ext)) is False
    assert ls._is_ignored_in_workspace_folder(str(ext / "node_modules" / "c.py"), str(ext)) is True

    # project nested repository files and apply root-relative ignore rules
    source = repo / "src" / "Mixed Case.py"
    source.parent.mkdir()
    source.write_text("x = 5\n", encoding="utf-8")
    assert ls._normalize_workspace_abs_path(str(source), require_exists=True) == (str(source), str(source.relative_to(repo)), None)
    ls._abs_workspace_folders_all.insert(0, str(repo / "generated"))
    ignored = repo / "generated" / "a.py"
    assert ls._normalize_workspace_abs_path(str(ignored), require_exists=True) == (None, None, "ignored_path")
    assert ls._normalize_workspace_abs_path(str(ignored), require_exists=True, skip_ignored=False) == (
        str(ignored),
        str(ignored.relative_to(repo)),
        None,
    )

    # preserve the external workspace root for a sibling with the same name prefix
    other = ext / "src" / "ok.py"
    assert ls._normalize_workspace_abs_path(str(other), require_exists=True) == (str(other), os.path.relpath(other, repo), None)

    # reject a sibling after it leaves the workspace, including a path through the repository
    ls._abs_workspace_folders_all.remove(str(ext.resolve()))
    assert ls._normalize_workspace_abs_path(str(other), require_exists=True) == (None, None, "outside_repository")
    through_repo = repo / ".." / ext.name / "src" / "ok.py"
    assert ls._normalize_workspace_abs_path(str(through_repo), require_exists=True) == (None, None, "outside_repository")


def test_tcp_reader_from_previous_session_cannot_close_restarted_socket() -> None:
    tcp = object.__new__(TCPLanguageServer)
    tcp.ls_id = LanguageServerId.PYTHON
    tcp._is_stopping = False
    tcp._transport_closed = False
    tcp._session_generation = 2
    tcp._response_handlers_lock = threading.Lock()
    tcp._pending_requests = {}

    old_sock = MagicMock()
    old_file = MagicMock()
    old_file.readline.return_value = b""
    new_sock = MagicMock()
    new_file = MagicMock()
    tcp._sock = new_sock
    tcp._file = new_file

    # Stale reader thread from generation 1 exits
    tcp._read_loop(local_sock=old_sock, local_file=old_file, session_generation=1)

    assert tcp._sock is new_sock
    assert tcp._file is new_file
    assert tcp._transport_closed is False
    new_sock.close.assert_not_called()
    old_sock.close.assert_called_once()


def test_vue_stop_interrupts_warmup_sleep_and_tsconfig_lookup_respects_boundaries(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    sibling = tmp_path / "repo2"
    (repo / "sub").mkdir(parents=True)
    sibling.mkdir()
    (repo / "sub" / "tsconfig.json").write_text("{}", encoding="utf-8")

    vue = object.__new__(VueLanguageServer)
    vue.repository_root_path = str(repo)
    vue.server_started = True
    vue._ls_operational_ready_event = threading.Event()
    vue._ls_operational_lock = threading.Lock()
    vue._stopping_event = threading.Event()
    vue._has_waited_for_cross_file_references = False
    vue._ts_server = None
    vue._ts_server_started = False
    vue.server = MagicMock()
    vue.server.is_running.return_value = False
    vue.open_file_buffers = {}
    vue._published_diagnostics = {}
    vue._raw_published_diagnostics = {}
    vue._published_diagnostics_generation = 0
    vue._published_diagnostics_generation_by_uri = {}
    vue._published_diagnostics_condition = threading.Condition()

    assert vue._find_tsconfig_for_file(str(repo / "sub" / "App.vue")) == str((repo / "sub" / "tsconfig.json").resolve())
    assert vue._find_tsconfig_for_file(str(sibling / "Other.vue")) is None

    # Warm-up thread sleeping 5s must abort promptly when stop() is invoked
    t = threading.Thread(target=vue._warm_up_ls_operational_state, daemon=True)
    t.start()
    time.sleep(0.05)
    t0 = time.monotonic()
    vue.stop(shutdown_timeout=0.5)
    elapsed = time.monotonic() - t0
    t.join(timeout=1.0)
    assert elapsed < 1.5
    assert not t.is_alive()


def test_svelte_mirrors_ts_js_mutations(tmp_path: Path) -> None:
    ts_file = tmp_path / "mod.ts"
    ts_file.write_text("export const a = 1;\n", encoding="utf-8")

    svelte = object.__new__(SvelteLanguageServer)
    svelte.repository_root_path = str(tmp_path)
    svelte._encoding = "utf-8"
    svelte.server_started = True
    svelte.open_file_buffers = {}
    svelte._ts_server = None
    svelte._ts_server_started = False
    svelte.server = MagicMock()
    svelte.server.notify = MagicMock()
    svelte._published_diagnostics = {}
    svelte._raw_published_diagnostics = {}
    svelte._published_diagnostics_generation = 0
    svelte._published_diagnostics_generation_by_uri = {}
    svelte._published_diagnostics_condition = threading.Condition()

    with svelte.open_file("mod.ts") as fb:
        assert fb.is_open_in_ls is False  # can_open_in_ls is False for .ts
        svelte.set_file_buffer_contents("mod.ts", "export const a = 2;\n")

    svelte.server.notify.send_notification.assert_called_with(
        "$/onDidChangeTsOrJsFile",
        {"uri": ts_file.resolve().as_uri(), "changes": [{"text": "export const a = 2;\n"}]},
    )


def test_metals_lock_is_never_marked_stale_on_access_denied_or_unparsable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import psutil

    lock_port = tmp_path / "port.lock.db"
    lock_port.write_text("server:localhost:9999", encoding="utf-8")
    monkeypatch.setattr(psutil, "net_connections", MagicMock(side_effect=psutil.AccessDenied()))
    info_port = metals_db_utils.parse_h2_lock_file(lock_port)
    assert info_port is not None
    assert info_port.is_stale is False

    lock_unparsable = tmp_path / "opaque.lock.db"
    lock_unparsable.write_text("opaque-binary-header", encoding="utf-8")
    info_unparsable = metals_db_utils.parse_h2_lock_file(lock_unparsable)
    assert info_unparsable is not None
    assert info_unparsable.is_stale is False


def test_nixd_utf16_semicolon_extension_and_adapter_ignore_and_language_id_fixes(tmp_path: Path) -> None:
    # Nixd UTF-16 semicolon extension after non-BMP character
    nixd = object.__new__(NixLanguageServer)
    line = 'msg = "😀";'
    # UTF-16 length of 'msg = "😀"' is 10 ('msg = "' is 7, '😀' is 2, '"' is 1 -> col 10 is ';')
    sym = cast(
        Any,
        {
            "name": "msg",
            "kind": 13,
            "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 10}},
            "selectionRange": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 3}},
        },
    )
    extended = nixd._extend_nix_symbol_range_to_include_semicolon(sym, [line])
    assert extended["range"]["end"]["character"] == 11

    # Cue & RubyLsp multi-segment ignored subpaths + Pascal super().is_ignored_dirname
    cue = object.__new__(CueLanguageServer)
    cue.repository_root_path = str(tmp_path)
    assert cue.is_ignored_path("cue.mod/gen/foo.cue") is True

    ruby = object.__new__(RubyLsp)
    ruby.repository_root_path = str(tmp_path)
    assert ruby.is_ignored_path("public/packs/app.js") is True

    pascal = object.__new__(PascalLanguageServer)
    assert pascal.is_ignored_dirname(".serena") is True

    # Astro & Svelte ignore node_modules
    astro = object.__new__(AstroLanguageServer)
    assert astro.is_ignored_dirname("node_modules") is True
    svelte = object.__new__(SvelteLanguageServer)
    assert svelte.is_ignored_dirname("node_modules") is True

    # BasedPyright languageId must be "python", never "python_basedpyright"
    bp = object.__new__(BasedPyrightLanguageServer)
    bp.language_id = "python"
    assert bp._get_language_id_for_file("mod.py") == "python"
