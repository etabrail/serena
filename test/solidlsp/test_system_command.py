import os
import sys
from pathlib import Path

import pytest

from solidlsp.language_servers.system_command import LanguageServerDependencyProviderSystemCommand, SystemCommand
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.settings import SolidLSPSettings


@pytest.fixture
def path_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The only directory in PATH"""
    path_dir = tmp_path / "bin"
    path_dir.mkdir()
    monkeypatch.setenv("PATH", str(path_dir))
    return path_dir


def _add_executable(directory: Path, name: str) -> str:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / (f"{name}.exe" if os.name == "nt" else name)
    path.touch(mode=0o755)
    return str(path)


def _is_same_path(path: str | None, expected_path: str) -> bool:
    return path is not None and os.path.normcase(os.path.normpath(path)) == os.path.normcase(expected_path)


class TestSystemCommand:
    def test_preferred_name_takes_precedence(self, path_dir: Path) -> None:
        command = SystemCommand(product_name="Tool", names=("tool6", "tool"), installation_hint="")

        tool = _add_executable(path_dir, "tool")
        assert _is_same_path(command.find(), tool)

        tool6 = _add_executable(path_dir, "tool6")
        assert _is_same_path(command.find(), tool6)

    def test_fallback_paths_are_used_only_if_the_command_is_not_in_path(
        self, path_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("TOOLS_DIR", str(tmp_path / "tools"))
        suffix = ".exe" if os.name == "nt" else ""
        command = SystemCommand(
            product_name="Tool", names=("tool",), fallback_paths=("${TOOLS_DIR}/tool-*/bin/tool" + suffix,), installation_hint=""
        )
        assert command.find() is None

        installed_tool = _add_executable(tmp_path / "tools" / "tool-1.0" / "bin", "tool")
        assert _is_same_path(command.find(), installed_tool)

        tool_in_path = _add_executable(path_dir, "tool")
        assert _is_same_path(command.find(), tool_in_path)

    @pytest.mark.usefixtures("path_dir")
    def test_missing_product_is_reported_with_installation_hint(self) -> None:
        command = SystemCommand(product_name="Tool", names=("tool",), installation_hint="Use the package manager.")

        with pytest.raises(SolidLSPException, match="Tool is not installed or not in PATH. Use the package manager."):
            command.get_path()

    def test_unusable_product_is_reported_with_the_reason(self) -> None:
        def create_command(python_code: str) -> SystemCommand:
            return SystemCommand(
                product_name="Package",
                names=(),
                fallback_paths=(sys.executable,),
                check_args=("-c", python_code),
                installation_hint="Use the package manager.",
            )

        assert _is_same_path(create_command("pass").get_path(), sys.executable)
        with pytest.raises(SolidLSPException, match=r"(?s)Package is not installed correctly.*no such package.*Use the package manager."):
            create_command("import sys; sys.exit('no such package')").get_path()


class TestLanguageServerDependencyProviderSystemCommand:
    SERVER = SystemCommand(product_name="Server", names=("server",), installation_hint="")
    RUNTIME = SystemCommand(product_name="Runtime", names=("runtime",), installation_hint="")

    def _create_launch_command(self, **settings: object) -> list[str]:
        provider = LanguageServerDependencyProviderSystemCommand(
            SolidLSPSettings.CustomLSSettings(settings),
            ls_resources_dir="",
            command=self.SERVER,
            launch_args=["--stdio"],
            prerequisites=[self.RUNTIME],
        )
        return provider.create_launch_command()

    def test_prerequisites_and_server_must_be_installed(self, path_dir: Path) -> None:
        with pytest.raises(SolidLSPException, match="Runtime is not installed"):
            self._create_launch_command()

        _add_executable(path_dir, "runtime")
        with pytest.raises(SolidLSPException, match="Server is not installed"):
            self._create_launch_command()

        server = _add_executable(path_dir, "server")
        path, *args = self._create_launch_command()
        assert _is_same_path(path, server)
        assert args == ["--stdio"]

    @pytest.mark.usefixtures("path_dir")
    def test_user_can_customise_the_launch_command(self) -> None:
        assert self._create_launch_command(ls_path="/opt/server") == ["/opt/server", "--stdio"]
        assert self._create_launch_command(ls_path="/opt/server", ls_extra_args=["-v"]) == ["/opt/server", "--stdio", "-v"]
        assert self._create_launch_command(ls_base_cmd=["run", "server"], ls_args=["--tcp"]) == ["run", "server", "--tcp"]
