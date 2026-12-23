# SPDX-License-Identifier: GPL-3.0-or-later

import json
import pickle
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from serena.config.serena_config import ProjectConfig, SerenaConfig
from serena.project import Project
from serena.repl.api.lsp_api import IncompleteCoverageError, LspImpactedTests, LspImpactedTestsRenderer
from serena.symbol import (
    ImplementingLanguageServerSymbolsResult,
    LanguageServerSymbol,
    LanguageServerSymbolQueryResult,
    LanguageServerSymbolRetriever,
    ReferenceInLanguageServerSymbol,
    ReferencingLanguageServerSymbolsResult,
)
from serena.test_impact import TestImpactAnalyzer
from serena.tools import FindImpactedTestsTool, ToolMarkerOptional
from solidlsp.ls import SolidLanguageServer
from solidlsp.ls_config import LanguageServerId
from solidlsp.ls_types import SymbolKind
from solidlsp.navigation import ImplementationCoverage, ReferenceCoverage


def _make_symbol(
    tmp_path: Path,
    rel_path: str,
    name: str,
    kind: SymbolKind,
    *,
    line: int,
    col: int = 0,
    end_line: int | None = None,
    name_path: str | None = None,
    children: list[dict[str, Any]] | None = None,
) -> LanguageServerSymbol:
    abs_path = tmp_path / rel_path
    rng = {
        "start": {"line": line, "character": col},
        "end": {"line": end_line if end_line is not None else line, "character": col + len(name)},
    }
    raw: dict[str, Any] = {
        "name": name,
        "kind": kind,
        "range": rng,
        "selectionRange": rng,
        "location": {
            "uri": abs_path.as_uri(),
            "relativePath": rel_path.replace("\\", "/"),
            "absolutePath": str(abs_path),
            "range": rng,
        },
        "children": children or [],
    }
    if name_path is not None:
        raw["name_path"] = name_path
    return LanguageServerSymbol(raw)


def _make_project(tmp_path: Path, language_servers: list[LanguageServerId], ignored_paths: list[str] | None = None) -> Project:
    return Project(
        project_root=str(tmp_path),
        project_config=ProjectConfig(
            project_name="impact_test",
            language_servers=language_servers,
            ignored_paths=ignored_paths or [],
            read_only=False,
            ignore_all_files_in_gitignore=False,
        ),
        serena_config=SerenaConfig(gui_log_window=False, web_dashboard=False),
    )


def _attach_mock_ls(
    project: Project,
    monkeypatch: pytest.MonkeyPatch,
    *,
    supported_suffixes: tuple[str, ...],
    supports_impl: bool = True,
) -> tuple[LanguageServerSymbolRetriever, MagicMock]:
    ls_mock = MagicMock(spec=SolidLanguageServer)
    ls_mock.repository_root_path = project.project_root
    ls_mock.get_authoritative_navigation.return_value = None
    ls_mock.supports_implementation_request_for_server.return_value = supports_impl
    ls_mock.supports_type_hierarchy_request_for_server.return_value = False
    ls_mock.supports_call_hierarchy.return_value = False
    ls_mock.is_ignored_path.return_value = False

    ls_manager = MagicMock()
    ls_manager.get_language_server.return_value = ls_mock
    monkeypatch.setattr(project, "language_server_manager", ls_manager)

    retriever = LanguageServerSymbolRetriever(project)
    monkeypatch.setattr(retriever, "can_analyze_file", lambda rel: rel.lower().endswith(supported_suffixes))
    return retriever, ls_mock


def test_matlab_multihop_testcase_impact_selection_and_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "helper.m").write_text("function y = helper(x)\n    y = x + 1;\nend\n", encoding="utf-8")
    (tmp_path / "wrapper.m").write_text("function y = wrapper(x)\n    y = helper(x) * 2;\nend\n", encoding="utf-8")
    (tmp_path / "WrapperTest.m").write_text(
        "classdef WrapperTest < matlab.unittest.TestCase\n"
        "    methods (Test)\n"
        "        function testWrapper(testCase)\n"
        "            testCase.verifyEqual(wrapper(2), 6);\n"
        "        end\n"
        "    end\n"
        "end\n",
        encoding="utf-8",
    )
    (tmp_path / "OtherTest.m").write_text(
        "classdef OtherTest < matlab.unittest.TestCase\n"
        "    methods (Test)\n"
        "        function testUnrelated(testCase)\n"
        "            testCase.verifyEqual(1, 1);\n"
        "        end\n"
        "    end\n"
        "end\n",
        encoding="utf-8",
    )

    project = _make_project(tmp_path, [LanguageServerId.MATLAB])
    retriever, _ls = _attach_mock_ls(project, monkeypatch, supported_suffixes=(".m",))

    sym_helper = _make_symbol(tmp_path, "helper.m", "helper", SymbolKind.Function, line=0, col=13)
    sym_wrapper = _make_symbol(tmp_path, "wrapper.m", "wrapper", SymbolKind.Function, line=0, col=13)
    sym_test = _make_symbol(
        tmp_path,
        "WrapperTest.m",
        "testWrapper",
        SymbolKind.Method,
        line=2,
        col=17,
        name_path="WrapperTest/testWrapper",
    )

    monkeypatch.setattr(
        retriever,
        "get_symbol_overview_with_status",
        lambda rel, depth=0: LanguageServerSymbolQueryResult(
            symbols=[sym_helper] if rel == "helper.m" else [],
            scope_kind="file",
        ),
    )

    def _refs_by_loc(loc, **_kwargs) -> ReferencingLanguageServerSymbolsResult:
        if loc.relative_path == "helper.m":
            return ReferencingLanguageServerSymbolsResult(
                references=[ReferenceInLanguageServerSymbol(symbol=sym_wrapper, line=1, character=8)],
                coverage=ReferenceCoverage(),
            )
        if loc.relative_path == "wrapper.m":
            return ReferencingLanguageServerSymbolsResult(
                references=[ReferenceInLanguageServerSymbol(symbol=sym_test, line=3, character=33)],
                coverage=ReferenceCoverage(),
            )
        return ReferencingLanguageServerSymbolsResult(references=[], coverage=ReferenceCoverage())

    monkeypatch.setattr(retriever, "find_referencing_symbols_with_status_by_location", _refs_by_loc)

    analyzer = TestImpactAnalyzer(project, retriever)
    result = analyzer.analyze(relative_paths=["helper.m"])

    assert result.status == "complete"
    assert result.frontier_gaps == ()
    assert len(result.impacted_tests) == 1
    target = result.impacted_tests[0]
    assert target.relative_path == "WrapperTest.m"
    assert target.test_symbol == "WrapperTest/testWrapper"
    assert target.test_kind == "unittest_method"
    assert target.distance == 2
    assert target.call_chain == ("helper.m::helper", "wrapper.m::wrapper", "WrapperTest.m::WrapperTest/testWrapper")
    assert result.suggested_command == "matlab -batch \"runtests('WrapperTest.m', 'ProcedureName', 'testWrapper')\""
    # Verify picklability for project-server REPL transport
    assert pickle.loads(pickle.dumps(result)) == result


def test_matlab_setup_method_and_base_testcase_subclass_propagation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "fixture.m").write_text("function f = fixture()\n    f = 1;\nend\n", encoding="utf-8")
    (tmp_path / "BaseTest.m").write_text(
        "classdef BaseTest < matlab.unittest.TestCase\n"
        "    methods (TestMethodSetup)\n"
        "        function setup(testCase)\n"
        "            fixture();\n"
        "        end\n"
        "    end\n"
        "end\n",
        encoding="utf-8",
    )
    (tmp_path / "SubTest.m").write_text(
        "classdef SubTest < BaseTest\n"
        "    methods (Test)\n"
        "        function testChild(testCase)\n"
        "            testCase.verifyTrue(true);\n"
        "        end\n"
        "    end\n"
        "end\n",
        encoding="utf-8",
    )

    project = _make_project(tmp_path, [LanguageServerId.MATLAB])
    retriever, _ls = _attach_mock_ls(project, monkeypatch, supported_suffixes=(".m",))

    sym_fixture = _make_symbol(tmp_path, "fixture.m", "fixture", SymbolKind.Function, line=0, col=13)
    sym_base_cls = _make_symbol(tmp_path, "BaseTest.m", "BaseTest", SymbolKind.Class, line=0, col=9)
    sym_base_setup = _make_symbol(tmp_path, "BaseTest.m", "setup", SymbolKind.Method, line=2, col=17, name_path="BaseTest/setup")
    sym_sub_cls = _make_symbol(tmp_path, "SubTest.m", "SubTest", SymbolKind.Class, line=0, col=9)

    monkeypatch.setattr(
        retriever,
        "get_symbol_overview_with_status",
        lambda rel, depth=0: LanguageServerSymbolQueryResult(
            symbols=[sym_fixture] if rel == "fixture.m" else [],
            scope_kind="file",
        ),
    )
    monkeypatch.setattr(
        retriever,
        "find",
        lambda pattern, substring_matching=False, within_relative_path=None: (
            [sym_base_cls] if pattern == "BaseTest" and within_relative_path == "BaseTest.m" else []
        ),
    )
    monkeypatch.setattr(
        retriever,
        "find_supertype_symbols_by_location",
        lambda loc: [sym_base_cls] if loc.relative_path == "SubTest.m" else [],
    )
    monkeypatch.setattr(
        retriever,
        "find_referencing_symbols_with_status_by_location",
        lambda loc, **_kw: (
            ReferencingLanguageServerSymbolsResult(
                references=[ReferenceInLanguageServerSymbol(symbol=sym_base_setup, line=3, character=12)],
                coverage=ReferenceCoverage(),
            )
            if loc.relative_path == "fixture.m"
            else ReferencingLanguageServerSymbolsResult(references=[], coverage=ReferenceCoverage())
        ),
    )
    monkeypatch.setattr(
        retriever,
        "find_implementing_symbols_by_location_with_status",
        lambda loc, **_kw: (
            ImplementingLanguageServerSymbolsResult(symbols=[sym_sub_cls], coverage=ImplementationCoverage())
            if loc.relative_path == "BaseTest.m" and loc.line == 0
            else ImplementingLanguageServerSymbolsResult(symbols=[], coverage=ImplementationCoverage())
        ),
    )

    result = TestImpactAnalyzer(project, retriever).analyze(relative_paths=["fixture.m"])
    assert result.status == "complete"
    assert [(t.relative_path, t.test_symbol, t.test_kind) for t in result.impacted_tests] == [
        ("BaseTest.m", "BaseTest", "unittest_class"),
        ("SubTest.m", "SubTest", "unittest_class"),
    ]
    assert result.suggested_command == "matlab -batch \"runtests({'BaseTest.m', 'SubTest.m'})\""


def test_python_pytest_impact_selection_and_helper_expansion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "core.py").write_text("def calc(x):\n    return x + 1\n", encoding="utf-8")
    (tmp_path / "test_core.py").write_text(
        "def _make_val():\n    return calc(1)\n\nclass TestCalc:\n    def test_basic(self):\n        assert _make_val() == 2\n",
        encoding="utf-8",
    )

    project = _make_project(tmp_path, [LanguageServerId.PYTHON])
    retriever, _ls = _attach_mock_ls(project, monkeypatch, supported_suffixes=(".py",), supports_impl=False)

    sym_calc = _make_symbol(tmp_path, "core.py", "calc", SymbolKind.Function, line=0, col=4)
    sym_helper = _make_symbol(tmp_path, "test_core.py", "_make_val", SymbolKind.Function, line=0, col=4)
    sym_test = _make_symbol(
        tmp_path,
        "test_core.py",
        "test_basic",
        SymbolKind.Method,
        line=4,
        col=8,
        name_path="TestCalc/test_basic",
    )

    monkeypatch.setattr(
        retriever,
        "find",
        lambda pattern, substring_matching=False, within_relative_path=None: [sym_calc] if pattern == "calc" else [],
    )

    def _refs(loc, **_kw) -> ReferencingLanguageServerSymbolsResult:
        if loc.relative_path == "core.py":
            return ReferencingLanguageServerSymbolsResult(
                references=[ReferenceInLanguageServerSymbol(symbol=sym_helper, line=1, character=11)],
                coverage=ReferenceCoverage(),
            )
        if loc.relative_path == "test_core.py" and loc.line == 0:
            return ReferencingLanguageServerSymbolsResult(
                references=[ReferenceInLanguageServerSymbol(symbol=sym_test, line=5, character=15)],
                coverage=ReferenceCoverage(),
            )
        return ReferencingLanguageServerSymbolsResult(references=[], coverage=ReferenceCoverage())

    monkeypatch.setattr(retriever, "find_referencing_symbols_with_status_by_location", _refs)

    result = TestImpactAnalyzer(project, retriever).analyze(relative_paths=["core.py"], name_paths=["calc"])
    assert result.status == "complete"
    assert len(result.impacted_tests) == 1
    assert result.impacted_tests[0].test_symbol == "TestCalc/test_basic"
    assert result.impacted_tests[0].test_kind == "unittest_method"
    assert result.suggested_command == "pytest test_core.py::TestCalc::test_basic"


def test_partial_frontier_depth_cap_node_cap_and_renderer_shortening(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "a.py").write_text("def a(): pass\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("def b(): a()\n", encoding="utf-8")
    (tmp_path / "test_b.py").write_text("def test_b(): b()\n", encoding="utf-8")
    (tmp_path / "ignored.py").write_text("def ign(): pass\n", encoding="utf-8")

    project = _make_project(tmp_path, [LanguageServerId.PYTHON], ignored_paths=["ignored.py"])
    retriever, _ls = _attach_mock_ls(project, monkeypatch, supported_suffixes=(".py",), supports_impl=False)

    sym_a = _make_symbol(tmp_path, "a.py", "a", SymbolKind.Function, line=0, col=4)
    sym_b = _make_symbol(tmp_path, "b.py", "b", SymbolKind.Function, line=0, col=4)
    sym_test_b = _make_symbol(tmp_path, "test_b.py", "test_b", SymbolKind.Function, line=0, col=4)

    monkeypatch.setattr(
        retriever,
        "get_symbol_overview_with_status",
        lambda rel, depth=0: LanguageServerSymbolQueryResult(symbols=[sym_a] if rel == "a.py" else [], scope_kind="file"),
    )

    # 1. Partial reference frontier -> status="partial" + require_complete refusal
    monkeypatch.setattr(
        retriever,
        "find_referencing_symbols_with_status_by_location",
        lambda loc, **_kw: ReferencingLanguageServerSymbolsResult(
            references=[ReferenceInLanguageServerSymbol(symbol=sym_b, line=0, character=9)] if loc.relative_path == "a.py" else [],
            coverage=ReferenceCoverage(status="partial", reason="Untyped receiver call could not be excluded")
            if loc.relative_path == "a.py"
            else ReferenceCoverage(),
        ),
    )
    analyzer = TestImpactAnalyzer(project, retriever)
    partial_res = analyzer.analyze(relative_paths=["a.py"])
    assert partial_res.status == "partial"
    assert any(g.kind == "partial_references" for g in partial_res.frontier_gaps)
    with pytest.raises(IncompleteCoverageError):
        IncompleteCoverageError.check("find_impacted_tests", partial_res.status)

    # 2. Depth cap -> status="partial" + max_depth_reached
    monkeypatch.setattr(
        retriever,
        "find_referencing_symbols_with_status_by_location",
        lambda loc, **_kw: ReferencingLanguageServerSymbolsResult(
            references=[ReferenceInLanguageServerSymbol(symbol=sym_b, line=0, character=9)]
            if loc.relative_path == "a.py"
            else [ReferenceInLanguageServerSymbol(symbol=sym_test_b, line=0, character=14)]
            if loc.relative_path == "b.py"
            else [],
            coverage=ReferenceCoverage(),
        ),
    )
    depth_capped = analyzer.analyze(relative_paths=["a.py"], max_depth=1)
    assert depth_capped.status == "partial"
    assert any(g.kind == "max_depth_reached" for g in depth_capped.frontier_gaps)
    assert depth_capped.impacted_tests == ()

    # 3. Node cap -> status="partial" + max_nodes_reached
    node_capped = analyzer.analyze(relative_paths=["a.py"], max_nodes=1)
    assert node_capped.status == "partial"
    assert any(g.kind == "max_nodes_reached" for g in node_capped.frontier_gaps)

    # 4. Explicit ignored or unsupported or bare-string validation
    with pytest.raises(ValueError, match="ignored"):
        analyzer.analyze(relative_paths=["ignored.py"])
    with pytest.raises(ValueError, match="list/sequence"):
        analyzer.analyze(relative_paths="a.py")
    (tmp_path / "notes.txt").write_text("hello", encoding="utf-8")
    with pytest.raises(ValueError, match="No configured language server"):
        analyzer.analyze(relative_paths=["notes.txt"])

    # 5. Renderer warning banner & progressive budget shortening
    fake_agent = SimpleNamespace(serena_config=SimpleNamespace(default_max_tool_answer_chars=20000))
    rendered_full = LspImpactedTests(depth_capped, LspImpactedTestsRenderer(fake_agent, -1)).represent()
    assert "WARNING: Impacted-test selection is partial" in rendered_full
    parsed = json.loads(rendered_full.split("\n", 1)[1])
    assert parsed["status"] == "partial"
    assert parsed["frontier_gaps"][0]["kind"] == "max_depth_reached"

    rendered_short = LspImpactedTests(depth_capped, LspImpactedTestsRenderer(fake_agent, 220)).represent()
    assert "WARNING: Impacted-test selection is partial" in rendered_short
    assert len(rendered_short) <= 220


def test_from_git_diff_discovers_modified_tracked_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    subprocess.run(["git", "-C", str(tmp_path), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.email", "test@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.name", "Test User"], check=True, capture_output=True)

    (tmp_path / "mod.py").write_text("def work():\n    return 1\n", encoding="utf-8")
    (tmp_path / "README.md").write_text("# doc\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "mod.py", "README.md"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(tmp_path), "commit", "-m", "init"], check=True, capture_output=True)

    # Modify tracked code + non-code doc; also create an untracked file that should be ignored
    (tmp_path / "mod.py").write_text("def work():\n    return 2\n", encoding="utf-8")
    (tmp_path / "README.md").write_text("# updated\n", encoding="utf-8")
    (tmp_path / "untracked.py").write_text("def x(): pass\n", encoding="utf-8")

    project = _make_project(tmp_path, [LanguageServerId.PYTHON])
    retriever, _ls = _attach_mock_ls(project, monkeypatch, supported_suffixes=(".py",), supports_impl=False)
    sym_work = _make_symbol(tmp_path, "mod.py", "work", SymbolKind.Function, line=0, col=4)
    sym_test = _make_symbol(tmp_path, "test_mod.py", "test_work", SymbolKind.Function, line=0, col=4)
    (tmp_path / "test_mod.py").write_text("def test_work(): work()\n", encoding="utf-8")

    monkeypatch.setattr(
        retriever,
        "get_symbol_overview_with_status",
        lambda rel, depth=0: LanguageServerSymbolQueryResult(symbols=[sym_work] if rel == "mod.py" else [], scope_kind="file"),
    )
    monkeypatch.setattr(
        retriever,
        "find_referencing_symbols_with_status_by_location",
        lambda loc, **_kw: ReferencingLanguageServerSymbolsResult(
            references=[ReferenceInLanguageServerSymbol(symbol=sym_test, line=0, character=17)] if loc.relative_path == "mod.py" else [],
            coverage=ReferenceCoverage(),
        ),
    )

    result = TestImpactAnalyzer(project, retriever).analyze(from_git_diff=True)
    assert result.status == "complete"
    assert result.seed_symbols == ("mod.py::work",)
    assert len(result.impacted_tests) == 1
    assert result.impacted_tests[0].relative_path == "test_mod.py"


def test_find_impacted_tests_tool_is_optional() -> None:
    assert issubclass(FindImpactedTestsTool, ToolMarkerOptional)
    assert FindImpactedTestsTool.get_name_from_cls() == "find_impacted_tests"
