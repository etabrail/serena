import shutil
from pathlib import Path

import pytest

from solidlsp.ls_config import LanguageServerId
from test.conftest import get_repo_path, start_ls_context
from test.solidlsp.util.diagnostics import assert_file_diagnostics


@pytest.mark.vbnet
def test_compile_errors_are_reported_for_unrestored_project(tmp_path: Path) -> None:
    """The project's packages were never restored, as in a fresh clone, so the language server must load and restore it."""
    project_dir = tmp_path / "project"
    shutil.copytree(get_repo_path(LanguageServerId.VBNET), project_dir, ignore=shutil.ignore_patterns("bin", "obj", ".serena"))

    with start_ls_context(LanguageServerId.VBNET, repo_path=str(project_dir)) as language_server:
        assert_file_diagnostics(language_server, "DiagnosticsSample.vb", ("missingGreeting", "missingConsumerValue"), min_count=2)
