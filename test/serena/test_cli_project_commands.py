"""Tests for CLI project commands (create, index)."""

import os
import shutil
import tempfile
import time
from pathlib import Path

import pytest
from click import Command, Option
from click.testing import CliRunner

from serena.cli import ProjectCommands, TopLevelCommands, find_project_root
from serena.config.serena_config import ProjectConfig

pytestmark = pytest.mark.filterwarnings("ignore::UserWarning")


@pytest.fixture
def temp_project_dir():
    """Create a temporary directory for testing."""
    tmpdir = tempfile.mkdtemp()
    try:
        yield tmpdir
    finally:
        # if windows, wait a bit to avoid PermissionError on cleanup
        if os.name == "nt":
            time.sleep(0.2)
        shutil.rmtree(tmpdir, ignore_errors=True)


@pytest.fixture
def temp_project_dir_with_python_file():
    """Create a temporary directory with a Python file for testing."""
    tmpdir = tempfile.mkdtemp()
    try:
        # Create a simple Python file so language detection works
        py_file = os.path.join(tmpdir, "test.py")
        with open(py_file, "w") as f:
            f.write("def hello():\n    pass\n")
        yield tmpdir
    finally:
        # if windows, wait a bit to avoid PermissionError on cleanup
        if os.name == "nt":
            time.sleep(0.2)
        shutil.rmtree(tmpdir, ignore_errors=True)


@pytest.fixture
def cli_runner():
    """Create a CliRunner for testing Click commands."""
    return CliRunner()


@pytest.mark.parametrize("command", [ProjectCommands.create, ProjectCommands.index])
def test_language_server_aliases_bind_to_language_parameter(command: Command) -> None:
    language_option = next(option for option in command.params if isinstance(option, Option) and "--ls" in option.opts)

    assert language_option.name == "language"
    assert language_option.opts == ["--ls", "--language"]


class TestProjectCreate:
    """Tests for 'project create' command."""

    def test_create_basic_with_language(self, cli_runner, temp_project_dir):
        """Test basic project creation with explicit language."""
        result = cli_runner.invoke(ProjectCommands.create, [temp_project_dir, "--language", "python"])
        assert result.exit_code == 0, f"Command failed: {result.output}"
        assert "Generated project" in result.output
        assert "python" in result.output.lower()

        # Verify project.yml was created
        yml_path = os.path.join(temp_project_dir, ".serena", "project.yml")
        assert os.path.exists(yml_path), f"project.yml not found at {yml_path}"

    def test_create_auto_detect_language(self, cli_runner, temp_project_dir_with_python_file):
        """Test project creation with auto-detected language."""
        result = cli_runner.invoke(ProjectCommands.create, [temp_project_dir_with_python_file])
        assert result.exit_code == 0, f"Command failed: {result.output}"
        assert "Generated project" in result.output
        assert "python" in result.output.lower()

        # Verify project.yml was created
        yml_path = os.path.join(temp_project_dir_with_python_file, ".serena", "project.yml")
        assert os.path.exists(yml_path)

    def test_create_with_name(self, cli_runner, temp_project_dir):
        """Test project creation with custom name and explicit language."""
        result = cli_runner.invoke(ProjectCommands.create, [temp_project_dir, "--name", "my-custom-project", "--language", "python"])
        assert result.exit_code == 0, f"Command failed: {result.output}"
        assert "Generated project" in result.output

        # Verify project.yml was created
        yml_path = os.path.join(temp_project_dir, ".serena", "project.yml")
        assert os.path.exists(yml_path)

    def test_create_with_language(self, cli_runner, temp_project_dir):
        """Test project creation with specified language."""
        result = cli_runner.invoke(ProjectCommands.create, [temp_project_dir, "--language", "python"])
        assert result.exit_code == 0, f"Command failed: {result.output}"
        assert "Generated project" in result.output
        assert "python" in result.output.lower()

    def test_create_with_multiple_languages(self, cli_runner, temp_project_dir):
        """Test project creation with multiple languages."""
        result = cli_runner.invoke(
            ProjectCommands.create,
            [temp_project_dir, "--language", "python", "--language", "typescript"],
        )
        assert result.exit_code == 0, f"Command failed: {result.output}"
        assert "Generated project" in result.output

    def test_create_with_invalid_language(self, cli_runner, temp_project_dir):
        """Test project creation with invalid language raises error."""
        result = cli_runner.invoke(
            ProjectCommands.create,
            [temp_project_dir, "--language", "invalid-lang"],
        )
        assert result.exit_code != 0, "Should fail with invalid language"
        assert "Unknown language" in result.output or "invalid-lang" in result.output

    def test_create_already_exists(self, cli_runner, temp_project_dir):
        """Test that creating a project twice fails gracefully."""
        # Create once with explicit language
        result1 = cli_runner.invoke(ProjectCommands.create, [temp_project_dir, "--language", "python"])
        assert result1.exit_code == 0

        # Try to create again - should fail gracefully
        result2 = cli_runner.invoke(ProjectCommands.create, [temp_project_dir, "--language", "python"])
        assert result2.exit_code != 0, "Should fail when project.yml already exists"
        assert "already exists" in result2.output.lower()
        assert "Error:" in result2.output  # Should be user-friendly error

    def test_create_with_index_flag(self, cli_runner, temp_project_dir_with_python_file):
        """Test project creation with --index flag performs indexing."""
        result = cli_runner.invoke(
            ProjectCommands.create,
            [temp_project_dir_with_python_file, "--language", "python", "--index", "--log-level", "ERROR", "--timeout", "5"],
        )
        assert result.exit_code == 0, f"Command failed: {result.output}"
        assert "Generated project" in result.output
        assert "Indexing project" in result.output

        # Verify project.yml was created
        yml_path = os.path.join(temp_project_dir_with_python_file, ".serena", "project.yml")
        assert os.path.exists(yml_path)

        # Verify cache directory was created (proof of indexing)
        cache_dir = os.path.join(temp_project_dir_with_python_file, ".serena", "cache")
        assert os.path.exists(cache_dir), "Cache directory should exist after indexing"

    def test_create_without_index_flag(self, cli_runner, temp_project_dir):
        """Test that project creation without --index does NOT perform indexing."""
        result = cli_runner.invoke(ProjectCommands.create, [temp_project_dir, "--language", "python"])
        assert result.exit_code == 0
        assert "Generated project" in result.output
        assert "Indexing" not in result.output

        # Verify cache directory was NOT created
        cache_dir = os.path.join(temp_project_dir, ".serena", "cache")
        assert not os.path.exists(cache_dir), "Cache directory should not exist without --index"


class TestProjectIndex:
    """Tests for 'project index' command."""

    def test_index_succeeds_and_auto_creates_project(self, cli_runner, temp_project_dir_with_python_file):
        """Test that index command on Python project succeeds and auto-creates project.yml if it doesn't exist (with source files)."""
        result = cli_runner.invoke(ProjectCommands.index, [temp_project_dir_with_python_file, "--log-level", "ERROR", "--timeout", "5"])

        # Should succeed and perform indexing
        assert result.exit_code == 0, f"Command failed: {result.output}"
        assert "Auto-creating" in result.output or "Indexing" in result.output

        # Verify no file-specific errors occurred during indexing
        assert "Failed" not in result.output

        # Verify project.yml was auto-created
        yml_path = os.path.join(temp_project_dir_with_python_file, ".serena", "project.yml")

        assert os.path.exists(yml_path), "project.yml should be auto-created"

    def test_index_with_explicit_language(self, cli_runner, temp_project_dir):
        """Test index with explicit --language for empty directory."""
        result = cli_runner.invoke(
            ProjectCommands.index,
            [temp_project_dir, "--language", "python", "--log-level", "ERROR", "--timeout", "5"],
        )
        # Should succeed even without source files if language is explicit
        assert result.exit_code == 0, f"Command failed: {result.output}"

        yml_path = os.path.join(temp_project_dir, ".serena", "project.yml")
        assert os.path.exists(yml_path)

    def test_index_with_language_auto_creates(self, cli_runner, temp_project_dir):
        """Test index with --language option for auto-creation."""
        result = cli_runner.invoke(
            ProjectCommands.index,
            [temp_project_dir, "--language", "python", "--log-level", "ERROR"],
        )
        assert result.exit_code == 0 or "Indexing" in result.output

        yml_path = os.path.join(temp_project_dir, ".serena", "project.yml")
        assert os.path.exists(yml_path)

    def test_index_is_equivalent_to_create_with_index(self, cli_runner, temp_project_dir_with_python_file):
        """Test that 'index' behaves like 'create --index' for new projects."""
        # Use manual temp directory creation with Windows-safe cleanup
        # to avoid PermissionError on Windows CI when language servers hold file locks
        dir1 = tempfile.mkdtemp()
        dir2 = tempfile.mkdtemp()

        try:
            # Setup both directories with same file
            for d in [dir1, dir2]:
                with open(os.path.join(d, "test.py"), "w") as f:
                    f.write("def hello():\n    pass\n")

            # Run 'create --index' on dir1
            result1 = cli_runner.invoke(
                ProjectCommands.create, [dir1, "--language", "python", "--index", "--log-level", "ERROR", "--timeout", "5"]
            )

            # Run 'index' on dir2
            result2 = cli_runner.invoke(ProjectCommands.index, [dir2, "--language", "python", "--log-level", "ERROR", "--timeout", "5"])

            # Both should succeed
            assert result1.exit_code == 0, f"create --index failed: {result1.output}"
            assert result2.exit_code == 0, f"index failed: {result2.output}"

            # Both should create project.yml
            assert os.path.exists(os.path.join(dir1, ".serena", "project.yml"))
            assert os.path.exists(os.path.join(dir2, ".serena", "project.yml"))

            # Both should create cache (proof of indexing)
            assert os.path.exists(os.path.join(dir1, ".serena", "cache"))
            assert os.path.exists(os.path.join(dir2, ".serena", "cache"))
        finally:
            # Windows-safe cleanup: wait for file handles to be released
            if os.name == "nt":
                time.sleep(0.2)
            # Use ignore_errors to handle lingering file locks on Windows
            shutil.rmtree(dir1, ignore_errors=True)
            shutil.rmtree(dir2, ignore_errors=True)

    def test_index_failure_log_is_written_as_utf8(self, cli_runner, temp_project_dir, monkeypatch):
        """The failed-files log must not depend on the locale encoding (e.g. cp1252 on Windows)."""
        from solidlsp.ls import SolidLanguageServer

        with open(os.path.join(temp_project_dir, "数据.py"), "w", encoding="utf-8") as f:
            f.write("def hello():\n    pass\n")

        def fail(self, relative_file_path, file_buffer=None):
            raise RuntimeError(f"cannot index {relative_file_path}")

        monkeypatch.setattr(SolidLanguageServer, "request_document_symbols", fail)
        result = cli_runner.invoke(
            ProjectCommands.index, [temp_project_dir, "--language", "python", "--log-level", "ERROR", "--timeout", "5"]
        )
        assert result.exit_code == 0, f"Command failed: {result.output}"
        log_file = os.path.join(temp_project_dir, ".serena", "logs", "indexing.txt")
        with open(log_file, encoding="utf-8") as f:
            assert "数据.py" in f.read()


class TestProjectCreateHelper:
    """Tests for _create_project helper method."""

    def test_create_project_helper_returns_config(self, temp_project_dir):
        """Test that _create_project returns a ProjectConfig with explicit language."""
        config = ProjectCommands._create_project(temp_project_dir, "test-project", ("python",)).project_config
        assert isinstance(config, ProjectConfig)
        assert config.project_name == "test-project"

    def test_create_project_helper_with_auto_detect(self, temp_project_dir_with_python_file):
        """Test _create_project with auto-detected language."""
        config = ProjectCommands._create_project(temp_project_dir_with_python_file, "my-project", ()).project_config
        assert isinstance(config, ProjectConfig)
        assert config.project_name == "my-project"
        assert len(config.language_servers) >= 1

    def test_create_project_helper_with_languages(self, temp_project_dir):
        """Test _create_project with language specification."""
        config = ProjectCommands._create_project(temp_project_dir, None, ("python", "typescript")).project_config
        assert isinstance(config, ProjectConfig)
        assert len(config.language_servers) >= 1

    def test_create_project_helper_file_exists_error(self, temp_project_dir):
        """Test _create_project raises error if project.yml exists."""
        # Create project first with explicit language
        ProjectCommands._create_project(temp_project_dir, None, ("python",))

        # Try to create again - should raise FileExistsError
        with pytest.raises(FileExistsError):
            ProjectCommands._create_project(temp_project_dir, None, ("python",))


class TestFindProjectRoot:
    """Tests for find_project_root helper with virtual chroot boundary."""

    def test_finds_serena_from_subdirectory(self, temp_project_dir):
        """Test that .serena/project.yml is found when searching from a subdirectory."""
        serena_dir = os.path.join(temp_project_dir, ".serena")
        os.makedirs(serena_dir)
        Path(os.path.join(serena_dir, "project.yml")).touch()
        subdir = os.path.join(temp_project_dir, "src", "nested")
        os.makedirs(subdir)

        original_cwd = os.getcwd()
        try:
            os.chdir(subdir)
            result = find_project_root(root=temp_project_dir)
            assert result is not None
            assert os.path.samefile(result, temp_project_dir)
        finally:
            os.chdir(original_cwd)

    def test_serena_preferred_over_git(self, temp_project_dir):
        """Test that .serena/project.yml takes priority over .git at the same level."""
        serena_dir = os.path.join(temp_project_dir, ".serena")
        os.makedirs(serena_dir)
        Path(os.path.join(serena_dir, "project.yml")).touch()
        os.makedirs(os.path.join(temp_project_dir, ".git"))

        original_cwd = os.getcwd()
        try:
            os.chdir(temp_project_dir)
            result = find_project_root(root=temp_project_dir)
            assert result is not None
            assert os.path.isdir(os.path.join(result, ".serena"))
            assert os.path.samefile(result, temp_project_dir)
        finally:
            os.chdir(original_cwd)

    def test_git_used_as_fallback(self, temp_project_dir):
        """Test that .git is found when no .serena exists."""
        os.makedirs(os.path.join(temp_project_dir, ".git"))
        subdir = os.path.join(temp_project_dir, "src")
        os.makedirs(subdir)

        original_cwd = os.getcwd()
        try:
            os.chdir(subdir)
            result = find_project_root(root=temp_project_dir)
            assert result is not None
            assert os.path.samefile(result, temp_project_dir)
        finally:
            os.chdir(original_cwd)

    def test_falls_back_to_none_when_no_markers(self, temp_project_dir):
        """Test falls back to None when no markers exist within boundary."""
        subdir = os.path.join(temp_project_dir, "src")
        os.makedirs(subdir)

        original_cwd = os.getcwd()
        try:
            os.chdir(subdir)
            result = find_project_root(root=temp_project_dir)
            assert result is None
        finally:
            os.chdir(original_cwd)

    def test_git_worktree_not_hijacked_by_ancestor_serena(self, temp_project_dir):
        """A git worktree nested under a Serena project must resolve to the worktree.

        Regression test: when a git worktree (whose .git is a pointer *file*) lives
        below a directory that is an explicit Serena project (.serena/project.yml),
        the worktree's own .git boundary must win over the ancestor's project marker.
        The old two-pass search returned the ancestor Serena project, causing reads
        and edits to land in the wrong working tree.
        """
        # Ancestor directory is an explicit Serena project.
        serena_dir = os.path.join(temp_project_dir, ".serena")
        os.makedirs(serena_dir)
        Path(os.path.join(serena_dir, "project.yml")).touch()
        # Nested git worktree: .git is a gitdir pointer file, as created by `git worktree add`.
        worktree = os.path.join(temp_project_dir, "nested", "worktree")
        os.makedirs(worktree)
        Path(os.path.join(worktree, ".git")).write_text("gitdir: /repo/.git/worktrees/wt\n")

        original_cwd = os.getcwd()
        try:
            os.chdir(worktree)
            result = find_project_root(root=temp_project_dir)
            assert result is not None
            assert os.path.samefile(result, worktree)
        finally:
            os.chdir(original_cwd)


class TestProjectHealthCheck:
    """Tests for 'project health-check' command."""

    def test_health_check_succeeds_on_small_project_and_shuts_down_agent(
        self, cli_runner, temp_project_dir_with_python_file, monkeypatch
    ) -> None:
        from serena.agent import SerenaAgent

        create_result = cli_runner.invoke(ProjectCommands.create, [temp_project_dir_with_python_file, "--language", "python"])
        assert create_result.exit_code == 0, create_result.output

        shutdown_calls = 0
        original_on_shutdown = SerenaAgent.on_shutdown

        def tracking_on_shutdown(self, timeout: float = 2.0) -> None:
            nonlocal shutdown_calls
            shutdown_calls += 1
            original_on_shutdown(self, timeout=timeout)

        monkeypatch.setattr(SerenaAgent, "on_shutdown", tracking_on_shutdown)

        result = cli_runner.invoke(ProjectCommands.health_check, [temp_project_dir_with_python_file])
        assert result.exit_code == 0, result.output
        assert "Health check passed" in result.output
        assert shutdown_calls >= 1

    def test_health_check_handles_warning_prefixed_find_symbol_and_skips_symbolless_files(
        self, cli_runner, temp_project_dir, monkeypatch
    ) -> None:
        from types import SimpleNamespace

        from solidlsp.ls_types import SymbolKind

        Path(temp_project_dir, "comments_only.py").write_text("# " + ("comment " * 200) + "\n", encoding="utf-8")
        Path(temp_project_dir, "small_fn.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
        create_result = cli_runner.invoke(ProjectCommands.create, [temp_project_dir, "--language", "python"])
        assert create_result.exit_code == 0, create_result.output

        shutdown_calls = 0

        class _StubCollection:
            def __init__(self, symbols: list[SimpleNamespace], rendered: str) -> None:
                self.symbols = symbols
                self._rendered = rendered

            def __len__(self) -> int:
                return len(self.symbols)

            def represent(self) -> str:
                return self._rendered

        class _StubAgent:
            def __init__(self, *args, **kwargs) -> None:
                pass

            def execute_task(self, task):
                return task()

            def on_shutdown(self, timeout: float = 2.0) -> None:
                nonlocal shutdown_calls
                shutdown_calls += 1

        class _StubLspApi:
            def __init__(self, _agent) -> None:
                pass

            def get_symbols_overview(self, relative_path: str) -> _StubCollection:
                if relative_path.endswith("comments_only.py"):
                    return _StubCollection([], "[]")
                sym = SimpleNamespace(name="greet", symbol_kind=SymbolKind.Function, symbol_kind_name="Function")
                return _StubCollection([sym], '[{"name": "greet"}]')

            def find_symbol(self, name_path_pattern: str, relative_path: str = "", include_body: bool = False) -> _StubCollection:
                sym = SimpleNamespace(name=name_path_pattern, symbol_kind=SymbolKind.Function, symbol_kind_name="Function")
                # Simulates a partial-coverage warning line prepended before the JSON payload
                return _StubCollection(
                    [sym],
                    'WARNING: Symbol results are partial (scope: file)\n[{"name": "greet"}]',
                )

        monkeypatch.setattr("serena.agent.SerenaAgent", _StubAgent)
        monkeypatch.setattr("serena.repl.api.lsp_api.LspApi", _StubLspApi)

        result = cli_runner.invoke(ProjectCommands.health_check, [temp_project_dir])
        assert result.exit_code == 0, result.output
        assert "Health check passed" in result.output
        assert shutdown_calls == 1

    def test_health_check_skips_many_unsupported_files_before_valid_source(self, cli_runner, temp_project_dir, monkeypatch) -> None:
        from types import SimpleNamespace

        from solidlsp.ls_types import SymbolKind

        for idx in range(12):
            Path(temp_project_dir, f"a_unsupported_{idx:02d}.py").write_text("# " + ("x" * 1200) + "\n", encoding="utf-8")
        Path(temp_project_dir, "z_valid.py").write_text("def compute():\n    return 42\n", encoding="utf-8")
        create_result = cli_runner.invoke(ProjectCommands.create, [temp_project_dir, "--language", "python"])
        assert create_result.exit_code == 0, create_result.output

        shutdown_calls = 0

        class _StubCollection:
            def __init__(self, symbols: list[SimpleNamespace], rendered: str, coverage_status: str = "complete") -> None:
                self.symbols = symbols
                self._rendered = rendered
                self.query_result = SimpleNamespace(coverage=SimpleNamespace(status=coverage_status))

            def __len__(self) -> int:
                return len(self.symbols)

            def represent(self) -> str:
                return self._rendered

        class _StubAgent:
            def __init__(self, *args, **kwargs) -> None:
                pass

            def execute_task(self, task):
                return task()

            def on_shutdown(self, timeout: float = 2.0) -> None:
                nonlocal shutdown_calls
                shutdown_calls += 1

        class _StubLspApi:
            def __init__(self, _agent) -> None:
                pass

            def get_symbols_overview(self, relative_path: str) -> _StubCollection:
                if "unsupported_" in relative_path:
                    return _StubCollection([], "[]", coverage_status="unsupported")
                sym = SimpleNamespace(name="compute", symbol_kind=SymbolKind.Function, symbol_kind_name="Function")
                return _StubCollection([sym], '[{"name": "compute"}]')

            def find_symbol(self, name_path_pattern: str, relative_path: str = "", include_body: bool = False) -> _StubCollection:
                sym = SimpleNamespace(name=name_path_pattern, symbol_kind=SymbolKind.Function, symbol_kind_name="Function")
                return _StubCollection([sym], '[{"name": "compute"}]')

        monkeypatch.setattr("serena.agent.SerenaAgent", _StubAgent)
        monkeypatch.setattr("serena.repl.api.lsp_api.LspApi", _StubLspApi)

        result = cli_runner.invoke(ProjectCommands.health_check, [temp_project_dir])
        assert result.exit_code == 0, result.output
        assert "Health check passed" in result.output
        assert shutdown_calls == 1

    def test_health_check_shuts_down_agent_on_failure(self, cli_runner, temp_project_dir_with_python_file, monkeypatch) -> None:
        create_result = cli_runner.invoke(ProjectCommands.create, [temp_project_dir_with_python_file, "--language", "python"])
        assert create_result.exit_code == 0, create_result.output

        shutdown_calls = 0

        class _StubAgent:
            def __init__(self, *args, **kwargs) -> None:
                pass

            def execute_task(self, task):
                return task()

            def on_shutdown(self, timeout: float = 2.0) -> None:
                nonlocal shutdown_calls
                shutdown_calls += 1

        class _FailingLspApi:
            def __init__(self, _agent) -> None:
                pass

            def get_symbols_overview(self, _relative_path: str):
                raise RuntimeError("language server unavailable")

        monkeypatch.setattr("serena.agent.SerenaAgent", _StubAgent)
        monkeypatch.setattr("serena.repl.api.lsp_api.LspApi", _FailingLspApi)

        result = cli_runner.invoke(ProjectCommands.health_check, [temp_project_dir_with_python_file])
        assert result.exit_code == 1
        assert "Health check failed: language server unavailable" in result.output
        assert shutdown_calls == 1


class TestProjectFromCwdMutualExclusivity:
    """Tests for --project-from-cwd mutual exclusivity."""

    def test_project_from_cwd_with_project_flag_fails(self, cli_runner):
        """Test that --project-from-cwd with --project raises error."""
        result = cli_runner.invoke(
            TopLevelCommands.start_mcp_server,
            ["--project-from-cwd", "--project", "/some/path"],
        )
        assert result.exit_code != 0
        assert "cannot be used with" in result.output


class TestMemoriesCommands:
    """Tests for 'serena memories' CLI commands on unregistered and missing projects."""

    def test_memories_check_and_list_work_on_unregistered_project_with_project_yml(self, cli_runner, tmp_path: Path):
        from serena.cli import MemoryCommands
        from serena.config.serena_config import SerenaConfig

        project_dir = tmp_path / "unregistered_repo"
        memories_dir = project_dir / ".serena" / "memories"
        memories_dir.mkdir(parents=True)
        (project_dir / ".serena" / "project.yml").write_text('project_name: "unregistered_repo"\nlanguage_servers: []\n', encoding="utf-8")
        (memories_dir / "guide.md").write_text("See `mem:notes`.\n", encoding="utf-8")
        (memories_dir / "notes.md").write_text("Notes body.\n", encoding="utf-8")

        check_result = cli_runner.invoke(MemoryCommands.check, [str(project_dir)])
        assert check_result.exit_code == 0, check_result.output
        assert "No issues" in check_result.output or "0" in check_result.output or check_result.output.strip() != ""

        list_result = cli_runner.invoke(MemoryCommands.list, [str(project_dir)])
        assert list_result.exit_code == 0, list_result.output
        assert "guide" in list_result.output and "notes" in list_result.output

        # loading memories from disk must not register the project in global config
        config = SerenaConfig.from_config_file()
        assert config.get_registered_project(str(project_dir)) is None

    def test_memories_check_fails_without_project_yml(self, cli_runner, tmp_path: Path):
        from serena.cli import MemoryCommands

        empty_dir = tmp_path / "not_a_project"
        empty_dir.mkdir()

        result = cli_runner.invoke(MemoryCommands.check, [str(empty_dir)])
        assert result.exit_code != 0
        assert "No Serena project found" in result.output


if __name__ == "__main__":
    # For manual testing, you can run this file directly:
    # uv run pytest test/serena/test_cli_project_commands.py -v
    pytest.main([__file__, "-v"])
