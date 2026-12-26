import os
import sys
from pathlib import Path

import pytest

from solidlsp.util.file_scan import breadth_first_file_scan


class TestBreadthFirstFileScan:
    @staticmethod
    def _create_files(root: Path, *relative_paths: str) -> None:
        for relative_path in relative_paths:
            path = root / relative_path
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()

    @staticmethod
    def _relative_paths(root: Path, files: list[str]) -> list[str]:
        return [Path(os.path.relpath(f, root)).as_posix() for f in files]

    def test_files_are_found_in_breadth_first_order(self, tmp_path: Path) -> None:
        self._create_files(tmp_path, "a/b/deepest.txt", "a/deeper.txt", "top.txt", ".hidden/hidden.txt")

        files = list(breadth_first_file_scan(str(tmp_path)))

        assert self._relative_paths(tmp_path, files) == ["top.txt", "a/deeper.txt", "a/b/deepest.txt"]

    def test_ignored_paths_are_neither_yielded_nor_traversed(self, tmp_path: Path) -> None:
        self._create_files(tmp_path, "src/App.csproj", "vendor/nested/Vendored.csproj", "Generated.csproj")

        files = list(breadth_first_file_scan(str(tmp_path), lambda relative_path: relative_path in {"vendor", "Generated.csproj"}))

        assert self._relative_paths(tmp_path, files) == ["src/App.csproj"]

    @pytest.mark.skipif(sys.platform != "win32", reason="reserved device names exist on Windows only")
    def test_entry_with_reserved_device_name_is_skipped(self, tmp_path: Path) -> None:
        r"""
        On Windows, a file named like a DOS device (e.g. "nul") is normalized to the device (``\\.\nul``), which has
        no path relative to the root. Such files result from commands like ``... > nul`` in Git Bash.
        """
        self._create_files(tmp_path, "TestRepo.sln")
        # the extended-length path prefix bypasses the normalization, which would otherwise target the device
        with open("\\\\?\\" + str(tmp_path / "nul"), "w", encoding="utf-8") as f:
            f.write("accidental shell redirect")

        files = list(breadth_first_file_scan(str(tmp_path)))

        assert self._relative_paths(tmp_path, files) == ["TestRepo.sln"]
