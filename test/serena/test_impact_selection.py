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
    LanguageServerSymbol,
    LanguageServerSymbolQueryResult,
    LanguageServerSymbolRetriever,
    ReferenceInLanguageServerSymbol,
    ReferencingLanguageServerSymbolsResult,
)
from serena.test_impact import (
    DefaultTestClassifier,
    ImpactedTestsResult,
    ImpactedTestTarget,
    MatlabTestCommandFormatter,
    TestClassifierRegistry,
    TestImpactAnalyzer,
    TestImpactGap,
    _to_posix_rel_path,
)
from serena.tools import FindImpactedTestsTool, ToolMarkerOptional
from solidlsp.ls import SolidLanguageServer
from solidlsp.ls_config import LanguageServerId
from solidlsp.ls_types import SymbolKind
from solidlsp.navigation import NavigationEntity, NavigationEntityKind, NavigationPosition, NavigationRange, ReferenceCoverage
from solidlsp.symbol_source import DiskSourceEvidence, SymbolSourceSnapshot
from solidlsp.test_impact import (
    AuthoritativeTestImpact,
    AuthoritativeTestImpactGap,
    AuthoritativeTestImpactResult,
    AuthoritativeTestImpactSeedResult,
    AuthoritativeTestImpactSelection,
    TestImpactSeedSpec,
)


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


def _make_nav_entity(
    tmp_path: Path,
    eid: str,
    rel_path: str,
    name: str,
    *,
    name_path: str | None = None,
    symbol_kind: SymbolKind = SymbolKind.Function,
    entity_kind: NavigationEntityKind = "symbol",
    line: int = 0,
) -> NavigationEntity:
    abs_path = tmp_path / rel_path
    nav_range = NavigationRange(
        start=NavigationPosition(line=line, character=0),
        end=NavigationPosition(line=line, character=len(name)),
    )
    rel_posix = rel_path.replace("\\", "/")
    snap = SymbolSourceSnapshot(
        uri=abs_path.as_uri(),
        absolute_path=str(abs_path),
        relative_path=rel_posix,
        evidence=DiskSourceEvidence(raw_byte_sha256="a" * 64),
    )
    return NavigationEntity(
        id=eid,
        entity_kind=entity_kind,
        uri=abs_path.as_uri(),
        relative_path=rel_posix,
        absolute_path=str(abs_path),
        name=name,
        name_path=name_path or name,
        container_name="",
        symbol_kind=symbol_kind,
        range=nav_range,
        selection_range=nav_range,
        source_snapshot=snap,
    )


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
    test_impact_provider: AuthoritativeTestImpact | None = None,
) -> tuple[LanguageServerSymbolRetriever, MagicMock]:
    ls_mock = MagicMock(spec=SolidLanguageServer)
    ls_mock.repository_root_path = project.project_root
    ls_mock.get_authoritative_navigation.return_value = MagicMock() if authoritative else None
    ls_mock.get_authoritative_test_impact.return_value = test_impact_provider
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


def test_matlab_authoritative_provider_delegates_single_request_and_projects_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "helper.m").write_text("function y = helper(x)\n    y = x + 1;\nend\n", encoding="utf-8")
    (tmp_path / "wrapper.m").write_text("function y = wrapper(x)\n    y = helper(x) * 2;\nend\n", encoding="utf-8")
    (tmp_path / "WrapperTest.m").write_text("classdef WrapperTest < matlab.unittest.TestCase\nend\n", encoding="utf-8")

    ent_helper = _make_nav_entity(tmp_path, "e0", "helper.m", "helper")
    ent_wrapper = _make_nav_entity(tmp_path, "e1", "wrapper.m", "wrapper")
    ent_test = _make_nav_entity(
        tmp_path, "e2", "WrapperTest.m", "testWrapper", name_path="WrapperTest/testWrapper", symbol_kind=SymbolKind.Method
    )
    ent_suite = _make_nav_entity(tmp_path, "e3", "WrapperTest.m", "WrapperTest", symbol_kind=SymbolKind.Class)

    provider = MagicMock(spec=AuthoritativeTestImpact)
    provider.resolve_test_impact.return_value = AuthoritativeTestImpactResult(
        outcome="analyzed",
        seed_results=(AuthoritativeTestImpactSeedResult(seed_index=0, roots=(ent_helper,)),),
        selections=(
            AuthoritativeTestImpactSelection(
                suite=ent_suite,
                kind="unittest_method",
                procedure="testWrapper",
                runnable=True,
                chain=(ent_helper, ent_wrapper, ent_test),
            ),
        ),
        visited_symbol_count=3,
        analyzed_non_test_count=2,
    )

    project = _make_project(tmp_path, [LanguageServerId.MATLAB])
    retriever, _ls = _attach_mock_ls(
        project,
        monkeypatch,
        supported_suffixes=(".m", ".mlx", ".mlapp"),
        authoritative=True,
        test_impact_provider=provider,
    )
    # Authoritative MATLAB seeds must never invoke generic symbol overviews
    overview_spy = MagicMock(side_effect=AssertionError("overview must not be called for authoritative test-impact seeds"))
    monkeypatch.setattr(retriever, "get_symbol_overview_with_status", overview_spy)

    result = TestImpactAnalyzer(project, retriever).analyze(relative_paths=["helper.m"])

    assert provider.resolve_test_impact.call_count == 1
    assert result.status == "complete"
    assert result.frontier_gaps == ()
    assert result.visited_symbol_count == 3
    assert result.seed_symbols == ("helper.m::helper",)
    assert len(result.impacted_tests) == 1
    target = result.impacted_tests[0]
    assert target.relative_path == "WrapperTest.m"
    assert target.test_symbol == "WrapperTest/testWrapper"
    assert target.test_kind == "unittest_method"
    assert target.distance == 2
    assert target.runnable is True
    assert target.call_chain == ("helper.m::helper", "wrapper.m::wrapper", "WrapperTest.m::WrapperTest/testWrapper")
    assert result.suggested_command == "matlab -batch \"assertSuccess(runtests('WrapperTest.m', 'ProcedureName', 'testWrapper'))\""
    assert pickle.loads(pickle.dumps(result)) == result


def test_matlab_command_formatter_filters_runnable_with_zero_disk_reads_and_formats_multi_suite() -> None:
    formatter = MatlabTestCommandFormatter()
    assert _to_posix_rel_path(".hidden/mod.py") == ".hidden/mod.py"
    assert _to_posix_rel_path("./pkg/mod.py") == "pkg/mod.py"

    # Non-runnable abstract base produces no command, while concrete subclass does (without any files on disk)
    assert (
        formatter.format_suggested_command(
            [
                ImpactedTestTarget(
                    relative_path="AbstractBaseTest.m",
                    test_symbol="AbstractBaseTest/testShared",
                    test_kind="unittest_method",
                    distance=1,
                    call_chain=(),
                    runnable=False,
                )
            ]
        )
        is None
    )

    cmd_with_abstract_and_concrete = formatter.format_suggested_command(
        [
            ImpactedTestTarget(
                relative_path="AbstractBaseTest.m",
                test_symbol="AbstractBaseTest/testShared",
                test_kind="unittest_method",
                distance=1,
                call_chain=(),
                runnable=False,
            ),
            ImpactedTestTarget(
                relative_path="ConcreteChildTest.m",
                test_symbol="ConcreteChildTest",
                test_kind="unittest_class",
                distance=2,
                call_chain=(),
                runnable=True,
            ),
        ]
    )
    assert cmd_with_abstract_and_concrete == "matlab -batch \"assertSuccess(runtests('ConcreteChildTest.m'))\""

    # Multi-file isolated procedures use per-file TestSuite.fromFile array
    multi_cmd = formatter.format_suggested_command(
        [
            ImpactedTestTarget(
                relative_path="ATest.m",
                test_symbol="ATest/testA",
                test_kind="unittest_method",
                distance=1,
                call_chain=(),
            ),
            ImpactedTestTarget(
                relative_path="@FolderTest/FolderTest.m",
                test_symbol="FolderTest/testProto",
                test_kind="unittest_method",
                distance=1,
                call_chain=(),
            ),
        ]
    )
    assert multi_cmd is not None
    assert "assertSuccess(runtests([" in multi_cmd
    assert "matlab.unittest.TestSuite.fromFile('ATest.m', 'ProcedureName', 'testA')" in multi_cmd
    assert "matlab.unittest.TestSuite.fromFile('@FolderTest/FolderTest.m', 'ProcedureName', 'testProto')" in multi_cmd

    # Whole-suite runnable target subsumes individual procedure in the same file
    subsumed = formatter.format_suggested_command(
        [
            ImpactedTestTarget(
                relative_path="ATest.m",
                test_symbol="ATest/testA",
                test_kind="unittest_method",
                distance=1,
                call_chain=(),
            ),
            ImpactedTestTarget(
                relative_path="ATest.m",
                test_symbol="ATest",
                test_kind="unittest_class",
                distance=2,
                call_chain=(),
            ),
        ]
    )
    assert subsumed == "matlab -batch \"assertSuccess(runtests('ATest.m'))\""

    # Unsafe shell characters return None
    assert (
        formatter.format_suggested_command(
            [
                ImpactedTestTarget(
                    relative_path='bad"$(whoami)Test.m',
                    test_symbol=None,
                    test_kind="test_file",
                    distance=1,
                    call_chain=(),
                )
            ]
        )
        is None
    )


def test_objective_c_test_selection_uses_the_generic_backend(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "BillingTests.m").write_text(
        "#import <XCTest/XCTest.h>\n@interface BillingTests : XCTestCase\n@end\n"
        "@implementation BillingTests\n- (void)testInvoice {}\n@end\n",
        encoding="utf-8",
    )
    project = _make_project(tmp_path, [LanguageServerId.CPP])
    retriever, _ls = _attach_mock_ls(project, monkeypatch, supported_suffixes=(".m",), supports_impl=False)
    suite = _make_symbol(tmp_path, "BillingTests.m", "BillingTests", SymbolKind.Class, line=1, col=11)
    monkeypatch.setattr(
        retriever, "get_symbol_overview_with_status", lambda rel, depth: LanguageServerSymbolQueryResult(symbols=[suite], scope_kind="file")
    )

    result = TestImpactAnalyzer(project, retriever).analyze(relative_paths=["BillingTests.m"])
    assert [target.relative_path for target in result.impacted_tests] == ["BillingTests.m"]
    assert result.suggested_command is None


def test_mixed_command_covers_every_runnable_test_group(tmp_path: Path) -> None:
    matlab = ImpactedTestTarget(
        relative_path="InvoiceTest.m", test_symbol="InvoiceTest", test_kind="unittest_class", distance=0, call_chain=("InvoiceTest",)
    )
    script = ImpactedTestTarget(
        relative_path="billing.test.ts", test_symbol=None, test_kind="test_file", distance=0, call_chain=("billing",)
    )
    registry = TestClassifierRegistry()

    # a single command must cover both the MATLAB and TypeScript tests
    assert registry.format_suggested_command([matlab, script], str(tmp_path), authoritative_paths={matlab.relative_path}) is None
    (tmp_path / "package.json").write_text('{"scripts": {"test": "vitest"}}', encoding="utf-8")
    assert registry.format_suggested_command([matlab, script], str(tmp_path), authoritative_paths={matlab.relative_path}) == (
        "matlab -batch \"assertSuccess(runtests('InvoiceTest.m'))\" && npx vitest run billing.test.ts"
    )


def test_mixed_language_coalescing_shared_budget_and_zero_remaining_short_circuit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "a.m").write_text("function a()\nend\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("def b(): pass\n", encoding="utf-8")
    (tmp_path / "c.m").write_text("function c()\nend\n", encoding="utf-8")
    (tmp_path / "ATest.m").write_text("classdef ATest < matlab.unittest.TestCase\nend\n", encoding="utf-8")

    ent_a = _make_nav_entity(tmp_path, "e0", "a.m", "a")
    ent_c = _make_nav_entity(tmp_path, "e1", "c.m", "c")
    ent_suite = _make_nav_entity(tmp_path, "e2", "ATest.m", "ATest", symbol_kind=SymbolKind.Class)

    matlab_provider = MagicMock(spec=AuthoritativeTestImpact)
    matlab_provider.resolve_test_impact.return_value = AuthoritativeTestImpactResult(
        outcome="analyzed",
        seed_results=(
            AuthoritativeTestImpactSeedResult(seed_index=0, roots=(ent_a,)),
            AuthoritativeTestImpactSeedResult(seed_index=1, roots=(ent_c,)),
        ),
        selections=(
            AuthoritativeTestImpactSelection(
                suite=ent_suite,
                kind="unittest_class",
                runnable=True,
                chain=(ent_a, ent_suite),
            ),
        ),
        visited_symbol_count=3,
        analyzed_non_test_count=2,
    )

    matlab_ls = MagicMock(spec=SolidLanguageServer)
    matlab_ls.repository_root_path = str(tmp_path)
    matlab_ls.get_authoritative_navigation.return_value = MagicMock()
    matlab_ls.get_authoritative_test_impact.return_value = matlab_provider

    py_ls = MagicMock(spec=SolidLanguageServer)
    py_ls.repository_root_path = str(tmp_path)
    py_ls.get_authoritative_navigation.return_value = None
    py_ls.get_authoritative_test_impact.return_value = None
    py_ls.supports_implementation_request_for_server.return_value = False
    py_ls.supports_type_hierarchy_request_for_server.return_value = False
    py_ls.supports_call_hierarchy.return_value = False

    project = _make_project(tmp_path, [LanguageServerId.MATLAB, LanguageServerId.PYTHON])
    ls_manager = MagicMock()
    ls_manager.get_language_server.side_effect = lambda rel: matlab_ls if rel.endswith(".m") else py_ls
    monkeypatch.setattr(project, "language_server_manager", ls_manager)
    retriever = LanguageServerSymbolRetriever(project)
    monkeypatch.setattr(retriever, "can_analyze_file", lambda rel: rel.endswith((".m", ".py")))
    overview_spy = MagicMock(side_effect=AssertionError("Python group must be short-circuited when shared budget hits 0"))
    monkeypatch.setattr(retriever, "get_symbol_overview_with_status", overview_spy)

    # Non-contiguous MATLAB seeds ["a.m", "b.py", "c.m"] coalesce into ONE MATLAB RPC at index 0,
    # consume all max_nodes=3, and short-circuit b.py with max_nodes_reached without invoking Python overview!
    res = TestImpactAnalyzer(project, retriever).analyze(relative_paths=["a.m", "b.py", "c.m"], max_nodes=3)

    assert matlab_provider.resolve_test_impact.call_count == 1
    called_seeds = matlab_provider.resolve_test_impact.call_args.args[0]
    assert called_seeds == [
        TestImpactSeedSpec(relative_path="a.m"),
        TestImpactSeedSpec(relative_path="c.m"),
    ]
    assert matlab_provider.resolve_test_impact.call_args.kwargs["max_nodes"] == 3
    assert overview_spy.call_count == 0
    assert res.status == "partial"
    assert any(g.kind == "max_nodes_reached" and g.relative_path == "b.py" for g in res.frontier_gaps)
    assert len(res.impacted_tests) == 1
    assert res.impacted_tests[0].relative_path == "ATest.m"


def test_mlx_mlapp_interception_unsupported_parity_and_renderer_runnable_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "live.mlx").write_text("binary", encoding="utf-8")
    (tmp_path / "app.mlapp").write_text("binary", encoding="utf-8")
    (tmp_path / "helper.m").write_text("function helper()\nend\n", encoding="utf-8")
    (tmp_path / "HelperTest.m").write_text("classdef HelperTest < matlab.unittest.TestCase\nend\n", encoding="utf-8")

    ent_helper = _make_nav_entity(tmp_path, "e0", "helper.m", "helper")
    ent_suite = _make_nav_entity(tmp_path, "e1", "HelperTest.m", "HelperTest", symbol_kind=SymbolKind.Class)

    provider = MagicMock(spec=AuthoritativeTestImpact)
    provider.resolve_test_impact.return_value = AuthoritativeTestImpactResult(
        outcome="analyzed",
        seed_results=(AuthoritativeTestImpactSeedResult(seed_index=0, roots=(ent_helper,)),),
        selections=(
            AuthoritativeTestImpactSelection(
                suite=ent_suite,
                kind="unittest_class",
                runnable=True,
                chain=(ent_helper, ent_suite),
            ),
        ),
        visited_symbol_count=2,
        analyzed_non_test_count=1,
    )

    project = _make_project(tmp_path, [LanguageServerId.MATLAB])
    retriever, _ls = _attach_mock_ls(
        project,
        monkeypatch,
        supported_suffixes=(".m", ".mlx", ".mlapp"),
        authoritative=True,
        test_impact_provider=provider,
    )
    analyzer = TestImpactAnalyzer(project, retriever)

    # 1. Sole .mlx / .mlapp seeds -> status="unsupported" with ZERO provider RPCs
    only_mlx = analyzer.analyze(relative_paths=["live.mlx", "app.mlapp"])
    assert only_mlx.status == "unsupported"
    assert provider.resolve_test_impact.call_count == 0
    assert {g.relative_path for g in only_mlx.frontier_gaps if g.kind == "unsupported_symbol"} == {"live.mlx", "app.mlapp"}

    # 2. Mixed .mlx + .m -> .m still analyzed, overall status="partial"
    mixed = analyzer.analyze(relative_paths=["live.mlx", "helper.m"])
    assert provider.resolve_test_impact.call_count == 1
    assert mixed.status == "partial"
    assert len(mixed.impacted_tests) == 1
    assert any(g.kind == "unsupported_symbol" and g.relative_path == "live.mlx" for g in mixed.frontier_gaps)

    # 3. Sole analyzedNonTestCount=0 with unsupported_symbol gap -> status="unsupported" (Q2 parity)
    provider.resolve_test_impact.return_value = AuthoritativeTestImpactResult(
        outcome="analyzed",
        seed_results=(AuthoritativeTestImpactSeedResult(seed_index=0, roots=(ent_helper,)),),
        selections=(),
        visited_symbol_count=1,
        analyzed_non_test_count=0,
        gaps=(
            AuthoritativeTestImpactGap(
                stage="references",
                code="unsupported_symbol",
                reason="Dynamic receiver lookup is unsupported.",
                entity=ent_helper,
                relative_path="helper.m",
            ),
        ),
    )
    unsup_sym = analyzer.analyze(relative_paths=["helper.m"])
    assert unsup_sym.status == "unsupported"
    assert unsup_sym.unsupported_reason == "Dynamic receiver lookup is unsupported."

    # 3b. Mixed live.mlx (unsupported_symbol) + helper.m stopped at max_depth=0 (max_depth_reached,
    #     analyzed_non_test_count=0) MUST stay status="partial", never collapse to status="unsupported"!
    provider.resolve_test_impact.return_value = AuthoritativeTestImpactResult(
        outcome="analyzed",
        seed_results=(AuthoritativeTestImpactSeedResult(seed_index=0, roots=(ent_helper,)),),
        selections=(),
        visited_symbol_count=1,
        analyzed_non_test_count=0,
        gaps=(
            AuthoritativeTestImpactGap(
                stage="budget",
                code="max_depth_reached",
                reason="Stopped reverse traversal at maxDepth=0.",
                entity=ent_helper,
                relative_path="helper.m",
            ),
        ),
    )
    mixed_depth_zero = analyzer.analyze(relative_paths=["live.mlx", "helper.m"], max_depth=0)
    assert mixed_depth_zero.status == "partial"
    assert {g.kind for g in mixed_depth_zero.frontier_gaps} == {"unsupported_symbol", "max_depth_reached"}

    # 4. Renderer emits "runnable": False sparsely and filters Body 3 impacted_test_files to runnable targets
    res_mixed_runnable = ImpactedTestsResult(
        status="complete",
        seed_symbols=("Base.m::Base",),
        impacted_tests=(
            ImpactedTestTarget(
                relative_path="AbstractBaseTest.m",
                test_symbol="AbstractBaseTest/testShared",
                test_kind="unittest_method",
                distance=1,
                call_chain=("Base.m::Base", "AbstractBaseTest.m::AbstractBaseTest/testShared"),
                runnable=False,
            ),
            ImpactedTestTarget(
                relative_path="ConcreteTest.m",
                test_symbol="ConcreteTest",
                test_kind="unittest_class",
                distance=2,
                call_chain=("Base.m::Base", "AbstractBaseTest.m::AbstractBaseTest/testShared", "ConcreteTest.m::ConcreteTest"),
                runnable=True,
            ),
        ),
        frontier_gaps=(),
        visited_symbol_count=3,
        suggested_command="matlab -batch \"assertSuccess(runtests('ConcreteTest.m'))\"",
    )
    fake_agent = SimpleNamespace(serena_config=SimpleNamespace(default_max_tool_answer_chars=20000))
    renderer = LspImpactedTestsRenderer(fake_agent, -1)
    obj = LspImpactedTests(res_mixed_runnable, renderer)
    bodies = list(renderer._bodies(obj))
    body1 = json.loads(bodies[0])
    assert body1["impacted_tests"][0]["runnable"] is False
    assert "runnable" not in body1["impacted_tests"][1]
    body3 = json.loads(bodies[2])
    assert body3["impacted_test_files"] == ["ConcreteTest.m"]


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

    result = TestImpactAnalyzer(project, retriever).analyze(relative_paths=["core.py"], name_paths=["calc"])
    assert result.status == "partial"
    assert any(g.kind == "best_effort_backend" for g in result.frontier_gaps)
    with pytest.raises(IncompleteCoverageError):
        IncompleteCoverageError.check("find_impacted_tests", result.status)
    assert len(result.impacted_tests) == 1
    assert result.impacted_tests[0].test_symbol == "TestCalc/test_basic"
    assert result.impacted_tests[0].test_kind == "unittest_method"
    assert result.suggested_command == "pytest test_core.py::TestCalc::test_basic"


def test_pytest_selection_matches_test_prefix_and_nested_classes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = "test_billing.py"
    (tmp_path / path).write_text(
        "def testInvoice(): pass\n"
        "class TestBilling:\n"
        "    def testPayment(self): pass\n"
        "    class TestRefunds:\n"
        "        def test_partial(self): pass\n"
        "        def setup_method(self): pass\n",
        encoding="utf-8",
    )
    project = _make_project(tmp_path, [LanguageServerId.PYTHON])
    retriever, _ls = _attach_mock_ls(project, monkeypatch, supported_suffixes=(".py",), supports_impl=False)
    symbols = [
        _make_symbol(tmp_path, path, "testInvoice", SymbolKind.Function, line=0, col=4),
        _make_symbol(tmp_path, path, "testPayment", SymbolKind.Method, line=2, col=8, name_path="TestBilling/testPayment"),
        _make_symbol(tmp_path, path, "test_partial", SymbolKind.Method, line=4, col=12, name_path="TestBilling/TestRefunds/test_partial"),
    ]
    nested = "TestBilling/TestRefunds"
    declarations = [
        *symbols,
        _make_symbol(tmp_path, path, "TestRefunds", SymbolKind.Class, line=3, col=10, name_path=nested),
        _make_symbol(tmp_path, path, "setup_method", SymbolKind.Method, line=5, col=12, name_path=f"{nested}/setup_method"),
    ]
    monkeypatch.setattr(
        retriever,
        "find_with_status",
        lambda pattern, **kw: LanguageServerSymbolQueryResult(
            symbols=[s for s in declarations if s.get_name_path() == pattern], scope_kind="file"
        ),
    )
    analyzer = TestImpactAnalyzer(project, retriever)
    result = analyzer.analyze(relative_paths=[path], name_paths=[s.get_name_path() for s in symbols], max_depth=0)
    assert result.suggested_command == (
        "pytest test_billing.py::TestBilling::TestRefunds::test_partial test_billing.py::TestBilling::testPayment test_billing.py::testInvoice"
    )

    # a nested fixture applies to its own class
    setup = analyzer.analyze(relative_paths=[path], name_paths=[f"{nested}/setup_method"], max_depth=0)
    assert setup.suggested_command == "pytest test_billing.py::TestBilling::TestRefunds"
    assert [gap.symbol for gap in setup.frontier_gaps if gap.kind == "max_depth_reached"] == [f"{path}::{nested}"]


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

    node_capped = analyzer.analyze(relative_paths=["a.py"], max_nodes=1)
    assert node_capped.status == "partial"
    assert any(g.kind == "max_nodes_reached" for g in node_capped.frontier_gaps)

    with pytest.raises(ValueError, match="ignored"):
        analyzer.analyze(relative_paths=["ignored.py"])
    with pytest.raises(ValueError, match="list/sequence"):
        analyzer.analyze(relative_paths="a.py")
    with pytest.raises(ValueError, match="max_depth"):
        analyzer.analyze(relative_paths=["a.py"], max_depth=True)
    with pytest.raises(ValueError, match="max_nodes"):
        analyzer.analyze(relative_paths=["a.py"], max_nodes=False)
    with pytest.raises(ValueError, match="non-empty"):
        analyzer.analyze(relative_paths=["a.py"], name_paths=[])
    (tmp_path / "notes.txt").write_text("hello", encoding="utf-8")
    with pytest.raises(ValueError, match="No configured language server"):
        analyzer.analyze(relative_paths=["notes.txt"])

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

    unsup_res = ImpactedTestsResult(
        status="unsupported",
        seed_symbols=(),
        impacted_tests=(),
        frontier_gaps=(TestImpactGap(kind="unsupported_symbol", symbol="x", relative_path="a.py", reason="detail " * 80),),
        visited_symbol_count=0,
        suggested_command=None,
        unsupported_reason="All seeds unsupported",
    )
    rendered_unsup = LspImpactedTests(unsup_res, LspImpactedTestsRenderer(fake_agent, 350)).represent()
    assert "All seeds unsupported" in rendered_unsup


def test_from_git_diff_discovers_modified_tracked_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    subprocess.run(["git", "-C", str(tmp_path), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.email", "test@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.name", "Test User"], check=True, capture_output=True)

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

    ent_work = _make_nav_entity(pkg, "e0", "work.m", "work")
    ent_test = _make_nav_entity(pkg, "e1", "WorkTest.m", "testWork", name_path="WorkTest/testWork", symbol_kind=SymbolKind.Method)
    ent_suite = _make_nav_entity(pkg, "e2", "WorkTest.m", "WorkTest", symbol_kind=SymbolKind.Class)
    provider = MagicMock(spec=AuthoritativeTestImpact)
    provider.resolve_test_impact.return_value = AuthoritativeTestImpactResult(
        outcome="analyzed",
        seed_results=(AuthoritativeTestImpactSeedResult(seed_index=0, roots=(ent_work,)),),
        selections=(
            AuthoritativeTestImpactSelection(
                suite=ent_suite,
                kind="unittest_method",
                procedure="testWork",
                runnable=True,
                chain=(ent_work, ent_test),
            ),
        ),
        visited_symbol_count=2,
        analyzed_non_test_count=1,
    )

    project = _make_project(pkg, [LanguageServerId.MATLAB])
    retriever, _ls = _attach_mock_ls(
        project,
        monkeypatch,
        supported_suffixes=(".m",),
        authoritative=True,
        test_impact_provider=provider,
    )

    # Clean repo -> complete and empty without calling provider
    empty_res = TestImpactAnalyzer(project, retriever).analyze(from_git_diff=True)
    assert empty_res.status == "complete"
    assert empty_res.impacted_tests == ()
    assert provider.resolve_test_impact.call_count == 0

    # Clean tracked code-only edit -> status="complete" with 0 untraceable gaps
    (pkg / "work.m").write_text("function y = work()\n    y = 2;\nend\n", encoding="utf-8")
    clean_res = TestImpactAnalyzer(project, retriever).analyze(from_git_diff=True)
    assert clean_res.status == "complete"
    assert clean_res.frontier_gaps == ()
    assert clean_res.seed_symbols == ("work.m::work",)
    assert len(clean_res.impacted_tests) == 1
    assert clean_res.impacted_tests[0].relative_path == "WorkTest.m"

    # Non-code edit + untracked file emit untraceable_git_change gaps and force status="partial"
    (pkg / "README.md").write_text("# updated\n", encoding="utf-8")
    (pkg / "untracked.m").write_text("function x()\nend\n", encoding="utf-8")
    mixed_res = TestImpactAnalyzer(project, retriever).analyze(from_git_diff=True)
    assert mixed_res.status == "partial"
    untraceable_paths = {g.relative_path for g in mixed_res.frontier_gaps if g.kind == "untraceable_git_change"}
    assert "README.md" in untraceable_paths
    assert "untracked.m" in untraceable_paths


def test_phase2_and_phase3_tools_are_default_enabled() -> None:
    from serena.analytics import ReplFacadeMethodUsageStats
    from serena.repl.api.lsp_api import LspApi
    from serena.repl.facade import ApiScope, Facade
    from serena.tools import (
        ApplyCodeActionTool,
        FindTypeHierarchyTool,
        FormatFileTool,
        GetCodeActionsTool,
        ToolRegistry,
    )

    registry = ToolRegistry()
    default_tools = set(registry.get_tool_classes_default_enabled())
    optional_tools = set(registry.get_tool_classes_optional())
    lsp_facade = Facade.from_api(LspApi(MagicMock()), ApiScope(), stats=ReplFacadeMethodUsageStats())
    enabled_repl_methods = {m.info.name for m in lsp_facade.get_methods() if m.enabled}

    for tool_cls, expected_name in (
        (FindTypeHierarchyTool, "find_type_hierarchy"),
        (FormatFileTool, "format_file"),
        (GetCodeActionsTool, "get_code_actions"),
        (ApplyCodeActionTool, "apply_code_action"),
        (FindImpactedTestsTool, "find_impacted_tests"),
    ):
        assert tool_cls.get_name_from_cls() == expected_name
        assert not issubclass(tool_cls, ToolMarkerOptional)
        assert tool_cls in default_tools
        assert tool_cls not in optional_tools
        assert expected_name in enabled_repl_methods


def test_rust_inline_cfg_test_and_integration_helper_handling(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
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

    sym_prod = _make_symbol(tmp_path, "src/lib.rs", "add", SymbolKind.Function, line=0, col=7)
    assert clf.classify_symbol(sym_prod, "src/lib.rs", str(tmp_path), retriever, cache) is None

    sym_common = _make_symbol(tmp_path, "tests/common/mod.rs", "setup", SymbolKind.Function, line=0, col=7)
    assert clf.classify_symbol(sym_common, "tests/common/mod.rs", str(tmp_path), retriever, cache) is None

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


def test_authoritative_partial_and_omitted_evidence_never_collapse_to_unsupported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "broken.m").write_text("function broken(\n", encoding="utf-8")
    (tmp_path / "worker.m").write_text(
        "classdef worker\n    methods\n        function compute(obj)\n        end\n    end\nend\n", encoding="utf-8"
    )
    ent_compute = _make_nav_entity(tmp_path, "e0", "worker.m", "compute", name_path="worker/compute", symbol_kind=SymbolKind.Method)

    project = _make_project(tmp_path, [LanguageServerId.MATLAB])
    provider = MagicMock(spec=AuthoritativeTestImpact)
    retriever, _ls = _attach_mock_ls(
        project,
        monkeypatch,
        supported_suffixes=(".m",),
        authoritative=True,
        test_impact_provider=provider,
    )
    analyzer = TestImpactAnalyzer(project, retriever)

    # 1. Workspace indexing timeout with empty seed_results -> status="partial", never "unsupported"
    provider.resolve_test_impact.return_value = AuthoritativeTestImpactResult(
        outcome="analyzed",
        seed_results=(AuthoritativeTestImpactSeedResult(seed_index=0, roots=()),),
        selections=(),
        visited_symbol_count=0,
        analyzed_non_test_count=0,
        limitations=("indexing_timeout",),
    )
    timeout_res = analyzer.analyze(relative_paths=["broken.m"])
    assert timeout_res.status == "partial"
    assert timeout_res.unsupported_reason is None
    assert any("timed out" in g.reason for g in timeout_res.frontier_gaps)

    # 2. Failed seed parse with empty seed_results -> status="partial", never "unsupported"
    provider.resolve_test_impact.return_value = AuthoritativeTestImpactResult(
        outcome="analyzed",
        seed_results=(AuthoritativeTestImpactSeedResult(seed_index=0, roots=()),),
        selections=(),
        visited_symbol_count=0,
        analyzed_non_test_count=0,
        gaps=(AuthoritativeTestImpactGap(stage="seed", code="seed_failed", reason="Parse error.", seed_index=0, relative_path="broken.m"),),
    )
    failed_seed_res = analyzer.analyze(relative_paths=["broken.m"])
    assert failed_seed_res.status == "partial"
    assert failed_seed_res.unsupported_reason is None

    # 3. Omitted seed roots with empty admitted seed_results -> status="partial", never "unsupported"
    provider.resolve_test_impact.return_value = AuthoritativeTestImpactResult(
        outcome="analyzed",
        seed_results=(AuthoritativeTestImpactSeedResult(seed_index=0, roots=()),),
        selections=(),
        visited_symbol_count=1,
        analyzed_non_test_count=0,
        omitted_roots_count=1,
    )
    omitted_root_res = analyzer.analyze(relative_paths=["broken.m"])
    assert omitted_root_res.status == "partial"
    assert omitted_root_res.unsupported_reason is None

    # 4. Omitted selection alongside analyzed_non_test_count=0 + unsupported_symbol -> status="partial", never "unsupported"
    provider.resolve_test_impact.return_value = AuthoritativeTestImpactResult(
        outcome="analyzed",
        seed_results=(AuthoritativeTestImpactSeedResult(seed_index=0, roots=(ent_compute,)),),
        selections=(),
        visited_symbol_count=2,
        analyzed_non_test_count=0,
        gaps=(
            AuthoritativeTestImpactGap(
                stage="references",
                code="unsupported_symbol",
                reason="Instance method references unsupported.",
                entity=ent_compute,
                relative_path="worker.m",
            ),
        ),
        omitted_selections_count=1,
    )
    omitted_sel_res = analyzer.analyze(relative_paths=["worker.m"], name_paths=["worker/compute"])
    assert omitted_sel_res.status == "partial"
    assert omitted_sel_res.unsupported_reason is None

    # 5. Unrelated skipped workspace file alongside sole unsupported instance method still reports status="unsupported"
    provider.resolve_test_impact.return_value = AuthoritativeTestImpactResult(
        outcome="analyzed",
        seed_results=(AuthoritativeTestImpactSeedResult(seed_index=0, roots=(ent_compute,)),),
        selections=(),
        visited_symbol_count=1,
        analyzed_non_test_count=0,
        gaps=(
            AuthoritativeTestImpactGap(
                stage="references",
                code="unsupported_symbol",
                reason="Instance method references unsupported.",
                entity=ent_compute,
                relative_path="worker.m",
            ),
        ),
        skipped_files=("huge.m",),
    )
    unrelated_skip_res = analyzer.analyze(relative_paths=["worker.m"], name_paths=["worker/compute"])
    assert unrelated_skip_res.status == "unsupported"
    assert unrelated_skip_res.unsupported_reason == "Instance method references unsupported."


def test_generic_seed_cap_reports_all_skipped_seeds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("s0.py", "s1.py", "s2.py"):
        (tmp_path / name).write_text(f"def {name[:-3]}():\n    return 1\n", encoding="utf-8")

    project = _make_project(tmp_path, [LanguageServerId.PYTHON])
    retriever, _ls = _attach_mock_ls(project, monkeypatch, supported_suffixes=(".py",))
    syms = {name: _make_symbol(tmp_path, name, name[:-3], SymbolKind.Function, line=0, col=4) for name in ("s0.py", "s1.py", "s2.py")}
    monkeypatch.setattr(
        retriever,
        "get_symbol_overview_with_status",
        MagicMock(side_effect=lambda rel, depth=2: LanguageServerSymbolQueryResult(symbols=[syms[rel]], coverage=ReferenceCoverage())),
    )
    monkeypatch.setattr(
        retriever,
        "find_referencing_symbols_with_status_by_location",
        MagicMock(return_value=ReferencingLanguageServerSymbolsResult(references=[], coverage=ReferenceCoverage())),
    )

    res = TestImpactAnalyzer(project, retriever).analyze(relative_paths=["s0.py", "s1.py", "s2.py", "s0.py"], max_nodes=1)
    assert res.status == "partial"
    capped_paths = {g.relative_path for g in res.frontier_gaps if g.kind == "max_nodes_reached"}
    assert capped_paths == {"s1.py", "s2.py"}


@pytest.mark.parametrize(
    "unsafe_matlab_path",
    [
        'tests/a"b.m',
        "tests/$(whoami).m",
        "tests/`id`.m",
        "tests/%OS%.m",
        "tests/!VAR!.m",
        "tests/line1\nline2.m",
    ],
)
def test_matlab_command_formatter_refuses_shell_metacharacters(unsafe_matlab_path: str) -> None:
    """MATLAB -batch suggested commands return None rather than emitting shell-interpolated paths."""
    matlab_target = ImpactedTestTarget(
        relative_path=unsafe_matlab_path,
        test_symbol="TestFoo/testBar",
        test_kind="unittest_method",
        distance=1,
        call_chain=("a", "b"),
    )
    assert MatlabTestCommandFormatter().format_suggested_command([matlab_target]) is None


def test_python_command_formatter_refuses_unsafe_shell_args(tmp_path: Path) -> None:
    """Pytest suggested commands reject control chars on all platforms and Windows shell metacharacters on nt."""
    import os

    from serena.test_impact import PythonTestClassifier

    classifier = PythonTestClassifier()
    ctrl_target = ImpactedTestTarget(
        relative_path="tests/line1\nline2.py",
        test_symbol="test_foo",
        test_kind="function_test",
        distance=1,
        call_chain=("a", "b"),
    )
    assert classifier.format_suggested_command([ctrl_target], str(tmp_path)) is None

    if os.name == "nt":
        for bad_path in ("tests/a & calc.py", "tests/a;rm.py", "tests/%OS%.py", "tests/$(id).py"):
            win_target = ImpactedTestTarget(
                relative_path=bad_path,
                test_symbol="test_foo",
                test_kind="function_test",
                distance=1,
                call_chain=("a", "b"),
            )
            assert classifier.format_suggested_command([win_target], str(tmp_path)) is None
