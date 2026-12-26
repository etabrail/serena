"""Behavior-anchored regression tests for Serena core lifecycle, REPL context, and editor integrity."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from serena.agent import SerenaAgent
from serena.code_editor import LanguageServerCodeEditor
from serena.config.serena_config import ProjectConfig, RegisteredProject, SerenaConfig
from serena.ls_manager import LanguageServerManager
from serena.project import Project
from serena.repl.api.ext_api import ExternalProjectContextManager
from serena.util.file_system import write_file_atomic
from solidlsp.ls_config import LanguageServerId


def test_external_project_context_clears_primary_repl_on_exit(tmp_path: Path) -> None:
    proj_a = tmp_path / "proj_a"
    proj_b = tmp_path / "proj_b"
    proj_a.mkdir()
    proj_b.mkdir()

    cfg = SerenaConfig(gui_log_window=False, web_dashboard=False)
    cfg.projects = [
        RegisteredProject(str(proj_a), ProjectConfig(project_name="proj_a", language_servers=[])),
        RegisteredProject(str(proj_b), ProjectConfig(project_name="proj_b", language_servers=[])),
    ]
    agent = SerenaAgent(serena_config=cfg)
    try:
        agent.activate_project_from_path_or_name("proj_a")
        primary_entrypoint = agent.get_repl().entrypoint
        assert primary_entrypoint.get_external_project_() is None

        with ExternalProjectContextManager(agent, "proj_b", read_only=True):
            assert primary_entrypoint.get_external_project_() is not None
            assert agent.get_active_project_or_raise().project_name == "proj_b"

        # Primary REPL entrypoint must be reset and usable for another external context immediately
        assert primary_entrypoint.get_external_project_() is None
        assert agent.get_active_project_or_raise().project_name == "proj_a"

        with ExternalProjectContextManager(agent, "proj_b", read_only=True):
            assert agent.get_active_project_or_raise().project_name == "proj_b"
        assert primary_entrypoint.get_external_project_() is None
    finally:
        agent.on_shutdown()


def test_reactivating_previously_switched_project_resets_shutdown_state(tmp_path: Path) -> None:
    proj_a = tmp_path / "proj_a"
    proj_b = tmp_path / "proj_b"
    proj_a.mkdir()
    proj_b.mkdir()

    cfg = SerenaConfig(gui_log_window=False, web_dashboard=False)
    reg_a = RegisteredProject(str(proj_a), ProjectConfig(project_name="proj_a", language_servers=[]))
    reg_b = RegisteredProject(str(proj_b), ProjectConfig(project_name="proj_b", language_servers=[]))
    cfg.projects = [reg_a, reg_b]

    agent = SerenaAgent(serena_config=cfg)
    try:
        agent.activate_project_from_path_or_name("proj_a")
        inst_a = agent.get_active_project_or_raise()
        agent.activate_project_from_path_or_name("proj_b")
        assert inst_a._is_shut_down is True

        # Switching back to proj_a must prepare it for reactivation so LS creation works again
        agent.activate_project_from_path_or_name("proj_a")
        reactivated_a = agent.get_active_project_or_raise()
        assert reactivated_a is inst_a
        assert reactivated_a._is_shut_down is False
    finally:
        agent.on_shutdown()


def test_prompt_params_respects_context_overrides_without_poisoning_cache(tmp_path: Path) -> None:
    proj_a = tmp_path / "proj_a"
    proj_a.mkdir()
    cfg = SerenaConfig(gui_log_window=False, web_dashboard=False)
    cfg.projects = [RegisteredProject(str(proj_a), ProjectConfig(project_name="proj_a", language_servers=[]))]
    agent = SerenaAgent(serena_config=cfg)
    try:
        baseline = agent._get_prompt_params()
        assert "read_file" in baseline.available_tools

        restricted = agent._base_toolset.without_editing_tools()
        with agent.active_toolset_context(restricted):
            overridden = agent._get_prompt_params()
            assert "replace_content" not in overridden.available_tools

        # Primary cached prompt params remain intact after exiting the override context
        after = agent._get_prompt_params()
        assert after is baseline
    finally:
        agent.on_shutdown()


def test_ls_manager_add_language_server_rejects_after_shutdown(tmp_path: Path) -> None:
    proj = Project(
        project_root=str(tmp_path),
        project_config=ProjectConfig(project_name="p", language_servers=[]),
        serena_config=SerenaConfig(gui_log_window=False, web_dashboard=False),
    )
    factory = MagicMock()
    manager = LanguageServerManager({}, factory, proj)
    manager.shutdown()
    with pytest.raises(RuntimeError, match="shut down"):
        manager.add_language_server(LanguageServerId.PYTHON)
    factory.create_language_server.assert_not_called()


def test_project_add_language_server_rolls_back_on_save_failure(tmp_path: Path) -> None:
    proj = Project(
        project_root=str(tmp_path),
        project_config=ProjectConfig(project_name="p", language_servers=[]),
        serena_config=SerenaConfig(gui_log_window=False, web_dashboard=False),
    )
    mock_mgr = MagicMock()
    proj.language_server_manager = mock_mgr
    proj.save_config = MagicMock(side_effect=OSError("disk full"))  # type: ignore[method-assign]

    with pytest.raises(OSError, match="disk full"):
        proj.add_language_server(LanguageServerId.PYTHON)

    assert LanguageServerId.PYTHON not in proj.project_config.language_servers
    mock_mgr.remove_language_server.assert_called_once_with(LanguageServerId.PYTHON)


def test_edited_file_context_preserves_dirty_buffer_on_save_failure_and_cleans_noop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sample = tmp_path / "demo.py"
    sample.write_text("x = 1\n", encoding="utf-8")

    proj = Project(
        project_root=str(tmp_path),
        project_config=ProjectConfig(project_name="p", language_servers=[]),
        serena_config=SerenaConfig(gui_log_window=False, web_dashboard=False),
    )
    retriever = MagicMock()
    retriever.project = proj

    state = {"contents": "x = 99\n", "dirty": True}
    fb = MagicMock()
    fb.contents = state["contents"]
    fb._is_dirty_in_memory = True

    ls = MagicMock()

    def _set_contents(_rel: str, val: str) -> None:
        state["contents"] = val
        fb.contents = val
        state["dirty"] = True
        fb._is_dirty_in_memory = True

    def _reload(_rel: str) -> None:
        state["contents"] = sample.read_text(encoding="utf-8")
        fb.contents = state["contents"]
        state["dirty"] = False
        fb._is_dirty_in_memory = False

    ls.set_file_buffer_contents.side_effect = _set_contents
    ls.reload_file_buffer_from_disk.side_effect = _reload
    ls.open_file.return_value.__enter__.return_value = fb
    ls.open_file.return_value.__exit__.return_value = False
    retriever.get_language_server.return_value = ls

    editor = LanguageServerCodeEditor(retriever)
    monkeypatch.setattr("serena.code_editor.write_file_atomic", MagicMock(side_effect=OSError("save failed")))

    # Save failure on a buffer that was already dirty must restore pre-existing dirty text, NOT wipe it from disk.
    with pytest.raises(OSError, match="save failed"):
        with editor.edited_file_context("demo.py") as ef:
            ef.set_contents("x = 123\n")
    assert state["contents"] == "x = 99\n"
    assert state["dirty"] is True
    ls.reload_file_buffer_from_disk.assert_not_called()

    # Net no-op edit on a clean buffer must not leave it stuck dirty.
    state["contents"] = "x = 1\n"
    fb.contents = "x = 1\n"
    state["dirty"] = False
    fb._is_dirty_in_memory = False
    with editor.edited_file_context("demo.py") as ef:
        ef.set_contents("x = 2\n")
        ef.set_contents("x = 1\n")
    assert state["dirty"] is False
    ls.reload_file_buffer_from_disk.assert_called_once_with("demo.py")


def test_write_file_atomic_closes_fd_and_cleans_temp_file_on_invalid_encoding(tmp_path: Path) -> None:
    target = tmp_path / "out.txt"
    with pytest.raises(LookupError):
        write_file_atomic(str(target), "hello", encoding="not-a-real-encoding-xyz")
    assert not target.exists()
    assert list(tmp_path.iterdir()) == []
