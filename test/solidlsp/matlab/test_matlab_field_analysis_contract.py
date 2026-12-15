"""Behavioral contract and paired attempt-budget tests for MATLAB field analysis."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import pathlib
import shutil
from typing import Any, Literal, cast
from unittest.mock import Mock

import pytest

from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer
from solidlsp.ls import FieldPathUsagesResult, StructShapeResult
from solidlsp.ls_config import LanguageServerConfig, LanguageServerId
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.ls_process import LanguageServerInterface, Request
from solidlsp.lsp_protocol_handler.lsp_types import ErrorCodes, LSPErrorCodes
from solidlsp.lsp_protocol_handler.server import LSPError
from solidlsp.navigation import BoundPositionTarget, NavigationPosition
from solidlsp.settings import SolidLSPSettings


class _ScriptedMatlabTransport(LanguageServerInterface):
    """Minimal transport double replacing only I/O while keeping real send_request retry logic."""

    def __init__(self, results: list[Request.Result]) -> None:
        super().__init__(LanguageServerId.MATLAB, lambda _line: logging.INFO)
        self._results = list(results)
        self.sent_methods: list[str] = []
        self.sent_params: list[dict[str, Any]] = []

    def is_running(self) -> bool:
        return True

    def _start(self) -> None:
        pass

    def _stop(self, timeout: float) -> None:
        pass

    def _send_payload(self, payload: dict[str, Any]) -> None:
        self.sent_methods.append(payload["method"])
        self.sent_params.append(payload["params"])
        req = self._pending_requests[payload["id"]]
        res = self._results.pop(0)
        if res.is_error():
            req.on_error(res.error)
        else:
            req.on_result(res.payload)


def _make_scripted_adapter(
    tmp_path: pathlib.Path,
    results: list[Request.Result],
) -> tuple[MatlabLanguageServer, _ScriptedMatlabTransport, pathlib.Path]:
    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    src_file = repo_root / "demo.m"
    src_file.write_text("function cfg = demo()\n    cfg.sentinelField = 1;\n    v = cfg.sentinelField;\nend\n", encoding="utf-8")

    transport = _ScriptedMatlabTransport(results)
    ls = object.__new__(MatlabLanguageServer)
    ls.repository_root_path = str(repo_root)
    ls._abs_workspace_folders_all = [str(repo_root.resolve())]
    ls.config = LanguageServerConfig(ls_id=LanguageServerId.MATLAB, ignored_paths=[])
    ls._custom_settings = SolidLSPSettings.CustomLSSettings({})
    ls.server = transport
    ls.server_started = True
    ls._has_waited_for_cross_file_references = True
    ls._protocol_session = MatlabLanguageServer._MatlabAnalysisProtocolSession(
        version=MatlabLanguageServer._MatlabAnalysisProtocolSession.PROTOCOL_VERSION,
        index_workspace=True,
    )
    ls.open_file_buffers = {}
    cast(Any, ls).is_ignored_path = Mock(return_value=False)

    # Wire retryOnContentModified through the exact SolidLanguageServer initialize-params path.
    ls._create_initialize_params()
    return ls, transport, src_file


def _capture_target(ls: MatlabLanguageServer, path: str, line: int, character: int) -> BoundPositionTarget:
    source, _ = ls.get_authoritative_navigation().capture_source_view(path)
    return BoundPositionTarget(source=source, position=NavigationPosition(line=line, character=character))


@pytest.mark.parametrize("operation", ["field_path", "struct_shape"])
def test_matlab_field_analysis_reports_source_invalidation(
    operation: Literal["field_path", "struct_shape"],
    tmp_path: pathlib.Path,
) -> None:
    """Report a stale target without retrying the selection or returning an empty answer."""
    error = LSPError(LSPErrorCodes.ContentModified, "Selected source changed")
    ls, transport, src = _make_scripted_adapter(tmp_path, [Request.Result(error=error)])
    before = src.read_bytes()
    line, character = (2, 12) if operation == "field_path" else (0, 9)
    target = _capture_target(ls, "demo.m", line, character)
    src.write_bytes(before.replace(b"sentinelField", b"replacedField"))

    with pytest.raises(SolidLSPException) as exc_info:
        if operation == "field_path":
            ls.request_field_path_usages_with_status(target)
        else:
            ls.request_struct_shape_with_status(target, max_depth=6)

    method = "matlab/fieldPathUsagesWithStatus" if operation == "field_path" else "matlab/structShapeWithStatus"
    assert transport.sent_methods == [method]
    expected: dict[str, Any] = {
        "target": {
            "kind": "position",
            "source": {
                "uri": src.as_uri(),
                "lifecycleState": "closed",
                "rawByteSha256": hashlib.sha256(before).hexdigest(),
            },
            "position": {"line": line, "character": character},
        },
    }
    if operation == "struct_shape":
        expected["maxDepth"] = 6
    assert transport.sent_params == [expected]
    assert exc_info.value.cause is error


@pytest.mark.parametrize("operation", ["field_path", "struct_shape"])
@pytest.mark.parametrize(
    ("case_name", "transport_error"),
    [
        ("invalid_params", LSPError(ErrorCodes.InvalidParams, "invalid field position")),
        ("internal_error", LSPError(ErrorCodes.InternalError, "indexer crashed")),
        ("request_cancelled", LSPError(LSPErrorCodes.RequestCancelled, "client cancelled")),
        ("request_failed", LSPError(LSPErrorCodes.RequestFailed, "MATLAB is unavailable.")),
        ("timeout", TimeoutError("request timed out")),
        ("server_terminated", RuntimeError("language server process terminated")),
    ],
)
def test_matlab_field_analysis_preserves_non_content_modified_errors(
    operation: Literal["field_path", "struct_shape"],
    case_name: str,
    transport_error: Exception,
    tmp_path: pathlib.Path,
) -> None:
    """Verify non-ContentModified errors propagate with their original causes instead of becoming partial."""
    ls, transport, _ = _make_scripted_adapter(tmp_path, [Request.Result(error=transport_error)])

    with pytest.raises(SolidLSPException) as exc_info:
        if operation == "field_path":
            ls.request_field_path_usages_with_status(_capture_target(ls, "demo.m", 2, 12))
        else:
            ls.request_struct_shape_with_status(_capture_target(ls, "demo.m", 0, 9), max_depth=6)

    expected_method = "matlab/fieldPathUsagesWithStatus" if operation == "field_path" else "matlab/structShapeWithStatus"
    assert transport.sent_methods == [expected_method], f"Unexpected resend for {case_name}"
    assert exc_info.value.cause is transport_error
    assert exc_info.value.__cause__ is transport_error


def _run_paired_field_analysis_budget_scenarios(
    operation: Literal["field_path", "struct_shape"],
    tmp_path: pathlib.Path,
    *,
    replace_target: bool = False,
) -> None:
    script_env = os.environ.get("SERENA_TEST_MATLAB_SERVER_SCRIPT")
    if script_env is None:
        pytest.skip("SERENA_TEST_MATLAB_SERVER_SCRIPT is not set")
    assert script_env.strip() and os.path.isfile(script_env), f"SERENA_TEST_MATLAB_SERVER_SCRIPT does not exist: {script_env!r}"

    server_repo = pathlib.Path(script_env).resolve().parent.parent
    stdio_harness = server_repo / "tests" / "helpers" / "fieldAnalysisStdioHarness.ts"
    if not stdio_harness.is_file():
        pytest.skip(f"Paired MATLAB-language-server field-analysis stdio harness not found at {stdio_harness}")

    server_package_json = server_repo / "package.json"
    assert server_package_json.is_file(), f"Paired MATLAB-language-server package.json missing at {server_package_json}"

    node_path = shutil.which("node")
    assert node_path is not None, "Node.js must be installed on PATH when running paired MATLAB-language-server contract tests"

    consumer_src = "function out = consumer()\ncfg = makeConfig();\nout = cfg.value;\nend\n"
    helper_v0 = "function cfg = makeConfig()\ncfg = struct();\ncfg.oldField = 1;\ncfg.value = 10;\nend\n"
    helper_v1 = "function cfg = makeConfig()\ncfg = struct();\ncfg.newField = 2;\ncfg.extra = 3;\ncfg.value = 20;\nend\n"
    helper_v2 = "function cfg = makeConfig()\ncfg = struct();\ncfg.newerField = 3;\ncfg.extra = 4;\ncfg.extra2 = 5;\ncfg.value = 30;\nend\n"

    method_name = "matlab/fieldPathUsagesWithStatus" if operation == "field_path" else "matlab/structShapeWithStatus"
    requested_depth = 6

    scenarios: list[dict[str, Any]] = [
        {
            "name": "stable",
            "revisions_on_resolve": [],
            "continuous_invalidation": False,
            "expected_passes": 1,
            "expected_status": "complete",
            "expected_producer_line": 3,
            "expected_field": "oldField",
            "forbidden_field": "newField",
        },
        {
            "name": "changed_once",
            "revisions_on_resolve": [{"tag": "v1", "source": helper_v1}],
            "continuous_invalidation": False,
            "expected_passes": 2,
            "expected_status": "complete",
            "expected_producer_line": 4,
            "expected_field": "newField",
            "forbidden_field": "oldField",
        },
        {
            "name": "exhausted_then_stable",
            "revisions_on_resolve": [
                {"tag": "v1", "source": helper_v1},
                {"tag": "v2", "source": helper_v2},
            ],
            "continuous_invalidation": False,
            "expected_passes": 2,
            "expected_status": "invalidated",
        },
        {
            "name": "continuously_changed",
            "revisions_on_resolve": [],
            "continuous_invalidation": True,
            "expected_passes": 2,
            "expected_status": "invalidated",
        },
    ]

    if replace_target:
        scenarios = [
            {
                "name": "target_replaced",
                "revisions_on_resolve": [],
                "continuous_invalidation": False,
                "expected_passes": 1,
                "expected_status": "invalidated",
            }
        ]

    for scenario in scenarios:
        scenario_dir = tmp_path / f"{operation}_{scenario['name']}"
        repo_root = scenario_dir / "repo"
        src_dir = repo_root / "src"
        fake_matlab_dir = scenario_dir / "fake_matlab"
        src_dir.mkdir(parents=True)
        fake_matlab_dir.mkdir(parents=True)

        consumer_file = src_dir / "consumer.m"
        helper_file = src_dir / "makeConfig.m"
        consumer_file.write_bytes(consumer_src.encode("utf-8"))
        helper_file.write_bytes(helper_v0.encode("utf-8"))

        fixture_path = scenario_dir / "fixture.json"
        stats_path = scenario_dir / "stats.json"
        fixture_payload = {
            "workspaceRootUri": repo_root.as_uri(),
            "indexWorkspace": True,
            "consumer": {
                "uri": consumer_file.as_uri(),
                "source": consumer_src,
                **({"replacementOnResolve": consumer_src.replace("cfg.value", "cfg.other")} if replace_target else {}),
            },
            "helper": {
                "symbolName": "makeConfig",
                "uri": helper_file.as_uri(),
                "initial": {"tag": "v0", "source": helper_v0},
                "revisionsOnResolve": scenario["revisions_on_resolve"],
                "continuousInvalidation": scenario["continuous_invalidation"],
            },
        }
        fixture_path.write_text(json.dumps(fixture_payload), encoding="utf-8")

        launcher_path = scenario_dir / "launch_field_analysis_stdio_harness.cjs"
        launcher_source = (
            "'use strict';\n"
            "const { createRequire } = require('node:module');\n"
            f"const serverRequire = createRequire({json.dumps(str(server_package_json))});\n"
            "serverRequire('tsx/cjs');\n"
            f"const {{ startFieldAnalysisStdioHarness }} = serverRequire({json.dumps(str(stdio_harness))});\n"
            "startFieldAnalysisStdioHarness({\n"
            f"  fixturePath: {json.dumps(str(fixture_path))},\n"
            f"  statsPath: {json.dumps(str(stats_path))},\n"
            "});\n"
        )
        launcher_path.write_text(launcher_source, encoding="utf-8")

        ls = MatlabLanguageServer(
            LanguageServerConfig(ls_id=LanguageServerId.MATLAB),
            str(repo_root),
            SolidLSPSettings(
                ls_specific_settings={
                    LanguageServerId.MATLAB: {
                        "server_script": str(launcher_path),
                        "matlab_path": str(fake_matlab_dir),
                        "index_workspace": True,
                    }
                }
            ),
        )

        caught_exc: Exception | None = None
        result: FieldPathUsagesResult | StructShapeResult | None = None
        try:
            ls.start()
            try:
                if operation == "field_path":
                    result = ls.request_field_path_usages_with_status(_capture_target(ls, "src/consumer.m", 2, 10))
                else:
                    result = ls.request_struct_shape_with_status(_capture_target(ls, "src/consumer.m", 1, 0), max_depth=requested_depth)
            except Exception as exc:
                caught_exc = exc
        finally:
            ls.stop()

        assert ls.server_started is False
        assert ls._protocol_session is None
        assert not ls.server_ready.is_set()
        assert not ls.server.is_running()

        stats = json.loads(stats_path.read_text(encoding="utf-8"))
        stats_summary = json.dumps(stats, sort_keys=True)

        assert stats["didOpenUris"] == []
        assert stats["rpcCounts"][method_name] == 1, (
            f"Scenario {scenario['name']!r}: expected 1 {method_name} RPC, got {stats['rpcCounts'][method_name]}; stats={stats_summary}"
        )
        assert stats["totalCustomRpcCount"] == 1, (
            f"Scenario {scenario['name']!r}: expected 1 total custom RPC, got {stats['totalCustomRpcCount']}; stats={stats_summary}"
        )
        assert stats["preparationPasses"] == scenario["expected_passes"], (
            f"Scenario {scenario['name']!r}: expected {scenario['expected_passes']} preparation passes, "
            f"got {stats['preparationPasses']}; stats={stats_summary}"
        )
        if scenario["expected_status"] == "complete":
            assert caught_exc is None, f"Unexpected exception {caught_exc!r}; stats={stats_summary}"
            assert result is not None
            assert result.status == "complete", f"Scenario {scenario['name']!r}: expected complete, got {result!r}"
            if operation == "field_path":
                assert isinstance(result, FieldPathUsagesResult)
                assert result.query is not None
                assert result.query.canonical_path == "value"
                assert any(
                    item.relative_path is not None
                    and item.relative_path.replace("\\", "/") == "src/makeConfig.m"
                    and item.range["start"]["line"] == scenario["expected_producer_line"]
                    for item in result.producers.items
                ), (
                    f"Scenario {scenario['name']!r}: missing expected producer line {scenario['expected_producer_line']}; items={result.producers.items!r}"
                )
                assert any(
                    item.relative_path is not None
                    and item.relative_path.replace("\\", "/") == "src/consumer.m"
                    and item.range["start"]["line"] == 2
                    for item in result.readers.items
                ), f"Scenario {scenario['name']!r}: missing consumer reader; items={result.readers.items!r}"
            else:
                assert isinstance(result, StructShapeResult)
                assert result.query is not None
                assert result.query.root_variable == "cfg"
                assert result.max_depth == requested_depth
                assert scenario["expected_field"] in result.fields, (
                    f"Scenario {scenario['name']!r}: expected field {scenario['expected_field']!r} in {list(result.fields)!r}"
                )
                assert scenario["forbidden_field"] not in result.fields, (
                    f"Scenario {scenario['name']!r}: stale field {scenario['forbidden_field']!r} leaked into {list(result.fields)!r}"
                )
                assert "value" in result.fields
                assert any(
                    site.range["start"]["line"] == scenario["expected_producer_line"] for site in result.fields["value"].producers
                ), f"Scenario {scenario['name']!r}: missing fresh producer line for 'value': {result.fields['value'].producers!r}"
        else:
            assert isinstance(caught_exc, SolidLSPException), stats_summary
            assert isinstance(caught_exc.cause, LSPError)
            assert caught_exc.cause.code == LSPErrorCodes.ContentModified
            assert stats["outcomes"][0]["errorCode"] == int(LSPErrorCodes.ContentModified)
            if replace_target:
                assert [change["revisionTag"] for change in stats["committedSourceChanges"]] == ["target"]
            else:
                assert len(stats["committedSourceChanges"]) == 2, stats_summary


def test_runtime_matlab_field_path_attempt_budget(tmp_path: pathlib.Path) -> None:
    """Exercise the real Python adapter, JSON-RPC transport, and TypeScript FieldPathProvider for field-path usages."""
    _run_paired_field_analysis_budget_scenarios("field_path", tmp_path)


def test_runtime_matlab_struct_shape_attempt_budget(tmp_path: pathlib.Path) -> None:
    """Exercise the real Python adapter, JSON-RPC transport, and TypeScript FieldPathProvider for struct shape."""
    _run_paired_field_analysis_budget_scenarios("struct_shape", tmp_path)


def test_runtime_matlab_field_path_target_revision(tmp_path: pathlib.Path) -> None:
    """A field selection cannot move to a replacement source during analysis."""
    _run_paired_field_analysis_budget_scenarios("field_path", tmp_path, replace_target=True)


def test_runtime_matlab_struct_shape_target_revision(tmp_path: pathlib.Path) -> None:
    """A struct selection cannot move to a replacement source during analysis."""
    _run_paired_field_analysis_budget_scenarios("struct_shape", tmp_path, replace_target=True)
