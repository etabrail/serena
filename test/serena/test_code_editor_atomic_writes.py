"""File integrity guarantees for edits through Serena's code editor."""

import os
import stat
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from serena.agent import SerenaAgent
from serena.code_editor import CodeEditor
from serena.config.serena_config import LineEnding
from serena.language_backend import BuiltinLanguageBackend
from serena.repl.api.edit_api import EditApi
from serena.util import file_system


def test_save_writes_through_a_symlinked_source_file(file_editing_agent: SerenaAgent, tmp_path: Path) -> None:
    target = tmp_path / "shared.py"
    target.write_text("old\n", encoding="utf-8")
    link = tmp_path / "module.py"
    try:
        link.symlink_to(target)
    except OSError as e:
        pytest.skip(f"Cannot create symlinks on this platform: {e}")

    EditApi(file_editing_agent).replace_content("module.py", "old", "new", mode="literal")

    assert link.is_symlink()
    assert target.read_text(encoding="utf-8") == "new\n"


@pytest.mark.skipif(sys.platform == "win32", reason="Windows does not model POSIX permission bits")
def test_save_preserves_the_executable_bit(file_editing_agent: SerenaAgent, tmp_path: Path) -> None:
    script = tmp_path / "run.sh"
    script.write_text("#!/bin/sh\necho old\n", encoding="utf-8")
    script.chmod(0o755)

    EditApi(file_editing_agent).replace_content("run.sh", "old", "new", mode="literal")

    assert stat.S_IMODE(script.stat().st_mode) == 0o755


def test_save_respects_encoding_and_line_endings(file_editing_agent: SerenaAgent, tmp_path: Path) -> None:
    project = file_editing_agent.get_active_project_or_raise()
    project.project_config.encoding = "latin-1"
    project.line_ending = LineEnding.CRLF
    source = tmp_path / "pkg" / "module.py"
    source.parent.mkdir()
    source.write_bytes(b"old\n")

    EditApi(file_editing_agent).replace_content("pkg/module.py", "old", "café", mode="literal")

    assert source.read_bytes() == "café\r\n".encode("latin-1")


class _InMemoryEditedFile(CodeEditor.EditedFile):
    """An ``EditedFile`` that holds its contents in memory."""

    def __init__(self, relative_path: str, contents: str) -> None:
        super().__init__(relative_path)
        self._contents = contents

    def get_contents(self) -> str:
        return self._contents

    def set_contents(self, contents: str) -> None:
        self._contents = contents

    def delete_text_between_positions(self, start_pos: Any, end_pos: Any) -> None:
        raise NotImplementedError

    def insert_text_at_position(self, pos: Any, text: str) -> None:
        raise NotImplementedError


class _StubCodeEditor(CodeEditor[Any]):
    """A ``CodeEditor`` whose only inherited behaviour under test is the file-saving path."""

    class DummyProject:
        """A dummy project object with only the attributes needed to construct a ``CodeEditor``."""

        def __init__(self) -> None:
            self.language_backend = BuiltinLanguageBackend.LSP.get_instance()

    def __init__(self, project_root: str, encoding: str = "utf-8", line_ending: LineEnding = LineEnding.NATIVE) -> None:
        self.project = self.DummyProject()
        self.project_root = project_root
        self.encoding = encoding
        self.line_ending = line_ending

    def _on_file_created(self, relative_path: str) -> None:
        pass

    @contextmanager
    def _open_file_context(self, relative_path: str) -> Iterator[CodeEditor.EditedFile]:
        abs_path = os.path.join(self.project_root, relative_path)
        with open(abs_path, encoding=self.encoding) as f:
            contents = f.read()
        yield _InMemoryEditedFile(relative_path, contents)

    def _find_unique_symbol(self, name_path: str, relative_file_path: str) -> Any:
        raise NotImplementedError

    def rename_symbol(self, name_path: str, relative_path: str, new_name: str) -> str:
        raise NotImplementedError


class TestSourceFileSaveIsAtomic:
    def _editor(self, tmp_path: Any, **kwargs: Any) -> _StubCodeEditor:
        return _StubCodeEditor(str(tmp_path), **kwargs)

    def test_interrupted_save_keeps_the_previous_file_content(self, tmp_path, monkeypatch):
        """A crash partway through the write must leave the file holding its old content."""
        source = tmp_path / "module.py"
        original = "def original():\n    return 1\n" * 40
        source.write_text(original, encoding="utf-8")

        real_fdopen = os.fdopen

        def crashing_fdopen(fd: int, *args: Any, **kwargs: Any) -> Any:
            f = real_fdopen(fd, *args, **kwargs)
            real_write = f.write

            def crashing_write(data: str) -> int:
                real_write(data[: len(data) // 4])
                f.flush()
                raise RuntimeError("simulated crash mid-write")

            f.write = crashing_write
            return f

        monkeypatch.setattr(file_system.os, "fdopen", crashing_fdopen)

        editor = self._editor(tmp_path)
        with pytest.raises(RuntimeError, match="simulated crash mid-write"):
            with editor.edited_file_context("module.py") as edited:
                edited.set_contents("def replacement():\n    return 2\n" * 40)

        assert source.read_text(encoding="utf-8") == original
        assert list(tmp_path.iterdir()) == [source], "the partial temp file must not be left behind"

    def test_successful_save_writes_the_new_content(self, tmp_path):
        source = tmp_path / "module.py"
        source.write_text("old\n", encoding="utf-8")

        editor = self._editor(tmp_path)
        with editor.edited_file_context("module.py") as edited:
            edited.set_contents("new\n")

        assert source.read_text(encoding="utf-8") == "new\n"
        assert list(tmp_path.iterdir()) == [source]

    @pytest.mark.parametrize("existing_newline", ["\n", "\r\n"])
    def test_save_preserves_the_existing_newline_in_native_mode(self, tmp_path, existing_newline: str):
        source = tmp_path / "module.py"
        source.write_bytes(f"old{existing_newline}".encode())

        editor = self._editor(tmp_path)
        with editor.edited_file_context("module.py") as edited:
            edited.set_contents("a\nb\n")

        assert source.read_bytes() == f"a{existing_newline}b{existing_newline}".encode()

    @pytest.mark.parametrize(
        ("line_ending", "expected_newline"),
        [(LineEnding.LF, "\n"), (LineEnding.CRLF, "\r\n")],
    )
    def test_save_respects_the_configured_newline(self, tmp_path, line_ending: LineEnding, expected_newline: str):
        source = tmp_path / "module.py"
        original_newline = "\r\n" if line_ending is LineEnding.LF else "\n"
        source.write_bytes(f"old{original_newline}".encode())

        editor = self._editor(tmp_path, line_ending=line_ending)
        with editor.edited_file_context("module.py") as edited:
            edited.set_contents("a\nb\n")

        assert source.read_bytes() == f"a{expected_newline}b{expected_newline}".encode()

    def test_save_does_not_double_cr_for_crlf_content_in_crlf_mode(self, tmp_path):
        source = tmp_path / "module.py"
        source.write_bytes(b"old\r\n")

        editor = self._editor(tmp_path, line_ending=LineEnding.CRLF)
        with editor.edited_file_context("module.py") as edited:
            edited.set_contents("a\r\nb\r\n")

        assert source.read_bytes() == b"a\r\nb\r\n"


def test_line_edits_preserve_utf8_bom_and_reject_negative_indices(file_editing_agent: SerenaAgent, tmp_path: Path) -> None:
    source = tmp_path / "bom.py"
    source.write_bytes("\ufefffirst = 1\nsecond = 2\n".encode())
    edit_api = EditApi(file_editing_agent)

    edit_api.insert_at_line("bom.py", 0, "# header\n")
    assert source.read_bytes().startswith(b"\xef\xbb\xbf# header\nfirst = 1")

    edit_api.replace_lines("bom.py", 0, 0, "# updated\n")
    assert source.read_bytes().startswith(b"\xef\xbb\xbf# updated\nfirst = 1")

    edit_api.delete_lines("bom.py", 0, 0)
    assert source.read_bytes().startswith(b"\xef\xbb\xbffirst = 1")

    with pytest.raises(ValueError):
        edit_api.insert_at_line("bom.py", -1, "bad\n")
    with pytest.raises(ValueError):
        edit_api.delete_lines("bom.py", -1, 0)


def test_find_text_coordinates_rejects_unmatched_optional_capture_group() -> None:
    from serena.util.text_utils import find_text_coordinates

    with pytest.raises(ValueError, match="did not participate"):
        find_text_coordinates("foo\n", r"foo(?:\.(bar))?")


def test_agent_get_repl_respects_active_project_context_read_only(tmp_path: Path) -> None:
    from serena.config.serena_config import ProjectConfig, SerenaConfig
    from serena.project import Project
    from solidlsp.ls_config import LanguageServerId

    proj_dir = tmp_path / "ro_proj"
    proj_dir.mkdir()
    (proj_dir / "main.py").write_text("x = 1\n", encoding="utf-8")
    serena_cfg = SerenaConfig(gui_log_window=False, web_dashboard=False)
    proj_cfg = ProjectConfig.autogenerate(proj_dir, serena_cfg, languages=[LanguageServerId.PYTHON])
    proj_cfg.read_only = True
    project = Project(project_root=str(proj_dir), project_config=proj_cfg, serena_config=serena_cfg)

    agent = SerenaAgent(serena_config=serena_cfg)
    assert agent._active_project is None
    with agent.active_project_context(project):
        repl = agent.get_repl()
        assert "Active project: ro_proj" in agent.get_current_config_overview()
        availability = repl.entrypoint.get_facade_availability_info()
        enabled_by_facade = {f.name: {m.name for m in f.methods if m.is_enabled} for f in availability.facades if f.is_enabled}
        assert "create_text_file" not in enabled_by_facade.get("file", set())
        assert "replace_content" not in enabled_by_facade.get("file", set())
