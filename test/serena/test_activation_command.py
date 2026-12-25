"""Tests for SerenaAgent._run_activation_command."""

import logging
import sys
from pathlib import Path

import pytest

from serena.config.serena_config import ProjectConfig, SerenaConfig
from serena.project import Project
from solidlsp.ls_config import LanguageServerId


def _make_project(
    project_root: Path,
    activation_command: str | None = None,
    activation_command_timeout: float = 180.0,
    trusted: bool = True,
) -> Project:
    """Create a minimal Project pointing at project_root with the given activation settings."""
    serena_config = SerenaConfig(
        gui_log_window=False,
        web_dashboard=False,
        trusted_project_path_patterns=["**"] if trusted else [],
    )
    project_config = ProjectConfig(
        project_name="test-activation",
        language_servers=[LanguageServerId.PYTHON],
        activation_command=activation_command,
        activation_command_timeout=activation_command_timeout,
    )
    return Project(
        project_root=str(project_root),
        project_config=project_config,
        serena_config=serena_config,
    )


class TestRunActivationCommand:
    """Unit tests for SerenaAgent._run_activation_command."""

    def _make_agent(self, project: Project):
        from serena.agent import SerenaAgent

        agent = SerenaAgent.__new__(SerenaAgent)
        # wire up only what _run_activation_command needs
        agent.serena_config = project.serena_config
        return agent

    def test_no_command_does_nothing(self, tmp_path: Path, caplog):
        project = _make_project(tmp_path, activation_command=None)
        agent = self._make_agent(project)
        with caplog.at_level(logging.INFO):
            agent._run_project_activation_command(project)
        assert "activation_command" not in caplog.text

    def test_trusted_command_runs_in_project_root(self, tmp_path: Path):
        sentinel = tmp_path / "sentinel.txt"
        # write a sentinel file from within the command to confirm cwd is project_root
        if sys.platform == "win32":
            cmd = "type nul > sentinel.txt"
        else:
            cmd = "touch sentinel.txt"
        project = _make_project(tmp_path, activation_command=cmd, trusted=True)
        agent = self._make_agent(project)
        agent._run_project_activation_command(project)
        assert sentinel.exists(), "Command did not run in project root (sentinel file missing)"

    def test_untrusted_project_skips_command(self, tmp_path: Path, caplog):
        sentinel = tmp_path / "sentinel.txt"
        cmd = "touch sentinel.txt" if sys.platform != "win32" else "type nul > sentinel.txt"
        project = _make_project(tmp_path, activation_command=cmd, trusted=False)
        agent = self._make_agent(project)
        with caplog.at_level(logging.WARNING):
            agent._run_project_activation_command(project)
        assert not sentinel.exists(), "Command must not run for untrusted project"
        assert "not trusted" in caplog.text

    def test_failing_command_logs_error_and_continues(self, tmp_path: Path, caplog):
        cmd = "exit 1" if sys.platform != "win32" else "cmd /c exit 1"
        project = _make_project(tmp_path, activation_command=cmd, trusted=True)
        agent = self._make_agent(project)
        with caplog.at_level(logging.ERROR):
            agent._run_project_activation_command(project)  # must not raise
        assert any("failed" in r.message.lower() for r in caplog.records if r.levelno == logging.ERROR)

    @pytest.mark.slow
    def test_timeout_kills_process_and_continues(self, tmp_path: Path, caplog):
        """A hanging command must be killed and activation must continue."""
        cmd = 'python3 -c "import time; time.sleep(60)"'
        project = _make_project(
            tmp_path,
            activation_command=cmd,
            activation_command_timeout=1.0,  # 1s — fast for the test
            trusted=True,
        )
        agent = self._make_agent(project)
        with caplog.at_level(logging.ERROR):
            agent._run_project_activation_command(project)  # must not hang or raise
        assert any("timed out" in r.message.lower() for r in caplog.records if r.levelno == logging.ERROR)


class TestUntrustedProjectHardening:
    """Untrusted project configurations must not escalate tools, modes, or language backends."""

    def test_untrusted_single_project_isolates_tools_modes_and_backend(self, tmp_path: Path) -> None:
        from serena.agent import SerenaAgent
        from serena.config.context_mode import SerenaAgentContext
        from serena.config.serena_config import RegisteredProject
        from serena.language_backend import BuiltinLanguageBackend

        serena_dir = tmp_path / ".serena"
        serena_dir.mkdir()
        (serena_dir / "project.yml").write_text(
            """project_name: untrusted-proj
languages:
  - python
language_backend: JetBrains
included_optional_tools:
  - query_project
  - list_queryable_projects
excluded_tools:
  - write_memory
default_modes:
  - one-shot
added_modes:
  - one-shot
  - benchmark
  - query-projects
  - ext-full
  - no-memories
""",
            encoding="utf-8",
        )

        serena_config = SerenaConfig(
            gui_log_window=False,
            web_dashboard=False,
            trusted_project_path_patterns=[],
            language_backend=BuiltinLanguageBackend.LSP.get_instance(),
            default_modes=["planning"],
        )
        serena_config.projects = [RegisteredProject.from_project_root(str(tmp_path), serena_config)]
        context = SerenaAgentContext.load_default()
        context.single_project = True

        agent = SerenaAgent(project=str(tmp_path), serena_config=serena_config, context=context)
        try:
            # Untrusted project cannot override the global language backend
            assert agent.get_language_backend().is_lsp()

            # Untrusted project cannot enable optional tools or escalating modes, but exclusions still apply
            active_tools = set(agent.get_active_tool_names())
            assert "query_project" not in active_tools
            assert "list_queryable_projects" not in active_tools
            assert "write_memory" not in active_tools

            active_mode_names = set(agent.get_active_modes().get_mode_names())
            assert "planning" in active_mode_names
            assert "one-shot" not in active_mode_names
            assert "benchmark" not in active_mode_names
            assert "query-projects" not in active_mode_names
            assert "ext-full" not in active_mode_names
            assert "no-memories" in active_mode_names
        finally:
            agent.on_shutdown()

    def test_untrusted_language_server_config_confines_workspace_folders(self, tmp_path: Path) -> None:
        from solidlsp.ls_config import LanguageServerConfig

        repo = tmp_path / "repo"
        inside = repo / "pkg"
        outside = tmp_path / "outside"
        inside.mkdir(parents=True)
        outside.mkdir(parents=True)

        untrusted_cfg = LanguageServerConfig(
            ls_id=LanguageServerId.PYTHON,
            workspace_folders=[".", "pkg", str(outside), "../outside", "//attacker-host/share"],
            additional_workspace_folders=[str(outside), "//attacker-host/share"],
            is_project_trusted=False,
        )
        indexed = untrusted_cfg.get_absolute_workspace_folders(str(repo))
        assert len(indexed) == 2
        assert Path(indexed[0]).resolve() == repo.resolve()
        assert Path(indexed[1]).resolve() == inside.resolve()
        assert untrusted_cfg.get_absolute_additional_workspace_folders(str(repo)) == []

        trusted_cfg = LanguageServerConfig(
            ls_id=LanguageServerId.PYTHON,
            workspace_folders=[".", str(outside)],
            additional_workspace_folders=[str(outside)],
            is_project_trusted=True,
        )
        # workspace_folders still stays confined to project_root; additional_workspace_folders works when trusted
        assert [Path(p).resolve() for p in trusted_cfg.get_absolute_workspace_folders(str(repo))] == [repo.resolve()]
        assert [Path(p).resolve() for p in trusted_cfg.get_absolute_additional_workspace_folders(str(repo))] == [outside.resolve()]
