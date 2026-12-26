"""
The type hierarchy over the language server backend: the subtypes and supertypes of a class, and
`find_implementing_symbols` falling back to the subtypes for a class the server reports no implementations for.

pyrefly answers `typeHierarchy/subtypes` and `/supertypes` with the whole chain (indirect descendants and ancestors
included, the LSP spec's "direct" notwithstanding), so the assertions are supersets. Servers which do not implement
`textDocument/prepareTypeHierarchy` reject the request (pyright, basedpyright and typescript-language-server with
MethodNotFound, `tsc --lsp` with InvalidRequest), which is reported as an unsupported query rather than an empty hierarchy.
"""

import json
import os
from pathlib import Path
from typing import Literal
from unittest.mock import MagicMock

import pytest

from serena.project import Project
from serena.repl.api.lsp_api import LspApi
from serena.symbol import LanguageServerSymbolRetriever
from serena.test_impact import TestImpactAnalyzer
from solidlsp.ls_config import LanguageServerId
from test.conftest import get_pytest_markers, project_with_explicit_ls_context

PYTHON_MODELS = os.path.join("test_repo", "models.py")


def _names(symbols) -> set[str]:
    return {s.name for s in symbols}


def _api(project: Project) -> LspApi:
    agent = MagicMock()
    agent.get_active_project_or_raise.return_value = project
    agent.serena_config.default_max_tool_answer_chars = 10_000
    return LspApi(agent)


@pytest.mark.parametrize(
    "ls_id",
    [pytest.param(LanguageServerId.PYTHON_PYREFLY, marks=get_pytest_markers(LanguageServerId.PYTHON_PYREFLY), id="python_pyrefly")],
)
class TestPythonTypeHierarchy:
    def test_subtypes_of_a_base_class(self, ls_id: LanguageServerId) -> None:
        with project_with_explicit_ls_context(ls_id) as project:
            retriever = LanguageServerSymbolRetriever(project)
            subtypes = retriever.find_subtype_symbols("BaseService", PYTHON_MODELS)
            assert {"DataService", "NetworkService"} <= _names(subtypes)
            assert "User" not in _names(subtypes), "an unrelated class is never a subtype"
            assert all(s.relative_path == PYTHON_MODELS for s in subtypes)

    def test_supertypes_of_a_multiply_inheriting_class(self, ls_id: LanguageServerId) -> None:
        with project_with_explicit_ls_context(ls_id) as project:
            retriever = LanguageServerSymbolRetriever(project)
            supertypes = retriever.find_supertype_symbols("DataSyncService", PYTHON_MODELS)
            assert {"DataService", "NetworkService"} <= _names(supertypes)
            assert "ABC" not in _names(supertypes), "a supertype outside the repository (typeshed) is skipped, never raised on"

    def test_find_implementations_of_a_class_falls_back_to_its_subtypes(self, ls_id: LanguageServerId) -> None:
        with project_with_explicit_ls_context(ls_id) as project:
            retriever = LanguageServerSymbolRetriever(project)
            implementations = retriever.find_implementing_symbols("BaseService", PYTHON_MODELS)
            assert {"DataService", "NetworkService"} <= _names(implementations)

    @pytest.mark.parametrize("direction", ["subtypes", "supertypes"])
    def test_answer_carries_no_warning(self, ls_id: LanguageServerId, direction: Literal["subtypes", "supertypes"]) -> None:
        with project_with_explicit_ls_context(ls_id) as project:
            # the supertypes of BaseService lie outside the project, which is a documented exclusion
            answer = _api(project).find_type_hierarchy("BaseService", PYTHON_MODELS, direction=direction).represent()
            assert isinstance(json.loads(answer), list)


@pytest.mark.parametrize(
    ("ls_id", "type_name", "relative_path"),
    [
        pytest.param(ls_id, type_name, relative_path, marks=get_pytest_markers(ls_id), id=ls_id.value)
        for ls_id, type_name, relative_path in (
            (LanguageServerId.PYTHON, "BaseService", PYTHON_MODELS),
            (LanguageServerId.PYTHON_BASEDPYRIGHT, "BaseService", PYTHON_MODELS),
            (LanguageServerId.TYPESCRIPT, "Greeter", "formatters.ts"),
            (LanguageServerId.TYPESCRIPT_TSGO, "Greeter", "formatters.ts"),
        )
    ],
)
class TestServerWithoutTypeHierarchy:
    def test_answer_is_marked_as_unsupported(self, ls_id: LanguageServerId, type_name: str, relative_path: str) -> None:
        with project_with_explicit_ls_context(ls_id) as project:
            api = _api(project)
            for direction in ("subtypes", "supertypes"):
                warning, symbols = api.find_type_hierarchy(type_name, relative_path, direction=direction).represent().split("\n", 1)
                assert warning.startswith("WARNING: Type hierarchy results are unsupported"), direction
                assert "prepareTypeHierarchy" in warning
                assert json.loads(symbols) == []


@pytest.mark.python
@pytest.mark.parametrize("ls_id", [LanguageServerId.PYTHON, LanguageServerId.PYTHON_BASEDPYRIGHT])
def test_impact_selection_reports_untraceable_test_subclasses(ls_id: LanguageServerId, tmp_path: Path) -> None:
    (tmp_path / "test_base.py").write_text(
        "import unittest\n\n\nclass TestBase(unittest.TestCase):\n    def test_a(self):\n        pass\n", encoding="utf-8"
    )
    with project_with_explicit_ls_context(ls_id, repo_root_override=str(tmp_path)) as project:
        result = TestImpactAnalyzer(project, LanguageServerSymbolRetriever(project)).analyze(relative_paths=["test_base.py"])

    gaps = [gap for gap in result.frontier_gaps if gap.kind == "partial_implementations"]
    assert any("TestBase" in gap.symbol for gap in gaps), result.frontier_gaps
