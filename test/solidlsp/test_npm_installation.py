import shutil
from pathlib import Path

import pytest

from solidlsp.language_servers.common import RuntimeDependencyCollection
from solidlsp.language_servers.npm import NpmInstallation, NpmPackage
from solidlsp.ls_exceptions import SolidLSPException


class TestNpmInstallation:
    @pytest.fixture(autouse=True)
    def _fake_npm(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Replaces the execution of npm and the check for commands in PATH."""
        self.installed: list[str] = []
        self.provided_paths: list[str] = []
        self.commands_in_path = {"node", "npm"}

        def run(command: list[str], cwd: str) -> None:
            self.installed.append(command[-1])
            for path in self.provided_paths:
                Path(path).parent.mkdir(parents=True, exist_ok=True)
                Path(path).touch()

        monkeypatch.setattr(RuntimeDependencyCollection, "_run_command", staticmethod(run))
        monkeypatch.setattr(shutil, "which", lambda command: command if command in self.commands_in_path else None)

    def _create_installation(self, install_dir: Path, version: str = "1.0", version_marker: str | None = None) -> NpmInstallation:
        installation = NpmInstallation(
            str(install_dir), [NpmPackage("peer", "3.0"), NpmPackage("@scope/server", version)], version_marker=version_marker
        )
        self.provided_paths = [installation.get_executable_path("server")]
        return installation

    def test_packages_are_installed_once(self, tmp_path: Path) -> None:
        installation = self._create_installation(tmp_path)
        executable_path = installation.get_executable_path("server")

        installation.ensure_installed(executable_path)
        assert self.installed == ["peer@3.0", "@scope/server@1.0"]

        installation.ensure_installed(executable_path)
        assert len(self.installed) == 2

    def test_incomplete_installation_is_repaired(self, tmp_path: Path) -> None:
        installation = self._create_installation(tmp_path)
        executable_path = installation.get_executable_path("server")
        installation.ensure_installed(executable_path)
        Path(executable_path).unlink()

        installation.ensure_installed(executable_path)

        assert Path(executable_path).exists()

    def test_changed_version_marker_causes_reinstallation(self, tmp_path: Path) -> None:
        for version in ("1.0", "2.0", "2.0"):
            installation = self._create_installation(tmp_path, version, version_marker=version)
            installation.ensure_installed(installation.get_executable_path("server"))

        assert self.installed == ["peer@3.0", "@scope/server@1.0", "peer@3.0", "@scope/server@2.0"]

    def test_missing_result_is_reported(self, tmp_path: Path) -> None:
        installation = self._create_installation(tmp_path)

        with pytest.raises(FileNotFoundError, match="other"):
            installation.ensure_installed(installation.get_executable_path("other"))

    def test_npm_is_needed_only_for_the_installation(self, tmp_path: Path) -> None:
        installation = self._create_installation(tmp_path)
        executable_path = installation.get_executable_path("server")

        self.commands_in_path = {"node"}
        with pytest.raises(SolidLSPException, match="npm"):
            installation.ensure_installed(executable_path)

        self.commands_in_path = {"node", "npm"}
        installation.ensure_installed(executable_path)
        self.commands_in_path = {"node"}
        installation.ensure_installed(executable_path)

        self.commands_in_path = set()
        with pytest.raises(SolidLSPException, match="Node.js"):
            installation.ensure_installed(executable_path)
