"""Paired cross-repository MATLAB test-impact contract tests over real framed JSON-RPC stdio."""

from __future__ import annotations

import json
import pathlib
import subprocess
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from serena.config.serena_config import ProjectConfig, SerenaConfig
from serena.project import Project
from serena.repl.api.lsp_api import IncompleteCoverageError, LspImpactedTests, LspImpactedTestsRenderer
from serena.symbol import LanguageServerSymbolRetriever
from serena.test_impact import TestImpactAnalyzer
from solidlsp.language_servers.matlab_language_server import MATLAB_ANALYSIS_PROTOCOL_VERSION, MatlabLanguageServer
from solidlsp.ls_config import LanguageServerId
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.ls_utils import PathUtils
from solidlsp.lsp_protocol_handler.lsp_types import ErrorCodes, LSPErrorCodes
from solidlsp.lsp_protocol_handler.server import LSPError
from test.solidlsp.matlab.contract_fixtures import MatlabContractFixture
from test.solidlsp.matlab.contract_stdio import PairedMatlabServer, resolve_paired_stdio_server


def _resolve_server_repo_and_harness() -> tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
    paired = resolve_paired_stdio_server("navigation")
    return paired.repo, paired.entrypoint, paired.package_json


def _launch_paired_server(
    scenario_dir: pathlib.Path,
    *,
    repo_root: pathlib.Path,
    fixture_payload: dict[str, Any],
    stdio_harness: pathlib.Path,
    server_package_json: pathlib.Path,
    index_workspace: bool = True,
    ignored_paths: list[str] | None = None,
) -> tuple[MatlabLanguageServer, pathlib.Path]:
    paired = PairedMatlabServer(
        harness="navigation",
        repo=server_package_json.parent,
        package_json=server_package_json,
        entrypoint=stdio_harness,
    )
    launcher = paired.write_launcher(scenario_dir, fixture_payload)
    ls = launcher.create_language_server(
        repo_root,
        index_workspace=index_workspace,
        ignored_paths=ignored_paths,
        additional_workspace_folders=[
            PathUtils.uri_to_path(uri) for uri in fixture_payload.get("workspaceFolderUris", []) if uri != repo_root.as_uri()
        ],
    )
    return ls, launcher.stats_path


def _make_analyzer(
    repo_root: pathlib.Path,
    ls: MatlabLanguageServer,
    *,
    ignored_paths: list[str] | None = None,
) -> TestImpactAnalyzer:
    project = Project(
        project_root=str(repo_root),
        project_config=ProjectConfig(
            project_name="paired_impact",
            language_servers=[LanguageServerId.MATLAB],
            ignored_paths=ignored_paths or [],
            read_only=False,
            ignore_all_files_in_gitignore=False,
        ),
        serena_config=SerenaConfig(gui_log_window=False, web_dashboard=False),
    )
    ls_manager = MagicMock()
    ls_manager.get_language_server.return_value = ls
    project.language_server_manager = ls_manager
    retriever = LanguageServerSymbolRetriever(project)
    retriever.can_analyze_file = lambda rel: str(rel).lower().endswith((".m", ".mlx", ".mlapp"))  # type: ignore[method-assign]
    return TestImpactAnalyzer(project, retriever)


def _write_file(repo_root: pathlib.Path, rel_path: str, source: str) -> pathlib.Path:
    target = repo_root / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(source.encode("utf-8"))
    return target


def _read_stats(stats_path: pathlib.Path) -> dict[str, Any]:
    return json.loads(stats_path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("variant", ["billing.TestCase", "billing.Record"])
def test_runtime_matlab_test_impact_invoice_and_control(tmp_path: pathlib.Path, variant: str) -> None:
    """
    Paired Invoice vs. control contract:
    Both `classdef Invoice < billing.TestCase` and `classdef Invoice < billing.Record`
    reach `InvoiceTest.m::InvoiceTest/testInvoice` at distance 1 via 1 RPC (both named and whole-file),
    with closed seed files remaining closed (`didOpenUris == []`).
    """
    server_repo, stdio_harness, server_package_json = _resolve_server_repo_and_harness()
    impact_fixtures = MatlabContractFixture.NAVIGATION.load(server_repo)["fixtures"]["test_impact"]
    inv = impact_fixtures["invoice"]
    ext_meta = impact_fixtures["externalMetadata"]

    scenario_dir = tmp_path / f"invoice_{variant.replace('.', '_')}"
    repo_root = scenario_dir / "repo"
    repo_root.mkdir(parents=True)

    is_tc = variant == "billing.TestCase"
    base_spec = inv["billingTestCase"] if is_tc else inv["billingRecord"]
    invoice_spec = inv["invoiceTestCase"] if is_tc else inv["invoiceRecord"]
    test_spec = inv["invoiceTest"]

    base_file = _write_file(repo_root, base_spec["relativePath"], base_spec["source"])
    invoice_file = _write_file(repo_root, invoice_spec["relativePath"], invoice_spec["source"])
    test_file = _write_file(repo_root, test_spec["relativePath"], test_spec["source"])

    fixture_payload = {
        "workspaceRootUri": repo_root.as_uri(),
        "indexWorkspace": True,
        "externalMetadata": ext_meta,
        "files": [
            {"uri": base_file.as_uri(), "source": base_spec["source"], "pkg": base_spec["pkg"], "lifecycleState": "closed"},
            {"uri": invoice_file.as_uri(), "source": invoice_spec["source"], "lifecycleState": "closed"},
            {"uri": test_file.as_uri(), "source": test_spec["source"], "lifecycleState": "closed"},
        ],
        "pathMap": {
            variant: base_file.as_uri(),
            "Invoice": invoice_file.as_uri(),
            "InvoiceTest": test_file.as_uri(),
        },
    }

    ls, stats_path = _launch_paired_server(
        scenario_dir,
        repo_root=repo_root,
        fixture_payload=fixture_payload,
        stdio_harness=stdio_harness,
        server_package_json=server_package_json,
    )
    try:
        ls.start()
        analyzer = _make_analyzer(repo_root, ls)

        # Named seed
        named = analyzer.analyze(relative_paths=["Invoice.m"], name_paths=["Invoice"])
        assert named.status == "complete", named
        assert named.frontier_gaps == ()
        assert [(t.relative_path, t.test_symbol, t.test_kind, t.distance, t.runnable) for t in named.impacted_tests] == [
            ("InvoiceTest.m", "InvoiceTest/testInvoice", "unittest_method", 1, True)
        ]
        assert named.impacted_tests[0].call_chain == ("Invoice.m::Invoice", "InvoiceTest.m::InvoiceTest/testInvoice")
        assert named.suggested_command == "matlab -batch \"assertSuccess(runtests('InvoiceTest.m', 'ProcedureName', 'testInvoice'))\""

        stats_after_named = _read_stats(stats_path)
        assert stats_after_named["rpcCounts"].get("matlab/resolveTestImpact") == 1
        assert stats_after_named["totalCustomRpcCount"] == 1
        assert stats_after_named["didOpenUris"] == []

        # Whole-file seed produces the identical test target in 1 additional RPC
        whole = analyzer.analyze(relative_paths=["Invoice.m"])
        assert whole.status == "complete", whole
        assert whole.impacted_tests == named.impacted_tests
        assert whole.suggested_command == named.suggested_command
        stats_after_whole = _read_stats(stats_path)
        assert stats_after_whole["rpcCounts"].get("matlab/resolveTestImpact") == 2
        assert stats_after_whole["didOpenUris"] == []
    finally:
        ls.stop()


def test_runtime_matlab_test_impact_two_hop_and_git_diff(tmp_path: pathlib.Path) -> None:
    """Two-hop helper -> wrapper -> WrapperTest/testWrapper at distance 2 via direct seed and from_git_diff."""
    server_repo, stdio_harness, server_package_json = _resolve_server_repo_and_harness()
    impact_fixtures = MatlabContractFixture.NAVIGATION.load(server_repo)["fixtures"]["test_impact"]
    two_hop = impact_fixtures["twoHop"]
    ext_meta = impact_fixtures["externalMetadata"]

    scenario_dir = tmp_path / "two_hop_git"
    repo_root = scenario_dir / "repo"
    repo_root.mkdir(parents=True)

    helper_file = _write_file(repo_root, two_hop["helper"]["relativePath"], two_hop["helper"]["source"])
    wrapper_file = _write_file(repo_root, two_hop["wrapper"]["relativePath"], two_hop["wrapper"]["source"])
    test_file = _write_file(repo_root, two_hop["wrapperTest"]["relativePath"], two_hop["wrapperTest"]["source"])

    # Initialize git repo before modifying helper.m
    subprocess.run(["git", "-C", str(repo_root), "init", "-q"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_root), "config", "user.email", "test@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_root), "config", "user.name", "Test User"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_root), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_root), "commit", "-q", "-m", "init"], check=True, capture_output=True)

    edited_helper_src = "function y = helper(x)\n    y = x + 2;\nend\n"
    helper_file.write_bytes(edited_helper_src.encode("utf-8"))

    fixture_payload = {
        "workspaceRootUri": repo_root.as_uri(),
        "indexWorkspace": True,
        "externalMetadata": ext_meta,
        "files": [
            {"uri": helper_file.as_uri(), "source": edited_helper_src, "lifecycleState": "closed"},
            {"uri": wrapper_file.as_uri(), "source": two_hop["wrapper"]["source"], "lifecycleState": "closed"},
            {"uri": test_file.as_uri(), "source": two_hop["wrapperTest"]["source"], "lifecycleState": "closed"},
        ],
        "pathMap": {
            "helper": helper_file.as_uri(),
            "wrapper": wrapper_file.as_uri(),
            "WrapperTest": test_file.as_uri(),
        },
    }

    ls, stats_path = _launch_paired_server(
        scenario_dir,
        repo_root=repo_root,
        fixture_payload=fixture_payload,
        stdio_harness=stdio_harness,
        server_package_json=server_package_json,
    )
    try:
        ls.start()
        analyzer = _make_analyzer(repo_root, ls)

        direct = analyzer.analyze(relative_paths=["helper.m"])
        assert direct.status == "complete", direct
        assert len(direct.impacted_tests) == 1
        t = direct.impacted_tests[0]
        assert (t.relative_path, t.test_symbol, t.test_kind, t.distance) == (
            "WrapperTest.m",
            "WrapperTest/testWrapper",
            "unittest_method",
            2,
        )
        assert t.call_chain == ("helper.m::helper", "wrapper.m::wrapper", "WrapperTest.m::WrapperTest/testWrapper")

        via_git = analyzer.analyze(from_git_diff=True)
        assert via_git.status == "complete", via_git
        assert via_git.impacted_tests == direct.impacted_tests
        assert via_git.suggested_command == direct.suggested_command

        stats = _read_stats(stats_path)
        assert stats["rpcCounts"].get("matlab/resolveTestImpact") == 2
        assert stats["didOpenUris"] == []
    finally:
        ls.stop()


def test_runtime_matlab_test_impact_framework_bases_and_missing_metadata(tmp_path: pathlib.Path) -> None:
    """perftest, uitest, external & workspace intermediate bases select concrete suites; missing metadata emits gap."""
    server_repo, stdio_harness, server_package_json = _resolve_server_repo_and_harness()
    ext_meta = MatlabContractFixture.NAVIGATION.load(server_repo)["fixtures"]["test_impact"]["externalMetadata"]

    scenario_dir = tmp_path / "framework_bases"
    repo_root = scenario_dir / "repo"
    repo_root.mkdir(parents=True)

    perf_src = (
        "classdef PerfSuite < matlab.perftest.TestCase\n    methods (Test)\n        function testPerf(tc)\n        end\n    end\nend\n"
    )
    ui_src = "classdef UiSuite < matlab.uitest.TestCase\n    methods (Test)\n        function testUi(tc)\n        end\n    end\nend\n"
    ext_src = "classdef ExtSuite < external.CustomTestBase\n    methods (Test)\n        function testExt(tc)\n        end\n    end\nend\n"
    ws_base_src = "classdef (Abstract) WsBase < matlab.unittest.TestCase\nend\n"
    ws_child_src = "classdef WsChild < WsBase\n    methods (Test)\n        function testChild(tc)\n        end\n    end\nend\n"

    perf_file = _write_file(repo_root, "PerfSuite.m", perf_src)
    ui_file = _write_file(repo_root, "UiSuite.m", ui_src)
    ext_file = _write_file(repo_root, "ExtSuite.m", ext_src)
    ws_base_file = _write_file(repo_root, "WsBase.m", ws_base_src)
    ws_child_file = _write_file(repo_root, "WsChild.m", ws_child_src)

    base_payload = {
        "workspaceRootUri": repo_root.as_uri(),
        "indexWorkspace": True,
        "files": [
            {"uri": perf_file.as_uri(), "source": perf_src, "lifecycleState": "closed"},
            {"uri": ui_file.as_uri(), "source": ui_src, "lifecycleState": "closed"},
            {"uri": ext_file.as_uri(), "source": ext_src, "lifecycleState": "closed"},
            {"uri": ws_base_file.as_uri(), "source": ws_base_src, "lifecycleState": "closed"},
            {"uri": ws_child_file.as_uri(), "source": ws_child_src, "lifecycleState": "closed"},
        ],
        "pathMap": {
            "PerfSuite": perf_file.as_uri(),
            "UiSuite": ui_file.as_uri(),
            "ExtSuite": ext_file.as_uri(),
            "WsBase": ws_base_file.as_uri(),
            "WsChild": ws_child_file.as_uri(),
        },
    }

    # 1. With external metadata present -> all 4 suites resolve cleanly
    ls_ok, _ = _launch_paired_server(
        scenario_dir / "with_meta",
        repo_root=repo_root,
        fixture_payload={**base_payload, "externalMetadata": ext_meta},
        stdio_harness=stdio_harness,
        server_package_json=server_package_json,
    )
    try:
        ls_ok.start()
        analyzer = _make_analyzer(repo_root, ls_ok)
        res = analyzer.analyze(
            relative_paths=["PerfSuite.m", "UiSuite.m", "ExtSuite.m", "WsChild.m"],
            name_paths=["PerfSuite/testPerf", "UiSuite/testUi", "ExtSuite/testExt", "WsChild/testChild"],
        )
        assert res.status == "complete", res
        assert {(t.relative_path, t.test_symbol, t.runnable) for t in res.impacted_tests} == {
            ("PerfSuite.m", "PerfSuite/testPerf", True),
            ("UiSuite.m", "UiSuite/testUi", True),
            ("ExtSuite.m", "ExtSuite/testExt", True),
            ("WsChild.m", "WsChild/testChild", True),
        }
    finally:
        ls_ok.stop()

    # 2. Without external metadata -> unresolved_superclass -> partial_implementations & fails require_complete
    ls_missing, _ = _launch_paired_server(
        scenario_dir / "no_meta",
        repo_root=repo_root,
        fixture_payload=base_payload,
        stdio_harness=stdio_harness,
        server_package_json=server_package_json,
    )
    try:
        ls_missing.start()
        analyzer = _make_analyzer(repo_root, ls_missing)
        res_missing = analyzer.analyze(relative_paths=["PerfSuite.m"], name_paths=["PerfSuite"])
        assert res_missing.status == "partial", res_missing
        assert any(g.kind == "partial_implementations" for g in res_missing.frontier_gaps), res_missing
        with pytest.raises(IncompleteCoverageError):
            IncompleteCoverageError.check("find_impacted_tests", res_missing.status)
    finally:
        ls_missing.stop()


def test_runtime_matlab_test_impact_parameters_constructor_setup_and_accessors(tmp_path: pathlib.Path) -> None:
    """TestParameterDefinition, parameter properties + get./set. accessors, constructor, and setup select whole suite."""
    server_repo, stdio_harness, server_package_json = _resolve_server_repo_and_harness()
    ext_meta = MatlabContractFixture.NAVIGATION.load(server_repo)["fixtures"]["test_impact"]["externalMetadata"]

    scenario_dir = tmp_path / "params_ctors"
    repo_root = scenario_dir / "repo"
    repo_root.mkdir(parents=True)

    param_src = (
        "classdef ParamTest < matlab.unittest.TestCase\n"
        "    properties (TestParameter)\n"
        "        P = {1, 2}\n"
        "    end\n"
        "    properties\n"
        "        Ordinary = 0\n"
        "    end\n"
        "    methods (Static, TestParameterDefinition)\n"
        "        function [X] = defineParams()\n"
        "            X = {1};\n"
        "        end\n"
        "    end\n"
        "    methods (TestClassSetup)\n"
        "        function setupSuite(tc)\n"
        "        end\n"
        "    end\n"
        "    methods\n"
        "        function obj = ParamTest()\n"
        "        end\n"
        "        function v = get.P(obj)\n"
        "            v = obj.P;\n"
        "        end\n"
        "        function helperMethod(tc)\n"
        "        end\n"
        "    end\n"
        "end\n"
    )
    param_file = _write_file(repo_root, "ParamTest.m", param_src)

    fixture_payload = {
        "workspaceRootUri": repo_root.as_uri(),
        "indexWorkspace": True,
        "externalMetadata": ext_meta,
        "files": [{"uri": param_file.as_uri(), "source": param_src, "lifecycleState": "closed"}],
        "pathMap": {"ParamTest": param_file.as_uri()},
    }
    ls, _ = _launch_paired_server(
        scenario_dir,
        repo_root=repo_root,
        fixture_payload=fixture_payload,
        stdio_harness=stdio_harness,
        server_package_json=server_package_json,
    )
    try:
        ls.start()
        analyzer = _make_analyzer(repo_root, ls)
        for member in ("ParamTest/defineParams", "ParamTest/setupSuite", "ParamTest/P", "ParamTest/get.P", "ParamTest/ParamTest"):
            res = analyzer.analyze(relative_paths=["ParamTest.m"], name_paths=[member])
            assert res.status == "complete", (member, res)
            assert [(t.relative_path, t.test_symbol, t.test_kind, t.runnable) for t in res.impacted_tests] == [
                ("ParamTest.m", "ParamTest", "unittest_class", True)
            ], (member, res)

        # Ordinary helper method does NOT classify as a test entry point
        helper_res = analyzer.analyze(relative_paths=["ParamTest.m"], name_paths=["ParamTest/helperMethod"])
        assert helper_res.impacted_tests == ()
    finally:
        ls.stop()


def test_runtime_matlab_test_impact_folder_nested_abstract_and_dynamic_abstract(tmp_path: pathlib.Path) -> None:
    """@FolderTest/testProto.m nested helper, abstract base runnable=False + concrete subclass, and Abstract=expr gap."""
    server_repo, stdio_harness, server_package_json = _resolve_server_repo_and_harness()
    ext_meta = MatlabContractFixture.NAVIGATION.load(server_repo)["fixtures"]["test_impact"]["externalMetadata"]

    scenario_dir = tmp_path / "folder_abstract"
    repo_root = scenario_dir / "repo"
    repo_root.mkdir(parents=True)

    core_src = "function y = coreOp(x)\n    y = x + 1;\nend\n"
    folder_cls_src = "classdef FolderTest < matlab.unittest.TestCase\n    methods (Test)\n        testProto(tc)\n    end\nend\n"
    folder_proto_src = "function testProto(tc)\n    inner();\n    function inner()\n        coreOp(1);\n    end\nend\n"
    abs_src = "classdef (Abstract) AbsBase < matlab.unittest.TestCase\n    methods (Test)\n        function testShared(tc)\n        end\n    end\nend\n"
    child_src = "classdef ConcreteChild < AbsBase\nend\n"
    dyn_src = "classdef (Abstract = flag) DynAbstract < matlab.unittest.TestCase\n    methods (Test)\n        function testDyn(tc)\n        end\n    end\nend\n"

    core_file = _write_file(repo_root, "coreOp.m", core_src)
    folder_dir = repo_root / "@FolderTest"
    folder_cls_file = _write_file(repo_root, "@FolderTest/FolderTest.m", folder_cls_src)
    folder_proto_file = _write_file(repo_root, "@FolderTest/testProto.m", folder_proto_src)
    abs_file = _write_file(repo_root, "AbsBase.m", abs_src)
    child_file = _write_file(repo_root, "ConcreteChild.m", child_src)
    dyn_file = _write_file(repo_root, "DynAbstract.m", dyn_src)

    fixture_payload = {
        "workspaceRootUri": repo_root.as_uri(),
        "indexWorkspace": True,
        "externalMetadata": ext_meta,
        "files": [
            {"uri": core_file.as_uri(), "source": core_src, "lifecycleState": "closed"},
            {"uri": folder_cls_file.as_uri(), "source": folder_cls_src, "classDefFolder": folder_dir.as_uri(), "lifecycleState": "closed"},
            {
                "uri": folder_proto_file.as_uri(),
                "source": folder_proto_src,
                "classDefFolder": folder_dir.as_uri(),
                "isExternalClassMethod": True,
                "lifecycleState": "closed",
            },
            {"uri": abs_file.as_uri(), "source": abs_src, "lifecycleState": "closed"},
            {"uri": child_file.as_uri(), "source": child_src, "lifecycleState": "closed"},
            {"uri": dyn_file.as_uri(), "source": dyn_src, "lifecycleState": "closed"},
        ],
        "pathMap": {
            "coreOp": core_file.as_uri(),
            "FolderTest": folder_cls_file.as_uri(),
            "AbsBase": abs_file.as_uri(),
            "ConcreteChild": child_file.as_uri(),
            "DynAbstract": dyn_file.as_uri(),
        },
    }

    ls, _ = _launch_paired_server(
        scenario_dir,
        repo_root=repo_root,
        fixture_payload=fixture_payload,
        stdio_harness=stdio_harness,
        server_package_json=server_package_json,
    )
    try:
        ls.start()
        analyzer = _make_analyzer(repo_root, ls)

        # @FolderTest/testProto.m nested helper maps runnable suite to @FolderTest/FolderTest.m while keeping physical call_chain
        folder_res = analyzer.analyze(relative_paths=["coreOp.m"])
        assert folder_res.status == "complete", folder_res
        assert len(folder_res.impacted_tests) == 1
        ft = folder_res.impacted_tests[0]
        assert (ft.relative_path, ft.test_symbol, ft.test_kind, ft.runnable) == (
            "@FolderTest/FolderTest.m",
            "FolderTest/testProto",
            "unittest_method",
            True,
        )
        assert ft.call_chain[-1].startswith("@FolderTest/testProto.m::")
        assert (
            folder_res.suggested_command
            == "matlab -batch \"assertSuccess(runtests('@FolderTest/FolderTest.m', 'ProcedureName', 'testProto'))\""
        )

        # Abstract base retains runnable=False evidence while concrete descendant is runnable=True in command and Body 3
        abs_res = analyzer.analyze(relative_paths=["AbsBase.m"], name_paths=["AbsBase/testShared"])
        assert abs_res.status == "complete", abs_res
        by_path = {t.relative_path: t for t in abs_res.impacted_tests}
        assert by_path["AbsBase.m"].runnable is False
        assert by_path["ConcreteChild.m"].runnable is True
        assert abs_res.suggested_command == "matlab -batch \"assertSuccess(runtests('ConcreteChild.m'))\""

        fake_agent = SimpleNamespace(serena_config=SimpleNamespace(default_max_tool_answer_chars=20000))
        renderer = LspImpactedTestsRenderer(fake_agent, -1)
        bodies = list(renderer._bodies(LspImpactedTests(abs_res, renderer)))
        body1 = json.loads(bodies[0])
        body3 = json.loads(bodies[2])
        assert any(t["relative_path"] == "AbsBase.m" and t.get("runnable") is False for t in body1["impacted_tests"])
        assert any(t["relative_path"] == "ConcreteChild.m" and "runnable" not in t for t in body1["impacted_tests"])
        assert body3["impacted_test_files"] == ["ConcreteChild.m"]

        # Dynamic Abstract = flag emits gap + runnable=False + no command
        dyn_res = analyzer.analyze(relative_paths=["DynAbstract.m"], name_paths=["DynAbstract/testDyn"])
        assert dyn_res.status == "partial", dyn_res
        assert len(dyn_res.impacted_tests) == 1 and dyn_res.impacted_tests[0].runnable is False
        assert dyn_res.suggested_command is None
        assert any(g.kind == "partial_references" for g in dyn_res.frontier_gaps)
    finally:
        ls.stop()


def test_runtime_matlab_test_impact_function_tests_scripts_and_empty(tmp_path: pathlib.Path) -> None:
    """Functiontests vs standalone localfunctions, nested test*, unresolved dispatch, empty file, test & prod scripts."""
    server_repo, stdio_harness, server_package_json = _resolve_server_repo_and_harness()
    ext_meta = MatlabContractFixture.NAVIGATION.load(server_repo)["fixtures"]["test_impact"]["externalMetadata"]

    scenario_dir = tmp_path / "fn_scripts"
    repo_root = scenario_dir / "repo"
    repo_root.mkdir(parents=True)

    fn_helper_src = "function v = fnHelper()\n    v = 1;\nend\n"
    fn_suite_src = (
        "function tests = fnSuiteTest\n"
        "    tests = functiontests(localfunctions);\n"
        "end\n"
        "function setupOnce(tc)\n"
        "    fnHelper();\n"
        "end\n"
        "function testAlpha(tc)\n"
        "end\n"
    )
    standalone_src = "function fns = exportFns\n    fns = localfunctions;\nend\nfunction testLookalike()\nend\n"
    dyn_dispatch_src = "function out = maybeSuite(fn)\n    out = feval(fn);\nend\nfunction testMaybe()\nend\n"
    empty_src = "% comment only\n"
    test_script_src = "x = fnHelper();\nassert(x == 1);\n"
    prod_script_src = "y = 1;\nfunction localInScript()\n    fnHelper();\nend\n"

    fn_helper_file = _write_file(repo_root, "fnHelper.m", fn_helper_src)
    fn_suite_file = _write_file(repo_root, "fnSuiteTest.m", fn_suite_src)
    standalone_file = _write_file(repo_root, "exportFns.m", standalone_src)
    empty_file = _write_file(repo_root, "emptyFile.m", empty_src)
    test_script_file = _write_file(repo_root, "test_named_script.m", test_script_src)
    prod_script_file = _write_file(repo_root, "prodScript.m", prod_script_src)

    fixture_payload = {
        "workspaceRootUri": repo_root.as_uri(),
        "indexWorkspace": True,
        "externalMetadata": ext_meta,
        "files": [
            {"uri": fn_helper_file.as_uri(), "source": fn_helper_src, "lifecycleState": "closed"},
            {"uri": fn_suite_file.as_uri(), "source": fn_suite_src, "lifecycleState": "closed"},
            {"uri": standalone_file.as_uri(), "source": standalone_src, "lifecycleState": "closed"},
            {"uri": empty_file.as_uri(), "source": empty_src, "lifecycleState": "closed"},
            {"uri": test_script_file.as_uri(), "source": test_script_src, "lifecycleState": "closed"},
            {"uri": prod_script_file.as_uri(), "source": prod_script_src, "lifecycleState": "closed"},
        ],
        "pathMap": {
            "fnHelper": fn_helper_file.as_uri(),
            "fnSuiteTest": fn_suite_file.as_uri(),
            "exportFns": standalone_file.as_uri(),
        },
    }

    ls, _ = _launch_paired_server(
        scenario_dir / "clean",
        repo_root=repo_root,
        fixture_payload=fixture_payload,
        stdio_harness=stdio_harness,
        server_package_json=server_package_json,
    )
    try:
        ls.start()
        analyzer = _make_analyzer(repo_root, ls)

        # fnHelper reaches BOTH fnSuiteTest (setupOnce -> function_test) AND test_named_script (test_file)!
        fn_res = analyzer.analyze(relative_paths=["fnHelper.m"])
        assert fn_res.status == "complete", fn_res
        assert {(t.relative_path, t.test_kind) for t in fn_res.impacted_tests} == {
            ("fnSuiteTest.m", "function_test"),
            ("test_named_script.m", "test_file"),
        }

        # Standalone localfunctions does NOT establish a function_test suite
        standalone_res = analyzer.analyze(relative_paths=["exportFns.m"], name_paths=["testLookalike"])
        assert standalone_res.impacted_tests == ()

        # Empty file -> no_symbols_in_file & status="unsupported" when sole seed
        empty_res = analyzer.analyze(relative_paths=["emptyFile.m"])
        assert empty_res.status == "unsupported", empty_res
        assert any(g.kind == "no_symbols_in_file" for g in empty_res.frontier_gaps)

        # Named test script seeded directly -> distance 0 test_file
        ts_res = analyzer.analyze(relative_paths=["test_named_script.m"])
        assert ts_res.status == "complete", ts_res
        assert [(t.relative_path, t.test_kind, t.distance) for t in ts_res.impacted_tests] == [("test_named_script.m", "test_file", 0)]

        # Production script with local function -> unsupported_symbol for top-level script + local function still seeded
        ps_res = analyzer.analyze(relative_paths=["prodScript.m"])
        assert ps_res.status == "partial", ps_res
        assert "prodScript.m::localInScript" in ps_res.seed_symbols
        assert any(g.kind == "unsupported_symbol" and g.relative_path == "prodScript.m" for g in ps_res.frontier_gaps)
    finally:
        ls.stop()

    # Separate workspace for unresolved dynamic dispatch so feval() does not taint clean reference lookups above
    dyn_repo = scenario_dir / "dyn_repo"
    dyn_repo.mkdir(parents=True)
    dyn_file = _write_file(dyn_repo, "maybeSuite.m", dyn_dispatch_src)
    ls_dyn, _ = _launch_paired_server(
        scenario_dir / "dyn",
        repo_root=dyn_repo,
        fixture_payload={
            "workspaceRootUri": dyn_repo.as_uri(),
            "indexWorkspace": True,
            "externalMetadata": ext_meta,
            "files": [{"uri": dyn_file.as_uri(), "source": dyn_dispatch_src, "lifecycleState": "closed"}],
            "pathMap": {"maybeSuite": dyn_file.as_uri()},
        },
        stdio_harness=stdio_harness,
        server_package_json=server_package_json,
    )
    try:
        ls_dyn.start()
        dyn_analyzer = _make_analyzer(dyn_repo, ls_dyn)
        dyn_res = dyn_analyzer.analyze(relative_paths=["maybeSuite.m"], name_paths=["testMaybe"])
        assert dyn_res.status == "partial", dyn_res
        assert any(g.kind == "partial_references" for g in dyn_res.frontier_gaps)
    finally:
        ls_dyn.stop()


def test_runtime_matlab_test_impact_worker_events_private_ignored_and_broken_seeds(tmp_path: pathlib.Path) -> None:
    """Worker.m whole-file vs sole compute/Event, private/ helper, ignored path-free redaction, and broken/skipped sibling seeds."""
    server_repo, stdio_harness, server_package_json = _resolve_server_repo_and_harness()
    ext_meta = MatlabContractFixture.NAVIGATION.load(server_repo)["fixtures"]["test_impact"]["externalMetadata"]

    scenario_dir = tmp_path / "worker_redaction"
    repo_root = scenario_dir / "repo"
    repo_root.mkdir(parents=True)

    worker_src = (
        "classdef Worker\n"
        "    events\n"
        "        Changed\n"
        "    end\n"
        "    methods\n"
        "        function y = compute(obj, x)\n"
        "            y = x + 1;\n"
        "        end\n"
        "    end\n"
        "end\n"
    )
    runner_test_src = "classdef RunnerTest < matlab.unittest.TestCase\n    methods (Test)\n        function testRunner(tc)\n            w = Worker();\n            tc.verifyNotEmpty(w);\n        end\n    end\nend\n"
    priv_src = "function y = privHelper(x)\n    y = x * 2;\nend\n"
    pub_src = "function y = pubCaller(x)\n    y = privHelper(x);\nend\n"
    pub_test_src = "classdef PubCallerTest < matlab.unittest.TestCase\n    methods (Test)\n        function testPub(tc)\n            tc.verifyEqual(pubCaller(2), 4);\n        end\n    end\nend\n"
    secret_test_src = "classdef SecretHiddenTest < matlab.unittest.TestCase\n    methods (Test)\n        function testSecret(tc)\n            tc.verifyEqual(pubCaller(9), 18);\n        end\n    end\nend\n"
    broken_src = "function broken(\n"
    skipped_src = "function huge()\nend\n"
    cycle_pub_src = "classdef CyclePublic < CycleSecret\nend\n"
    cycle_sec_src = "classdef CycleSecret < CyclePublic\nend\n"

    worker_file = _write_file(repo_root, "Worker.m", worker_src)
    runner_file = _write_file(repo_root, "RunnerTest.m", runner_test_src)
    priv_file = _write_file(repo_root, "private/privHelper.m", priv_src)
    pub_file = _write_file(repo_root, "pubCaller.m", pub_src)
    pub_test_file = _write_file(repo_root, "PubCallerTest.m", pub_test_src)
    secret_file = _write_file(repo_root, "ignored/SecretHiddenTest.m", secret_test_src)
    broken_file = _write_file(repo_root, "broken.m", broken_src)
    skipped_file = _write_file(repo_root, "huge.m", skipped_src)
    cycle_pub_file = _write_file(repo_root, "CyclePublic.m", cycle_pub_src)
    cycle_sec_file = _write_file(repo_root, "ignored/CycleSecret.m", cycle_sec_src)

    fixture_payload = {
        "workspaceRootUri": repo_root.as_uri(),
        "indexWorkspace": True,
        "externalMetadata": ext_meta,
        "files": [
            {"uri": worker_file.as_uri(), "source": worker_src, "lifecycleState": "closed"},
            {"uri": runner_file.as_uri(), "source": runner_test_src, "lifecycleState": "closed"},
            {"uri": priv_file.as_uri(), "source": priv_src, "lifecycleState": "closed"},
            {"uri": pub_file.as_uri(), "source": pub_src, "lifecycleState": "closed"},
            {"uri": pub_test_file.as_uri(), "source": pub_test_src, "lifecycleState": "closed"},
            {"uri": secret_file.as_uri(), "source": secret_test_src, "lifecycleState": "closed"},
            {"uri": broken_file.as_uri(), "source": broken_src, "lifecycleState": "closed", "markFailed": "parse failed"},
            {"uri": skipped_file.as_uri(), "source": skipped_src, "lifecycleState": "closed", "markSkipped": "size limit"},
            {"uri": cycle_pub_file.as_uri(), "source": cycle_pub_src, "lifecycleState": "closed"},
            {"uri": cycle_sec_file.as_uri(), "source": cycle_sec_src, "lifecycleState": "closed"},
        ],
        "pathMap": {
            "Worker": worker_file.as_uri(),
            "RunnerTest": runner_file.as_uri(),
            "pubCaller": pub_file.as_uri(),
            "PubCallerTest": pub_test_file.as_uri(),
            "SecretHiddenTest": secret_file.as_uri(),
            "CyclePublic": cycle_pub_file.as_uri(),
            "CycleSecret": cycle_sec_file.as_uri(),
        },
    }

    ls, _ = _launch_paired_server(
        scenario_dir,
        repo_root=repo_root,
        fixture_payload=fixture_payload,
        stdio_harness=stdio_harness,
        server_package_json=server_package_json,
        ignored_paths=["ignored/**"],
    )
    try:
        ls.start()
        analyzer = _make_analyzer(repo_root, ls, ignored_paths=["ignored/**"])

        # 1. Sole Worker/compute -> unsupported
        comp_only = analyzer.analyze(relative_paths=["Worker.m"], name_paths=["Worker/compute"])
        assert comp_only.status == "unsupported", comp_only
        assert any(g.kind == "unsupported_symbol" for g in comp_only.frontier_gaps)

        # 2. Sole Event -> unsupported
        ev_only = analyzer.analyze(relative_paths=["Worker.m"], name_paths=["Worker/Changed"])
        assert ev_only.status == "unsupported", ev_only
        assert any(g.kind == "unsupported_symbol" for g in ev_only.frontier_gaps)

        # 3. Whole-file Worker.m -> partial (finds RunnerTest while flagging Worker/compute)
        worker_all = analyzer.analyze(relative_paths=["Worker.m"])
        assert worker_all.status == "partial", worker_all
        assert any(t.relative_path == "RunnerTest.m" for t in worker_all.impacted_tests)
        assert any(g.kind == "unsupported_symbol" and "Worker/compute" in g.symbol for g in worker_all.frontier_gaps)

        # 4. private/ helper traces cleanly to PubCallerTest while redacting ignored/SecretHiddenTest.m completely!
        priv_res = analyzer.analyze(relative_paths=["private/privHelper.m"])
        assert priv_res.status == "partial", priv_res
        assert [(t.relative_path, t.test_symbol) for t in priv_res.impacted_tests] == [("PubCallerTest.m", "PubCallerTest/testPub")]
        serialized = json.dumps(
            {
                "seeds": priv_res.seed_symbols,
                "tests": [(t.relative_path, t.test_symbol, t.call_chain) for t in priv_res.impacted_tests],
                "gaps": [(g.kind, g.symbol, g.relative_path, g.reason) for g in priv_res.frontier_gaps],
                "cmd": priv_res.suggested_command,
            }
        )
        assert "SecretHiddenTest" not in serialized
        assert "ignored/" not in serialized
        assert any(g.kind == "partial_references" for g in priv_res.frontier_gaps)

        # 5. Broken + skipped sibling seeds alongside healthy seed preserve healthy selection
        mixed_batch = analyzer.analyze(relative_paths=["broken.m", "huge.m", "pubCaller.m"])
        assert mixed_batch.status == "partial", mixed_batch
        assert any(t.relative_path == "PubCallerTest.m" for t in mixed_batch.impacted_tests)
        assert any(g.relative_path == "broken.m" for g in mixed_batch.frontier_gaps)
        assert any(g.relative_path == "huge.m" for g in mixed_batch.frontier_gaps)

        # 6. Cross-boundary inheritance cycle (admitted CyclePublic <-> ignored/CycleSecret.m) must NOT leak CycleSecret
        cycle_res = analyzer.analyze(relative_paths=["CyclePublic.m"], name_paths=["CyclePublic"])
        assert cycle_res.status == "partial", cycle_res
        assert any(g.kind == "partial_implementations" for g in cycle_res.frontier_gaps)
        cycle_serialized = json.dumps([(g.kind, g.symbol, g.relative_path, g.reason) for g in cycle_res.frontier_gaps])
        assert "CycleSecret" not in cycle_serialized
        assert "ignored/" not in cycle_serialized
    finally:
        ls.stop()


def test_runtime_matlab_test_impact_sealed_races_open_buffer_and_disabled_index(tmp_path: pathlib.Path) -> None:
    """Sealed TestCase at maxDepth, open buffer vs disk, dependency retry, second-seed drift ContentModified, and index_workspace=False."""
    server_repo, stdio_harness, server_package_json = _resolve_server_repo_and_harness()
    ext_meta = MatlabContractFixture.NAVIGATION.load(server_repo)["fixtures"]["test_impact"]["externalMetadata"]

    # 1. Sealed TestCase + open buffer differing from disk + dependency retry (1 retry -> succeeds)
    s1_dir = tmp_path / "sealed_retry"
    repo1 = s1_dir / "repo"
    repo1.mkdir(parents=True)

    sealed_src = "classdef (Sealed) SealedSuite < matlab.unittest.TestCase\n    methods (Test)\n        function testSealed(tc)\n        end\n    end\nend\n"
    a_disk_src = "function y = alpha(x)\n    y = x;\nend\n"
    a_open_src = "function y = alpha(x)\n    y = x + 10;\nend\n"
    atest_v1 = "classdef AlphaTest < matlab.unittest.TestCase\n    methods (Test)\n        function testAlpha(tc)\n            tc.verifyEqual(alpha(1), 11);\n        end\n    end\nend\n"
    atest_v2 = "classdef AlphaTest < matlab.unittest.TestCase\n    methods (Test)\n        function testAlpha(tc)\n            tc.verifyEqual(alpha(2), 12);\n        end\n    end\nend\n"

    sealed_file = _write_file(repo1, "SealedSuite.m", sealed_src)
    alpha_file = _write_file(repo1, "alpha.m", a_disk_src)
    atest_file = _write_file(repo1, "AlphaTest.m", atest_v1)

    ls1, stats1_path = _launch_paired_server(
        s1_dir,
        repo_root=repo1,
        fixture_payload={
            "workspaceRootUri": repo1.as_uri(),
            "indexWorkspace": True,
            "externalMetadata": ext_meta,
            "files": [
                {"uri": sealed_file.as_uri(), "source": sealed_src, "lifecycleState": "closed"},
                {"uri": alpha_file.as_uri(), "source": a_disk_src, "lifecycleState": "closed"},
                {"uri": atest_file.as_uri(), "source": atest_v1, "lifecycleState": "closed"},
            ],
            "pathMap": {
                "SealedSuite": sealed_file.as_uri(),
                "alpha": alpha_file.as_uri(),
                "AlphaTest": atest_file.as_uri(),
            },
            "mutations": [
                {
                    "trigger": "ensurePathReady",
                    "onCall": 2,
                    "kind": "disk_file",
                    "uri": atest_file.as_uri(),
                    "source": atest_v2,
                }
            ],
        },
        stdio_harness=stdio_harness,
        server_package_json=server_package_json,
    )
    try:
        ls1.start()
        analyzer1 = _make_analyzer(repo1, ls1)

        # Sealed TestCase at max_depth=0 -> complete (no spurious max_depth_reached)
        sealed_res = analyzer1.analyze(relative_paths=["SealedSuite.m"], max_depth=0)
        assert sealed_res.status == "complete", sealed_res
        assert sealed_res.frontier_gaps == ()

        # Open buffer differing from disk + dependency change on call 2 -> server retries once and succeeds!
        with ls1.open_file("alpha.m") as buf:
            buf.contents = a_open_src
            ls1.server.notify.did_change_text_document(
                {"textDocument": {"uri": alpha_file.as_uri(), "version": 2}, "contentChanges": [{"text": a_open_src}]}
            )
            buf.version = 2
            retry_res = analyzer1.analyze(relative_paths=["alpha.m"])
            assert retry_res.status == "complete", retry_res
            assert [(t.relative_path, t.test_symbol) for t in retry_res.impacted_tests] == [("AlphaTest.m", "AlphaTest/testAlpha")]
        stats1 = _read_stats(stats1_path)
        assert stats1["testImpactAttempts"] == 3  # 1 for SealedSuite + 2 (initial + 1 retry) for alpha.m
    finally:
        ls1.stop()

    # 2. Second-seed drift alongside simultaneous dependency change -> terminal ContentModified with NO retry
    s2_dir = tmp_path / "seed_drift"
    repo2 = s2_dir / "repo"
    repo2.mkdir(parents=True)
    f1 = _write_file(repo2, "first.m", "function y = first(x)\n    y = x;\nend\n")
    f2 = _write_file(repo2, "second.m", "function y = second(x)\n    y = x;\nend\n")
    dep = _write_file(repo2, "dep.m", "function y = dep(x)\n    y = first(x);\nend\n")

    ls2, stats2_path = _launch_paired_server(
        s2_dir,
        repo_root=repo2,
        fixture_payload={
            "workspaceRootUri": repo2.as_uri(),
            "indexWorkspace": True,
            "externalMetadata": ext_meta,
            "files": [
                {"uri": f1.as_uri(), "source": "function y = first(x)\n    y = x;\nend\n", "lifecycleState": "closed"},
                {"uri": f2.as_uri(), "source": "function y = second(x)\n    y = x;\nend\n", "lifecycleState": "closed"},
                {"uri": dep.as_uri(), "source": "function y = dep(x)\n    y = first(x);\nend\n", "lifecycleState": "closed"},
            ],
            "pathMap": {"first": f1.as_uri(), "second": f2.as_uri(), "dep": dep.as_uri()},
            "mutations": [
                {
                    "trigger": "ensurePathReady",
                    "onCall": 1,
                    "kind": "disk_file",
                    "uri": dep.as_uri(),
                    "source": "function y = dep(x)\n    y = first(x) + 1;\nend\n",
                },
                {
                    "trigger": "ensurePathReady",
                    "onCall": 1,
                    "kind": "disk_file",
                    "uri": f2.as_uri(),
                    "source": "function y = second(x)\n    y = x + 99;\nend\n",
                },
            ],
        },
        stdio_harness=stdio_harness,
        server_package_json=server_package_json,
    )
    try:
        ls2.start()
        analyzer2 = _make_analyzer(repo2, ls2)
        with pytest.raises(SolidLSPException) as exc_info:
            analyzer2.analyze(relative_paths=["first.m", "second.m"])
        assert isinstance(exc_info.value.cause, LSPError)
        assert exc_info.value.cause.code == LSPErrorCodes.ContentModified
        stats2 = _read_stats(stats2_path)
        assert stats2["rpcCounts"].get("matlab/resolveTestImpact") == 1
        assert stats2["testImpactAttempts"] == 1
    finally:
        ls2.stop()

    # 3. Disabled indexing (`index_workspace=False`) short-circuits locally with 0 custom RPCs
    s3_dir = tmp_path / "disabled_index"
    repo3 = s3_dir / "repo"
    repo3.mkdir(parents=True)
    only_f = _write_file(repo3, "only.m", "function only()\nend\n")
    ls3, stats3_path = _launch_paired_server(
        s3_dir,
        repo_root=repo3,
        fixture_payload={
            "workspaceRootUri": repo3.as_uri(),
            "indexWorkspace": False,
            "files": [{"uri": only_f.as_uri(), "source": "function only()\nend\n", "lifecycleState": "closed"}],
        },
        stdio_harness=stdio_harness,
        server_package_json=server_package_json,
        index_workspace=False,
    )
    try:
        ls3.start()
        analyzer3 = _make_analyzer(repo3, ls3)
        res3 = analyzer3.analyze(relative_paths=["only.m"])
        assert res3.status == "unsupported", res3
        assert "index_workspace" in (res3.unsupported_reason or "")
        stats3 = _read_stats(stats3_path)
        assert stats3["totalCustomRpcCount"] == 0
    finally:
        ls3.stop()


def test_runtime_matlab_test_impact_two_suite_command_and_v54_rejection(tmp_path: pathlib.Path) -> None:
    """Two-suite procedure command stays per-file in 1 RPC, and v56 server rejects retired versions over stdio."""
    server_repo, stdio_harness, server_package_json = _resolve_server_repo_and_harness()
    impact_fixtures = MatlabContractFixture.NAVIGATION.load(server_repo)["fixtures"]["test_impact"]
    inv = impact_fixtures["invoice"]
    two_hop = impact_fixtures["twoHop"]
    ext_meta = impact_fixtures["externalMetadata"]

    scenario_dir = tmp_path / "two_suites_and_v54"
    repo_root = scenario_dir / "repo"
    repo_root.mkdir(parents=True)

    base_file = _write_file(repo_root, inv["billingTestCase"]["relativePath"], inv["billingTestCase"]["source"])
    invoice_file = _write_file(repo_root, inv["invoiceTestCase"]["relativePath"], inv["invoiceTestCase"]["source"])
    invoice_test = _write_file(repo_root, inv["invoiceTest"]["relativePath"], inv["invoiceTest"]["source"])
    helper_file = _write_file(repo_root, two_hop["helper"]["relativePath"], two_hop["helper"]["source"])
    wrapper_file = _write_file(repo_root, two_hop["wrapper"]["relativePath"], two_hop["wrapper"]["source"])
    wrapper_test = _write_file(repo_root, two_hop["wrapperTest"]["relativePath"], two_hop["wrapperTest"]["source"])

    fixture_payload = {
        "workspaceRootUri": repo_root.as_uri(),
        "indexWorkspace": True,
        "externalMetadata": ext_meta,
        "files": [
            {"uri": base_file.as_uri(), "source": inv["billingTestCase"]["source"], "pkg": "billing", "lifecycleState": "closed"},
            {"uri": invoice_file.as_uri(), "source": inv["invoiceTestCase"]["source"], "lifecycleState": "closed"},
            {"uri": invoice_test.as_uri(), "source": inv["invoiceTest"]["source"], "lifecycleState": "closed"},
            {"uri": helper_file.as_uri(), "source": two_hop["helper"]["source"], "lifecycleState": "closed"},
            {"uri": wrapper_file.as_uri(), "source": two_hop["wrapper"]["source"], "lifecycleState": "closed"},
            {"uri": wrapper_test.as_uri(), "source": two_hop["wrapperTest"]["source"], "lifecycleState": "closed"},
        ],
        "pathMap": {
            "billing.TestCase": base_file.as_uri(),
            "Invoice": invoice_file.as_uri(),
            "InvoiceTest": invoice_test.as_uri(),
            "helper": helper_file.as_uri(),
            "wrapper": wrapper_file.as_uri(),
            "WrapperTest": wrapper_test.as_uri(),
        },
    }

    ls, stats_path = _launch_paired_server(
        scenario_dir / "v56",
        repo_root=repo_root,
        fixture_payload=fixture_payload,
        stdio_harness=stdio_harness,
        server_package_json=server_package_json,
    )
    try:
        ls.start()
        analyzer = _make_analyzer(repo_root, ls)
        res = analyzer.analyze(relative_paths=["Invoice.m", "helper.m"])
        assert res.status == "complete", res
        assert res.suggested_command == (
            'matlab -batch "assertSuccess(runtests(['
            "matlab.unittest.TestSuite.fromFile('InvoiceTest.m', 'ProcedureName', 'testInvoice'), "
            "matlab.unittest.TestSuite.fromFile('WrapperTest.m', 'ProcedureName', 'testWrapper')"
            ']))"'
        )
        stats = _read_stats(stats_path)
        assert stats["rpcCounts"].get("matlab/resolveTestImpact") == 1
        assert stats["didOpenUris"] == []

        # Closed-schema rejection on tampered wire payload (extra key + chainIds[0] not a seed root)
        provider = ls.get_authoritative_test_impact()
        with pytest.raises(SolidLSPException, match="Invalid matlab/resolveTestImpact response"):
            provider._decode_and_admit_response(  # type: ignore[attr-defined]
                {"outcome": "unsupported", "code": "indexing_disabled", "extra": True},
                submitted_snapshots=(),
                seed_source_ids=(),
                max_nodes=128,
            )
        inv_snap, _ = ls.get_authoritative_navigation().capture_source_view("Invoice.m")
        with pytest.raises(SolidLSPException, match="does not identify any seed root"):
            provider._decode_and_admit_response(  # type: ignore[attr-defined]
                {
                    "outcome": "analyzed",
                    "files": [
                        {
                            "revision": {
                                "uri": inv_snap.uri,
                                "lifecycleState": "closed",
                                "rawByteSha256": inv_snap.evidence.raw_byte_sha256,  # type: ignore[union-attr]
                            },
                            "entities": [
                                {
                                    "id": "e0",
                                    "entityKind": "symbol",
                                    "name": "Invoice",
                                    "namePath": "Invoice",
                                    "containerName": "",
                                    "symbolKind": 5,
                                    "range": {"start": {"line": 0, "character": 0}, "end": {"line": 1, "character": 3}},
                                    "selectionRange": {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 16}},
                                }
                            ],
                        }
                    ],
                    "seedResults": [{"seedIndex": 0, "rootIds": []}],
                    "selections": [{"suiteId": "e0", "kind": "unittest_class", "runnable": True, "chainIds": ["e0"]}],
                    "visitedSymbolCount": 1,
                    "analyzedNonTestCount": 0,
                    "gaps": [],
                    "limitations": [],
                    "failedFiles": [],
                    "skippedFiles": [],
                },
                submitted_snapshots=(inv_snap,),
                seed_source_ids=(0,),
                max_nodes=128,
            )

        valid_file_group = {
            "revision": {
                "uri": inv_snap.uri,
                "lifecycleState": "closed",
                "rawByteSha256": inv_snap.evidence.raw_byte_sha256,  # type: ignore[union-attr]
            },
            "entities": [
                {
                    "id": "e0",
                    "entityKind": "symbol",
                    "name": "Invoice",
                    "namePath": "Invoice",
                    "containerName": "",
                    "symbolKind": 5,
                    "range": {"start": {"line": 0, "character": 0}, "end": {"line": 1, "character": 3}},
                    "selectionRange": {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 16}},
                }
            ],
        }
        with pytest.raises(SolidLSPException, match="analyzedNonTestCount"):
            provider._decode_and_admit_response(  # type: ignore[attr-defined]
                {
                    "outcome": "analyzed",
                    "files": [valid_file_group],
                    "seedResults": [{"seedIndex": 0, "rootIds": ["e0"]}],
                    "selections": [],
                    "visitedSymbolCount": 1,
                    "analyzedNonTestCount": 2,
                    "gaps": [],
                    "limitations": [],
                    "failedFiles": [],
                    "skippedFiles": [],
                },
                submitted_snapshots=(inv_snap,),
                seed_source_ids=(0,),
                max_nodes=128,
            )
        with pytest.raises(SolidLSPException, match="distinct seed root count"):
            provider._decode_and_admit_response(  # type: ignore[attr-defined]
                {
                    "outcome": "analyzed",
                    "files": [valid_file_group],
                    "seedResults": [{"seedIndex": 0, "rootIds": ["e0"]}],
                    "selections": [],
                    "visitedSymbolCount": 0,
                    "analyzedNonTestCount": 0,
                    "gaps": [],
                    "limitations": [],
                    "failedFiles": [],
                    "skippedFiles": [],
                },
                submitted_snapshots=(inv_snap,),
                seed_source_ids=(0,),
                max_nodes=128,
            )
        with pytest.raises(SolidLSPException, match="duplicate id"):
            provider._decode_and_admit_response(  # type: ignore[attr-defined]
                {
                    "outcome": "analyzed",
                    "files": [valid_file_group],
                    "seedResults": [{"seedIndex": 0, "rootIds": ["e0"]}],
                    "selections": [{"suiteId": "e0", "kind": "unittest_class", "runnable": True, "chainIds": ["e0", "e0"]}],
                    "visitedSymbolCount": 1,
                    "analyzedNonTestCount": 0,
                    "gaps": [],
                    "limitations": [],
                    "failedFiles": [],
                    "skippedFiles": [],
                },
                submitted_snapshots=(inv_snap,),
                seed_source_ids=(0,),
                max_nodes=128,
            )
        # v56 forbids wire reason strings and duplicate (stage, code, anchor) entries on TestImpactGap
        with pytest.raises(SolidLSPException, match="duplicate gap"):
            provider._decode_and_admit_response(  # type: ignore[attr-defined]
                {
                    "outcome": "analyzed",
                    "files": [valid_file_group],
                    "seedResults": [{"seedIndex": 0, "rootIds": ["e0"]}],
                    "selections": [],
                    "visitedSymbolCount": 1,
                    "analyzedNonTestCount": 0,
                    "gaps": [
                        {"stage": "classification", "code": "unknown_hierarchy_legality", "entityId": "e0"},
                        {"stage": "classification", "code": "unknown_hierarchy_legality", "entityId": "e0"},
                    ],
                    "limitations": [],
                    "failedFiles": [],
                    "skippedFiles": [],
                },
                submitted_snapshots=(inv_snap,),
                seed_source_ids=(0,),
                max_nodes=128,
            )
        with pytest.raises(SolidLSPException, match="invalid keys"):
            provider._decode_and_admit_response(  # type: ignore[attr-defined]
                {
                    "outcome": "analyzed",
                    "files": [valid_file_group],
                    "seedResults": [{"seedIndex": 0, "rootIds": ["e0"]}],
                    "selections": [],
                    "visitedSymbolCount": 1,
                    "analyzedNonTestCount": 0,
                    "gaps": [
                        {
                            "stage": "classification",
                            "code": "unknown_hierarchy_legality",
                            "reason": "Legacy v55 gap prose is forbidden in v56.",
                        }
                    ],
                    "limitations": [],
                    "failedFiles": [],
                    "skippedFiles": [],
                },
                submitted_snapshots=(inv_snap,),
                seed_source_ids=(0,),
                max_nodes=128,
            )
        unanchored_res = provider._decode_and_admit_response(  # type: ignore[attr-defined]
            {
                "outcome": "analyzed",
                "files": [valid_file_group],
                "seedResults": [{"seedIndex": 0, "rootIds": ["e0"]}],
                "selections": [],
                "visitedSymbolCount": 1,
                "analyzedNonTestCount": 0,
                "gaps": [
                    {
                        "stage": "classification",
                        "code": "unknown_hierarchy_legality",
                    }
                ],
                "limitations": [],
                "failedFiles": [],
                "skippedFiles": [],
            },
            submitted_snapshots=(inv_snap,),
            seed_source_ids=(0,),
            max_nodes=128,
        )
        assert len(unanchored_res.gaps) == 1
        assert unanchored_res.gaps[0].code == "unknown_hierarchy_legality"
        assert "omitted" in unanchored_res.gaps[0].reason
    finally:
        ls.stop()

    # Bidirectional v55/v54 rejection: v56 server rejects retired clients during initialize with InvalidParams (retry: false)
    assert MATLAB_ANALYSIS_PROTOCOL_VERSION == 56
    for retired_ver in (54, 55):
        ls_retired, _ = _launch_paired_server(
            scenario_dir / f"v{retired_ver}_client",
            repo_root=repo_root,
            fixture_payload=fixture_payload,
            stdio_harness=stdio_harness,
            server_package_json=server_package_json,
        )
        orig_create = ls_retired._create_base_initialize_params

        def _downgraded_init(orig=orig_create, ver=retired_ver) -> dict[str, Any]:
            params = orig()
            params["capabilities"]["experimental"] = {"matlabAnalysisProtocol": {"version": ver}}
            return params

        ls_retired._create_base_initialize_params = _downgraded_init  # type: ignore[method-assign]
        try:
            with pytest.raises(SolidLSPException) as init_exc:
                ls_retired.start()
            assert isinstance(init_exc.value.cause, LSPError)
            assert init_exc.value.cause.code == ErrorCodes.InvalidParams
        finally:
            ls_retired.stop()
