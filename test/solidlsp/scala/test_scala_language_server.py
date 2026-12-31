import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest

from solidlsp.language_servers.scala_language_server import ScalaLanguageServer
from solidlsp.ls_config import LanguageServerConfig, LanguageServerId
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.settings import SolidLSPSettings
from test.solidlsp.util.diagnostics import assert_file_diagnostics

SCALA_PROJECT = Path(__file__).resolve().parents[2] / "resources" / "repos" / "scala"

PACKAGE = Path("src/main/scala/com/example")
MAIN_FILE_PATH = str(PACKAGE / "Main.scala")

pytestmark = pytest.mark.scala


@pytest.fixture(scope="module")
def scala_ls(tmp_path_factory: pytest.TempPathFactory) -> Iterator[ScalaLanguageServer]:
    if not shutil.which("java"):
        pytest.skip("Scala integration tests require a JDK.")

    # Import a fresh build so Metals and sbt never write into the checkout.
    repo_root = tmp_path_factory.mktemp("scala")
    shutil.copytree(SCALA_PROJECT / "src", repo_root / "src")
    shutil.copy(SCALA_PROJECT / "build.sbt", repo_root)
    (repo_root / "project").mkdir()
    shutil.copy(SCALA_PROJECT / "project/build.properties", repo_root / "project")

    config = LanguageServerConfig(ls_id=LanguageServerId.SCALA)
    settings = SolidLSPSettings(
        project_data_path=str(repo_root),
        ls_specific_settings={LanguageServerId.SCALA: {"terminate_bloop_on_stop": True}},
    )
    try:
        ls = ScalaLanguageServer(config, str(repo_root), settings)
    except SolidLSPException as exc:
        if "Coursier is not installed" in str(exc):
            pytest.skip("Scala integration tests require Metals or Coursier.")
        raise

    with ls.start_server_context():
        yield ls


def test_scala_document_symbols(scala_ls):
    """Test document symbols for Main.scala"""
    symbols, _ = scala_ls.request_document_symbols(MAIN_FILE_PATH).get_all_symbols_and_roots()
    symbol_names = [s["name"] for s in symbols]
    assert symbol_names[0] == "com.example"
    assert symbol_names[1] == "Main"
    assert symbol_names[2] == "main"
    assert symbol_names[3] == "result"
    assert symbol_names[4] == "sum"
    assert symbol_names[5] == "add"
    assert symbol_names[6] == "someMethod"
    assert symbol_names[7] == "str"
    assert symbol_names[8] == "Config"
    assert symbol_names[9] == "field1"  # confirm https://github.com/oraios/serena/issues/688


def test_scala_definition_within_same_file(scala_ls):
    """Find the definition of add in the same file."""
    definitions = scala_ls.request_definition(MAIN_FILE_PATH, 12, 15)
    first_def = definitions[0]
    assert first_def["uri"].endswith("Main.scala")
    assert first_def["range"]["start"]["line"] == 16
    assert first_def["range"]["start"]["character"] == 6
    assert first_def["range"]["end"]["line"] == 16
    assert first_def["range"]["end"]["character"] == 9


def test_scala_find_definition_and_references_across_files(scala_ls):
    references = scala_ls.request_references(str(PACKAGE / "Utils.scala"), 7, 6)
    assert any(ref["uri"].endswith("Main.scala") and ref["range"]["start"] == {"line": 8, "character": 23} for ref in references)

    definitions = scala_ls.request_definition(MAIN_FILE_PATH, 8, 25)
    assert len(definitions) == 1

    first_def = definitions[0]
    assert first_def["uri"].endswith("Utils.scala")
    assert first_def["range"]["start"]["line"] == 7
    assert first_def["range"]["start"]["character"] == 6
    assert first_def["range"]["end"]["line"] == 7
    assert first_def["range"]["end"]["character"] == 14


def test_file_diagnostics(scala_ls) -> None:
    # Finish the initial build before adding a source with deliberate errors.
    scala_ls.request_references(MAIN_FILE_PATH, 16, 6)
    sample = PACKAGE / "DiagnosticsSample.scala"
    target = Path(scala_ls.repository_root_path) / sample
    shutil.copy(SCALA_PROJECT / "test_repo" / sample, target)
    try:
        assert_file_diagnostics(scala_ls, str(sample), ("missingGreeting",))
    finally:
        target.unlink()
