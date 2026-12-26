import shutil
import time
from pathlib import Path

import pytest

from solidlsp import SolidLanguageServer
from solidlsp.ls_config import LanguageServerId
from test.conftest import get_repo_path, start_ls_context
from test.solidlsp.util.diagnostics import assert_file_diagnostics


@pytest.mark.csharp
class TestCsharpDiagnostics:
    @pytest.mark.parametrize("language_server", [LanguageServerId.CSHARP], indirect=True)
    def test_file_diagnostics(self, language_server: SolidLanguageServer) -> None:
        assert_file_diagnostics(
            language_server,
            "DiagnosticsSample.cs",
            (),
            min_count=1,
        )


@pytest.mark.csharp
class TestUnrestoredProject:
    """A project whose packages were never restored, e.g. a fresh clone, which the language server restores itself."""

    _EXPECTED_ERRORS = ("missingGreeting", "missingConsumerValue")

    @staticmethod
    def _create_unrestored_project(target_dir: Path) -> Path:
        project_dir = target_dir / "project"
        shutil.copytree(get_repo_path(LanguageServerId.CSHARP), project_dir, ignore=shutil.ignore_patterns("bin", "obj", ".serena"))
        return project_dir

    def test_compile_errors_are_reported_from_the_first_request(self, tmp_path: Path) -> None:
        project_dir = self._create_unrestored_project(tmp_path)

        with start_ls_context(LanguageServerId.CSHARP, repo_path=str(project_dir)) as language_server:
            assert_file_diagnostics(language_server, "DiagnosticsSample.cs", self._EXPECTED_ERRORS, min_count=2)

    def test_unresolvable_package_neither_hides_compile_errors_nor_causes_repeated_restores(self, tmp_path: Path) -> None:
        project_dir = self._create_unrestored_project(tmp_path)
        (project_dir / "empty_feed").mkdir()
        (project_dir / "nuget.config").write_text(
            '<configuration><packageSources><clear /><add key="empty" value="./empty_feed" /></packageSources></configuration>',
            encoding="utf-8",
        )
        project_file = project_dir / "TestProject.csproj"
        package_reference = '<ItemGroup><PackageReference Include="Serena.No.Such.Package" Version="1.0.0" /></ItemGroup>'
        project_file.write_text(
            project_file.read_text(encoding="utf-8").replace("</Project>", f"{package_reference}</Project>"), encoding="utf-8"
        )

        with start_ls_context(LanguageServerId.CSHARP, repo_path=str(project_dir)) as language_server:
            assert_file_diagnostics(language_server, "DiagnosticsSample.cs", self._EXPECTED_ERRORS, min_count=2)

            # each restore rewrites the asset file
            assets_file = project_dir / "obj" / "project.assets.json"
            last_restore = assets_file.stat().st_mtime_ns
            time.sleep(4)
            assert assets_file.stat().st_mtime_ns == last_restore
