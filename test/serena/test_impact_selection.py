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
    authoritative: bool = False,
) -> tuple[LanguageServerSymbolRetriever, MagicMock]:
    ls_mock = MagicMock(spec=SolidLanguageServer)
    ls_mock.repository_root_path = project.project_root
    ls_mock.get_authoritative_navigation.return_value = MagicMock() if authoritative else None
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
    retriever, _ls = _attach_mock_ls(project, monkeypatch, supported_suffixes=(".m",), authoritative=True)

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
    monkeypatch.setattr(
        retriever,
        "find_with_status",
        lambda pattern, **_kw: LanguageServerSymbolQueryResult(symbols=[], scope_kind="file"),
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
    assert result.suggested_command == "matlab -batch \"assertSuccess(runtests('WrapperTest.m', 'ProcedureName', 'testWrapper'))\""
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
    retriever, _ls = _attach_mock_ls(project, monkeypatch, supported_suffixes=(".m",), authoritative=True)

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
        "find_with_status",
        lambda pattern, substring_matching=False, within_relative_path=None: LanguageServerSymbolQueryResult(
            symbols=[sym_base_cls] if pattern == "BaseTest" and within_relative_path == "BaseTest.m" else [],
            scope_kind="file",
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
    assert result.suggested_command == "matlab -batch \"assertSuccess(runtests({'BaseTest.m', 'SubTest.m'}))\""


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
        "find_with_status",
        lambda pattern, substring_matching=False, within_relative_path=None: LanguageServerSymbolQueryResult(
            symbols=[sym_calc] if pattern == "calc" else [],
            scope_kind="file",
        ),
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

    # C1: Non-authoritative Python LSP reports status="partial" with best_effort_backend gap
    result = TestImpactAnalyzer(project, retriever).analyze(relative_paths=["core.py"], name_paths=["calc"])
    assert result.status == "partial"
    assert any(g.kind == "best_effort_backend" for g in result.frontier_gaps)
    with pytest.raises(IncompleteCoverageError):
        IncompleteCoverageError.check("find_impacted_tests", result.status)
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
    assert "max_depth_reached" in {g["kind"] for g in parsed["frontier_gaps"]}

    rendered_short = LspImpactedTests(depth_capped, LspImpactedTestsRenderer(fake_agent, 220)).represent()
    assert rendered_short.startswith("WARNING:")
    assert "max_depth_reached" in rendered_short
    assert len(rendered_short) <= 220


def test_from_git_diff_discovers_modified_tracked_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    subprocess.run(["git", "-C", str(tmp_path), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.email", "test@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.name", "Test User"], check=True, capture_output=True)

    # C2: Also verify subdirectory project_root inside a git repo!
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "work.m").write_text("function y = work()\n    y = 1;\nend\n", encoding="utf-8")
    (pkg / "WorkTest.m").write_text(
        "classdef WorkTest < matlab.unittest.TestCase\n"
        "    methods (Test)\n"
        "        function testWork(tc)\n"
        "            tc.verifyEqual(work(), 1);\n"
        "        end\n"
        "    end\n"
        "end\n",
        encoding="utf-8",
    )
    (pkg / "README.md").write_text("# doc\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(tmp_path), "commit", "-m", "init"], check=True, capture_output=True)

    # Clean tracked code-only edit -> status="complete" with 0 untraceable gaps
    (pkg / "work.m").write_text("function y = work()\n    y = 2;\nend\n", encoding="utf-8")

    project = _make_project(pkg, [LanguageServerId.MATLAB])
    retriever, _ls = _attach_mock_ls(project, monkeypatch, supported_suffixes=(".m",), authoritative=True)
    sym_work = _make_symbol(pkg, "work.m", "work", SymbolKind.Function, line=0, col=13)
    sym_test = _make_symbol(pkg, "WorkTest.m", "testWork", SymbolKind.Method, line=2, col=17, name_path="WorkTest/testWork")

    monkeypatch.setattr(
        retriever,
        "get_symbol_overview_with_status",
        lambda rel, depth=0: LanguageServerSymbolQueryResult(symbols=[sym_work] if rel == "work.m" else [], scope_kind="file"),
    )
    monkeypatch.setattr(
        retriever,
        "find_with_status",
        lambda pattern, **_kw: LanguageServerSymbolQueryResult(symbols=[], scope_kind="file"),
    )
    monkeypatch.setattr(
        retriever,
        "find_referencing_symbols_with_status_by_location",
        lambda loc, **_kw: ReferencingLanguageServerSymbolsResult(
            references=[ReferenceInLanguageServerSymbol(symbol=sym_test, line=3, character=27)] if loc.relative_path == "work.m" else [],
            coverage=ReferenceCoverage(),
        ),
    )

    clean_res = TestImpactAnalyzer(project, retriever).analyze(from_git_diff=True)
    assert clean_res.status == "complete"
    assert clean_res.frontier_gaps == ()
    assert clean_res.seed_symbols == ("work.m::work",)
    assert len(clean_res.impacted_tests) == 1
    assert clean_res.impacted_tests[0].relative_path == "WorkTest.m"

    # C2: Non-code edit + untracked file emit untraceable_git_change gaps and force status="partial"
    (pkg / "README.md").write_text("# updated\n", encoding="utf-8")
    (pkg / "untracked.m").write_text("function x()\nend\n", encoding="utf-8")
    mixed_res = TestImpactAnalyzer(project, retriever).analyze(from_git_diff=True)
    assert mixed_res.status == "partial"
    untraceable_paths = {g.relative_path for g in mixed_res.frontier_gaps if g.kind == "untraceable_git_change"}
    assert "README.md" in untraceable_paths
    assert "untracked.m" in untraceable_paths


def test_find_impacted_tests_tool_is_optional() -> None:
    assert issubclass(FindImpactedTestsTool, ToolMarkerOptional)
    assert FindImpactedTestsTool.get_name_from_cls() == "find_impacted_tests"


def test_matlab_classifier_scanner_arguments_hooks_and_command_safety(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from serena.test_impact import ImpactedTestTarget, MatlabTestClassifier, _to_posix_rel_path

    # H8: leading dot in hidden directories is preserved
    assert _to_posix_rel_path(".hidden/mod.py") == ".hidden/mod.py"
    assert _to_posix_rel_path("./pkg/mod.py") == "pkg/mod.py"

    # C6: arguments block inside methods (Test), methods(testCase) call, nested parens,
    # TestParameter properties, TestCase constructor, nested helper inside (Test) method (H9)
    tc_src = (
        "classdef AdvTest < matlab.unittest.TestCase;\n"
        "    properties (TestParameter)\n"
        "        Scale = {1, 2}\n"
        "    end\n"
        "    methods\n"
        "        function tc = AdvTest()\n"
        "        end\n"
        "    end\n"
        "    methods (Description='case (1)', Test, TestTags={'front end'})\n"
        "        function testFirst(testCase, Scale)\n"
        "            arguments\n"
        "                testCase (1,1) AdvTest\n"
        "                Scale (1,1) double\n"
        "            end\n"
        "            m = methods(testCase); %#ok<NASGU>\n"
        "            nestedHelper();\n"
        "            function nestedHelper()\n"
        "                testCase.verifyGreaterThan(Scale, 0);\n"
        "            end\n"
        "        end\n"
        "        function testSecond(testCase)\n"
        "            %{\n"
        "              %{ nested comment with end %}\n"
        "            %}\n"
        "            s = 'don''t break end' ... inline comment with end\n"
        "                ;\n"
        "            testCase.verifyNotEmpty(s);\n"
        "        end\n"
        "    end\n"
        "end\n"
    )
    (tmp_path / "AdvTest.m").write_text(tc_src, encoding="utf-8")

    # H9: plain helper named TestUtils.m must NOT be misclassified as a test
    (tmp_path / "TestUtils.m").write_text("function y = TestUtils(x)\n    y = x + 1;\nend\n", encoding="utf-8")

    # C6: functiontests setupOnce hook
    (tmp_path / "funcSuiteTest.m").write_text(
        "function tests = funcSuiteTest\n"
        "    tests = functiontests(localfunctions);\n"
        "end\n"
        "function setupOnce(testCase)\n"
        "    testCase.TestData.v = 1;\n"
        "end\n"
        "function testOne(testCase)\n"
        "    verifyEqual(testCase, testCase.TestData.v, 1);\n"
        "end\n",
        encoding="utf-8",
    )

    # H9: @Class/method.m prototype lookup in @Class/Class.m
    cls_dir = tmp_path / "@FolderTest"
    cls_dir.mkdir()
    (cls_dir / "FolderTest.m").write_text(
        "classdef FolderTest < matlab.unittest.TestCase\n    methods (Test)\n        testProto(testCase)\n    end\nend\n",
        encoding="utf-8",
    )
    (cls_dir / "testProto.m").write_text("function testProto(testCase)\n    testCase.verifyTrue(true);\nend\n", encoding="utf-8")

    project = _make_project(tmp_path, [LanguageServerId.MATLAB])
    retriever, _ls = _attach_mock_ls(project, monkeypatch, supported_suffixes=(".m",), authoritative=True)
    clf = MatlabTestClassifier()
    cache: dict[str, str] = {}

    sym_second = _make_symbol(tmp_path, "AdvTest.m", "testSecond", SymbolKind.Method, line=20, col=17, name_path="AdvTest/testSecond")
    c_second = clf.classify_symbol(sym_second, "AdvTest.m", str(tmp_path), retriever, cache)
    assert c_second is not None and c_second.kind == "unittest_method" and c_second.test_symbol == "AdvTest/testSecond"

    sym_nested = _make_symbol(
        tmp_path,
        "AdvTest.m",
        "nestedHelper",
        SymbolKind.Function,
        line=16,
        col=21,
        name_path="AdvTest/testFirst/nestedHelper",
    )
    c_nested = clf.classify_symbol(sym_nested, "AdvTest.m", str(tmp_path), retriever, cache)
    assert c_nested is not None and c_nested.kind == "unittest_method" and c_nested.test_symbol == "AdvTest/testFirst"

    sym_param = _make_symbol(tmp_path, "AdvTest.m", "Scale", SymbolKind.Property, line=2, col=8, name_path="AdvTest/Scale")
    c_param = clf.classify_symbol(sym_param, "AdvTest.m", str(tmp_path), retriever, cache)
    assert c_param is not None and c_param.kind == "unittest_class"

    sym_ctor = _make_symbol(tmp_path, "AdvTest.m", "AdvTest", SymbolKind.Constructor, line=5, col=22, name_path="AdvTest/AdvTest")
    c_ctor = clf.classify_symbol(sym_ctor, "AdvTest.m", str(tmp_path), retriever, cache)
    assert c_ctor is not None and c_ctor.kind == "unittest_class"

    sym_utils = _make_symbol(tmp_path, "TestUtils.m", "TestUtils", SymbolKind.Function, line=0, col=13)
    assert clf.classify_symbol(sym_utils, "TestUtils.m", str(tmp_path), retriever, cache) is None

    sym_setup_once = _make_symbol(tmp_path, "funcSuiteTest.m", "setupOnce", SymbolKind.Function, line=3, col=9)
    c_setup = clf.classify_symbol(sym_setup_once, "funcSuiteTest.m", str(tmp_path), retriever, cache)
    assert c_setup is not None and c_setup.kind == "function_test"

    sym_proto = _make_symbol(tmp_path, "@FolderTest/testProto.m", "testProto", SymbolKind.Method, line=0, col=9)
    c_proto = clf.classify_symbol(sym_proto, "@FolderTest/testProto.m", str(tmp_path), retriever, cache)
    assert c_proto is not None and c_proto.kind == "unittest_method" and c_proto.test_symbol == "FolderTest/testProto"

    # H7: Multi-file isolated procedures use TestSuite.fromFile array + assertSuccess; unsafe shell chars return None
    multi_cmd = clf.format_suggested_command(
        [
            ImpactedTestTarget(
                relative_path="ATest.m",
                test_symbol="ATest/testA",
                test_kind="unittest_method",
                distance=1,
                call_chain=(),
            ),
            ImpactedTestTarget(
                relative_path="@FolderTest/testProto.m",
                test_symbol="FolderTest/testProto",
                test_kind="unittest_method",
                distance=1,
                call_chain=(),
            ),
        ],
        str(tmp_path),
    )
    assert multi_cmd is not None
    assert "assertSuccess(runtests([" in multi_cmd
    assert "matlab.unittest.TestSuite.fromFile('ATest.m', 'ProcedureName', 'testA')" in multi_cmd
    assert "matlab.unittest.TestSuite.fromFile('@FolderTest/FolderTest.m', 'ProcedureName', 'testProto')" in multi_cmd

    unsafe_cmd = clf.format_suggested_command(
        [
            ImpactedTestTarget(
                relative_path='bad"$(whoami)Test.m',
                test_symbol=None,
                test_kind="test_file",
                distance=1,
                call_chain=(),
            )
        ],
        str(tmp_path),
    )
    assert unsafe_cmd is None


def test_seeding_coverage_properties_scripts_abstract_subclass_and_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from serena.symbol import SymbolQueryCoverage

    (tmp_path / "Cfg.m").write_text("classdef Cfg\n    properties\n        Rate = 1\n    end\nend\n", encoding="utf-8")
    (tmp_path / "runScript.m").write_text("x = 1;\ny = Cfg.Rate;\n", encoding="utf-8")
    (tmp_path / "AbstractBaseTest.m").write_text(
        "classdef (Abstract) AbstractBaseTest < matlab.unittest.TestCase\n"
        "    methods (Test)\n"
        "        function testShared(tc)\n"
        "            tc.verifyEqual(Cfg.Rate, 1);\n"
        "        end\n"
        "    end\n"
        "end\n",
        encoding="utf-8",
    )
    (tmp_path / "ConcreteSubTest.m").write_text(
        "classdef ConcreteSubTest < AbstractBaseTest\nend\n",
        encoding="utf-8",
    )

    project = _make_project(tmp_path, [LanguageServerId.MATLAB])
    retriever, _ls = _attach_mock_ls(project, monkeypatch, supported_suffixes=(".m",), authoritative=True)

    sym_rate = _make_symbol(tmp_path, "Cfg.m", "Rate", SymbolKind.Property, line=2, col=8, name_path="Cfg/Rate")
    sym_cfg = _make_symbol(tmp_path, "Cfg.m", "Cfg", SymbolKind.Class, line=0, col=9, children=[sym_rate.symbol_root])
    sym_script = _make_symbol(tmp_path, "runScript.m", "runScript", SymbolKind.File, line=0, col=0)
    sym_abs_cls = _make_symbol(tmp_path, "AbstractBaseTest.m", "AbstractBaseTest", SymbolKind.Class, line=0, col=20)
    sym_shared_test = _make_symbol(
        tmp_path,
        "AbstractBaseTest.m",
        "testShared",
        SymbolKind.Method,
        line=2,
        col=17,
        name_path="AbstractBaseTest/testShared",
    )
    sym_concrete = _make_symbol(tmp_path, "ConcreteSubTest.m", "ConcreteSubTest", SymbolKind.Class, line=0, col=9)

    monkeypatch.setattr(
        retriever,
        "get_symbol_overview_with_status",
        lambda rel, depth=0: LanguageServerSymbolQueryResult(symbols=[sym_cfg] if rel == "Cfg.m" else [], scope_kind="file"),
    )
    monkeypatch.setattr(
        retriever,
        "find_with_status",
        lambda pattern, substring_matching=False, within_relative_path=None: LanguageServerSymbolQueryResult(
            symbols=[sym_abs_cls] if pattern == "AbstractBaseTest" and within_relative_path == "AbstractBaseTest.m" else [],
            scope_kind="file",
        ),
    )

    queried_files: list[str] = []

    def _refs(loc, **_kw) -> ReferencingLanguageServerSymbolsResult:
        queried_files.append(loc.relative_path)
        if loc.relative_path == "Cfg.m" and loc.line == 2:
            return ReferencingLanguageServerSymbolsResult(
                references=[
                    ReferenceInLanguageServerSymbol(symbol=sym_script, line=1, character=4),
                    ReferenceInLanguageServerSymbol(symbol=sym_shared_test, line=3, character=27),
                ],
                coverage=ReferenceCoverage(),
            )
        return ReferencingLanguageServerSymbolsResult(references=[], coverage=ReferenceCoverage())

    monkeypatch.setattr(retriever, "find_referencing_symbols_with_status_by_location", _refs)
    monkeypatch.setattr(
        retriever,
        "find_implementing_symbols_by_location_with_status",
        lambda loc, **_kw: ImplementingLanguageServerSymbolsResult(
            symbols=[sym_concrete] if loc.relative_path == "AbstractBaseTest.m" else [],
            coverage=ImplementationCoverage(),
        ),
    )
    monkeypatch.setattr(
        retriever,
        "find_supertype_symbols_by_location",
        lambda loc: [sym_abs_cls] if loc.relative_path == "ConcreteSubTest.m" else [],
    )

    analyzer = TestImpactAnalyzer(project, retriever)
    res = analyzer.analyze(relative_paths=["Cfg.m"])

    # C3: Property `Cfg/Rate` WAS seeded (not dropped by is_low_level())!
    assert "Cfg.m::Cfg/Rate" in res.seed_symbols
    # C5: Non-test MATLAB script `runScript.m` emitted unsupported_symbol and was NEVER queried at (0, 0)!
    assert "runScript.m" not in queried_files
    assert any(g.kind == "unsupported_symbol" and g.relative_path == "runScript.m" for g in res.frontier_gaps)
    # C7: unittest_method on AbstractBaseTest propagated to ConcreteSubTest AND AbstractBaseTest excluded from command!
    assert any(t.relative_path == "ConcreteSubTest.m" for t in res.impacted_tests)
    assert res.suggested_command == "matlab -batch \"assertSuccess(runtests('ConcreteSubTest.m'))\""

    # Sole AbstractBaseTest target (no concrete subclasses) -> returns None; Abstract=false is NOT skipped
    from serena.test_impact import ImpactedTestTarget, MatlabTestClassifier

    mclf = MatlabTestClassifier()
    assert (
        mclf.format_suggested_command(
            [
                ImpactedTestTarget(
                    relative_path="AbstractBaseTest.m",
                    test_symbol="AbstractBaseTest/testShared",
                    test_kind="unittest_method",
                    distance=1,
                    call_chain=(),
                )
            ],
            str(tmp_path),
        )
        is None
    )
    (tmp_path / "ConcreteAttrTest.m").write_text(
        "classdef (Abstract = false) ConcreteAttrTest < matlab.unittest.TestCase\nend\n",
        encoding="utf-8",
    )
    assert (
        mclf.format_suggested_command(
            [
                ImpactedTestTarget(
                    relative_path="ConcreteAttrTest.m",
                    test_symbol="ConcreteAttrTest",
                    test_kind="unittest_class",
                    distance=1,
                    call_chain=(),
                )
            ],
            str(tmp_path),
        )
        == "matlab -batch \"assertSuccess(runtests('ConcreteAttrTest.m'))\""
    )

    # C4: Partial symbol overview forces status="partial"
    monkeypatch.setattr(
        retriever,
        "get_symbol_overview_with_status",
        lambda rel, depth=0: LanguageServerSymbolQueryResult(
            symbols=[sym_cfg],
            scope_kind="file",
            coverage=SymbolQueryCoverage(failed_files=("Cfg.m",)),
        ),
    )
    partial_seed = analyzer.analyze(relative_paths=["Cfg.m"])
    assert partial_seed.status == "partial"
    assert any(g.kind == "partial_references" for g in partial_seed.frontier_gaps)

    # M10: bool rejected for max_depth/max_nodes, empty name_paths rejected, Body 3 keeps unsupported_reason
    with pytest.raises(ValueError, match="max_depth"):
        analyzer.analyze(relative_paths=["Cfg.m"], max_depth=True)
    with pytest.raises(ValueError, match="max_nodes"):
        analyzer.analyze(relative_paths=["Cfg.m"], max_nodes=False)
    with pytest.raises(ValueError, match="non-empty"):
        analyzer.analyze(relative_paths=["Cfg.m"], name_paths=[])

    from serena.test_impact import ImpactedTestsResult, TestImpactGap

    unsup_res = ImpactedTestsResult(
        status="unsupported",
        seed_symbols=(),
        impacted_tests=(),
        frontier_gaps=(TestImpactGap(kind="unsupported_symbol", symbol="x", relative_path="Cfg.m", reason="detail " * 80),),
        visited_symbol_count=0,
        suggested_command=None,
        unsupported_reason="All seeds unsupported",
    )
    fake_agent = SimpleNamespace(serena_config=SimpleNamespace(default_max_tool_answer_chars=20000))
    rendered = LspImpactedTests(unsup_res, LspImpactedTestsRenderer(fake_agent, 350)).represent()
    assert "All seeds unsupported" in rendered


def test_rust_inline_cfg_test_and_integration_helper_handling(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from serena.test_impact import DefaultTestClassifier, ImpactedTestTarget

    (tmp_path / "src").mkdir()
    (tmp_path / "tests" / "common").mkdir(parents=True)
    lib_rs = tmp_path / "src" / "lib.rs"
    lib_rs.write_text(
        "pub fn add(a: i32, b: i32) -> i32 { a + b }\n"
        "\n"
        "#[cfg(test)]\n"
        "mod tests {\n"
        "    use super::*;\n"
        "    #[test]\n"
        "    fn it_adds() {\n"
        "        assert_eq!(add(1, 2), 3);\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "common" / "mod.rs").write_text("pub fn setup() {}\n", encoding="utf-8")
    (tmp_path / "tests" / "integration.rs").write_text("#[tokio::test]\nasync fn runs_flow() {}\n", encoding="utf-8")

    project = _make_project(tmp_path, [LanguageServerId.RUST])
    retriever, _ls = _attach_mock_ls(project, monkeypatch, supported_suffixes=(".rs",))
    clf = DefaultTestClassifier()
    cache: dict[str, str] = {}

    sym_inline_test = _make_symbol(tmp_path, "src/lib.rs", "it_adds", SymbolKind.Function, line=6, col=7, name_path="tests/it_adds")
    c_inline = clf.classify_symbol(sym_inline_test, "src/lib.rs", str(tmp_path), retriever, cache)
    assert c_inline is not None and c_inline.kind == "unittest_method" and c_inline.test_symbol == "tests/it_adds"

    sym_cfg_mod = _make_symbol(tmp_path, "src/lib.rs", "tests", SymbolKind.Module, line=3, col=4, name_path="tests")
    c_mod = clf.classify_symbol(sym_cfg_mod, "src/lib.rs", str(tmp_path), retriever, cache)
    assert c_mod is not None and c_mod.kind == "unittest_class" and c_mod.test_symbol == "tests"

    # Plain production function in src/lib.rs is NOT classified as a test
    sym_prod = _make_symbol(tmp_path, "src/lib.rs", "add", SymbolKind.Function, line=0, col=7)
    assert clf.classify_symbol(sym_prod, "src/lib.rs", str(tmp_path), retriever, cache) is None

    # Shared integration helper tests/common/mod.rs is NOT classified as a test
    sym_common = _make_symbol(tmp_path, "tests/common/mod.rs", "setup", SymbolKind.Function, line=0, col=7)
    assert clf.classify_symbol(sym_common, "tests/common/mod.rs", str(tmp_path), retriever, cache) is None

    # Integration test #[tokio::test] in tests/integration.rs -> cargo test --test integration runs_flow
    sym_int = _make_symbol(tmp_path, "tests/integration.rs", "runs_flow", SymbolKind.Function, line=1, col=9)
    c_int = clf.classify_symbol(sym_int, "tests/integration.rs", str(tmp_path), retriever, cache)
    assert c_int is not None and c_int.kind == "function_test"

    assert (
        clf.format_suggested_command(
            [
                ImpactedTestTarget(
                    relative_path="src/lib.rs",
                    test_symbol="tests/it_adds",
                    test_kind="unittest_method",
                    distance=1,
                    call_chain=(),
                )
            ],
            str(tmp_path),
        )
        == "cargo test tests::it_adds"
    )
    assert (
        clf.format_suggested_command(
            [
                ImpactedTestTarget(
                    relative_path="tests/integration.rs",
                    test_symbol="runs_flow",
                    test_kind="function_test",
                    distance=1,
                    call_chain=(),
                )
            ],
            str(tmp_path),
        )
        == "cargo test --test integration runs_flow"
    )
