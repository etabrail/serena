"""Behavioral contract and paired attempt-budget tests for MATLAB field analysis."""

from __future__ import annotations

import hashlib
import json
import logging
import pathlib
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any, Literal, cast
from unittest.mock import MagicMock, Mock, patch

import pytest

from solidlsp.field_analysis import FieldPathUsagesResult, StructShapeFieldNode, StructShapeResult, StructShapeSiteMode
from solidlsp.language_servers.matlab_language_server import (
    MATLAB_ANALYSIS_PROTOCOL_VERSION,
    MatlabFieldAnalysisDecoder,
    MatlabLanguageServer,
)
from solidlsp.ls_config import LanguageServerConfig, LanguageServerId
from solidlsp.ls_exceptions import SolidLSPException, StaleSymbolSourceError
from solidlsp.ls_process import LanguageServerInterface, Request
from solidlsp.ls_utils import PathUtils
from solidlsp.lsp_protocol_handler.lsp_types import ErrorCodes, LSPErrorCodes
from solidlsp.lsp_protocol_handler.server import LSPError
from solidlsp.navigation import BoundPositionTarget, NavigationPosition
from solidlsp.settings import SolidLSPSettings
from test.solidlsp.matlab.contract_fixtures import MatlabContractFixture
from test.solidlsp.matlab.contract_stdio import resolve_paired_stdio_server
from test.solidlsp.matlab.field_display_helpers import expand_field_usage_payload

_FieldRequest = Literal["field_path"] | StructShapeSiteMode


@dataclass(frozen=True)
class _FieldBindingScenario:
    """A stable bound-call fixture and its visibility in the paired harness."""

    visibility: Literal["builtin", "direct", "admitted", "hidden", "skipped"]
    persistent: bool = False
    mode: Literal[
        "setfield",
        "constructor",
        "skipped_setfield",
        "zeros",
        "nested_throw",
        "interrupted_guard",
        "assignin",
        "evalin",
        "elseif",
        "case",
        "and",
        "false",
        "mixed",
        "first_case",
        "dynamic",
        "guard_key",
    ] = "setfield"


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
        version=MATLAB_ANALYSIS_PROTOCOL_VERSION,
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


def _field_operation_method(operation: _FieldRequest) -> str:
    return MatlabFieldAnalysisDecoder.USAGES_METHOD if operation == "field_path" else MatlabFieldAnalysisDecoder.SHAPE_METHOD


def _request_field_operation(
    ls: MatlabLanguageServer,
    operation: _FieldRequest,
    target: BoundPositionTarget,
    *,
    max_depth: int = 4,
    include_snippets: bool = False,
) -> FieldPathUsagesResult | StructShapeResult:
    if operation == "field_path":
        return ls.request_field_path_usages_with_status(target, include_snippets=include_snippets)
    return ls.request_struct_shape_with_status(target, max_depth=max_depth, site_mode=operation)


@pytest.mark.parametrize("operation", ["field_path", "sampled", "counts"])
def test_matlab_field_analysis_reports_source_invalidation(
    operation: _FieldRequest,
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
        _request_field_operation(ls, operation, target, max_depth=6)

    assert transport.sent_methods == [_field_operation_method(operation)]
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
    if operation != "field_path":
        expected["maxDepth"] = 6
        expected["siteMode"] = operation
    assert transport.sent_params == [expected]
    assert exc_info.value.cause is error


@pytest.mark.parametrize("operation", ["field_path", "sampled", "counts"])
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
    operation: _FieldRequest,
    case_name: str,
    transport_error: Exception,
    tmp_path: pathlib.Path,
) -> None:
    """Verify non-ContentModified errors propagate with their original causes instead of becoming partial."""
    ls, transport, _ = _make_scripted_adapter(tmp_path, [Request.Result(error=transport_error)])

    with pytest.raises(SolidLSPException) as exc_info:
        line, character = (2, 12) if operation == "field_path" else (0, 9)
        _request_field_operation(ls, operation, _capture_target(ls, "demo.m", line, character), max_depth=6)

    assert transport.sent_methods == [_field_operation_method(operation)], f"Unexpected resend for {case_name}"
    assert exc_info.value.cause is transport_error
    assert exc_info.value.__cause__ is transport_error


@pytest.mark.parametrize("operation", ["field_path", "sampled", "counts"])
@pytest.mark.parametrize("outcome", ["analyzed", "unsupported"])
def test_matlab_field_file_diagnostics(tmp_path: pathlib.Path, operation: _FieldRequest, outcome: str) -> None:
    """Keep coverage when project rules exclude file diagnostics in a second workspace."""
    from serena.repl.api.lsp_api import LspFieldPathUsages, LspFieldPathUsagesRenderer, LspStructShape, LspStructShapeRenderer

    # include both kinds of ignored diagnostic and an admitted failure
    extra = tmp_path / "extra"
    extra.mkdir()
    hidden = extra / "hiddenLarge.m"
    hidden.write_text("v = 1;\n" * 100, encoding="utf-8")
    hidden_failure = extra / "hiddenFailure.m"
    visible = tmp_path / "repo" / "failed.m"
    payload: dict[str, Any] = {
        "outcome": outcome,
        "failedFiles": [visible.as_uri(), hidden_failure.as_uri()],
        "skippedFiles": [hidden.as_uri()],
    }
    ls, _, src = _make_scripted_adapter(tmp_path, [Request.Result(payload=payload)])
    ls._abs_workspace_folders_all.append(str(extra))
    cast(Any, ls).is_ignored_path = Mock(side_effect=lambda path, **kwargs: path in {hidden.name, hidden_failure.name})

    # include only the queried source in the revision table
    dimensions = ["producer", "reader", "existence_check"] if operation == "field_path" else ["produced", "consumed"]
    if outcome == "unsupported":
        payload["reason"] = "Selection is unsupported."
    else:
        payload.update(
            workspaceScope="closed_world_indexed_workspace",
            coverageCauses=[{"kind": kind, "affects": dimensions} for kind in ("failed_files", "skipped_files")],
            sources=[{"uri": src.as_uri(), "lifecycleState": "closed", "rawByteSha256": hashlib.sha256(src.read_bytes()).hexdigest()}],
            query={
                "sourceId": 0,
                "rootVariable": "cfg",
                "segments": ["sentinelField"],
                "range": {"start": {"line": 2, "character": 12}, "end": {"line": 2, "character": 25}},
                "enclosingScope": "demo",
                "origins": [],
            },
            unresolvedCandidateCount=0,
            unresolvedCandidates=[],
        )
        if operation != "counts":
            payload["siteContexts"] = []
        if operation == "field_path":
            payload.update(producers=[], readers=[], existenceChecks=[])
        else:
            payload.update(maxDepth=4, truncatedByDepth=False, fields={})

    # distinguish a dropped diagnostic from a dropped occurrence
    target = _capture_target(ls, "demo.m", 2, 12)
    result = _request_field_operation(ls, operation, target)
    if isinstance(result, FieldPathUsagesResult):
        rendered = LspFieldPathUsages(result, LspFieldPathUsagesRenderer(Mock(), 10_000)).represent()
    else:
        rendered = LspStructShape(result, LspStructShapeRenderer(Mock(), 10_000)).represent()
    assert result.failed_files == [visible.name]
    assert result.skipped_files == []
    assert [(d.kind, d.reason) for d in result.dropped_diagnostics] == [("failed_files", "ignored_path"), ("skipped_files", "ignored_path")]
    assert result.dropped_locations == [] and result.coverage.filtered_occurrence_count == 0
    assert result.status == ("partial" if outcome == "analyzed" else "unsupported")
    if outcome == "analyzed":
        assert [(c.kind, list(c.affects)) for c in result.coverage.causes] == [(k, dimensions) for k in ("failed_files", "skipped_files")]

    warning, body = rendered.split("\n", 1)
    assert "dropped_diagnostics=2" in warning
    assert hidden.name not in rendered and hidden_failure.name not in rendered
    details = json.loads(body)
    assert details["failed_files"] == [visible.name]
    assert details["dropped_diagnostics_count"] == 2
    assert details["dropped_diagnostics"] == [
        {"kind": "failed_files", "reason": "ignored_path", "count": 1},
        {"kind": "skipped_files", "reason": "ignored_path", "count": 1},
    ]
    if outcome == "unsupported":
        assert payload["reason"] not in warning
        assert details["unsupported_reason"] == payload["reason"]


def _check_field_path_coverage(result: FieldPathUsagesResult, size: int) -> None:
    """Check coverage of all candidates and the exact locations retained in the sample."""
    from serena.repl.api.lsp_api import LspFieldPathUsages, LspFieldPathUsagesRenderer

    assert result.status == "partial"
    assert result.producer_status == "complete"
    assert result.reader_status == result.existence_check_status == "partial"
    assert {cause.kind: set(cause.affects) for cause in result.coverage.causes} == {"unresolved_candidates": {"reader", "existence_check"}}
    assert [item.range["start"]["line"] for item in result.producers] == [2]
    # repeated reads share one context and keep all their ranges even above the candidate limit
    assert [item.range["start"]["line"] for item in result.readers] == list(range(3, 44))
    assert result.readers[0].context.expression == "cfg.value"
    assert all(item.context is result.readers[0].context for item in result.readers)
    assert {item.match_role for item in result.readers} == {"exact"}
    assert [item.range["start"]["line"] for item in result.existence_checks] == [44]

    retained = min(size, 40)
    assert result.unresolved_candidate_count == size
    assert result.unresolved_candidates_received == len(result.unresolved_candidates) == retained
    assert result.unresolved_candidates_omitted == size - retained
    assert result.unresolved_candidates_filtered == result.coverage.filtered_occurrence_count == 0
    # a sample of forty readers still leaves the existence check partial
    expected = [("reader", "src/consumer.m", 45 + i) for i in range(size - 1)]
    expected.append(("existence_check", "src/makeConfig.m", 1))
    assert [
        (item.category, pathlib.Path(item.relative_path or "").as_posix(), item.range["start"]["line"])
        for item in result.unresolved_candidates
    ] == expected[:retained]

    answer = LspFieldPathUsages(result, LspFieldPathUsagesRenderer(MagicMock(), 150)).represent()
    assert len(answer) <= 150
    assert answer.startswith("WARNING:")
    assert f"unresolved={size}" in answer
    if size > retained:
        assert f"omitted={size - retained}" in answer


def _struct_shape_coverage_source(size: int) -> tuple[str, int]:
    """Build a source at the candidate or field limit and locate the selected struct."""
    if size < 1024:
        lines = ["function out = consumer(k)", "s = struct();", "s.value = 3;", "out = s.value;"]
        lines.extend(f"v{i} = s.(k);" for i in range(size))
        return "\n".join([*lines, "end", ""]), 3

    # each of the 32 parents contributes its own field and 31 children
    children = ",".join(f"'f{i}',{i}" for i in range(31))
    parents = ",".join(f"'a{i}',{{q}}" for i in range(32))
    if size == 1025:
        parents += ",'z',1"
    lines = ["function out = consumer(k0,k1,k2,k3)", f"q = struct({children});", f"s = struct({parents});"]
    lines.extend(f"s.(k{i}) = {i};" for i in range(4))
    selected_line = len(lines)
    lines.extend(["out = s;", "v = s.(k0);", "end", ""])
    return "\n".join(lines), selected_line


def _check_struct_shape_coverage(result: StructShapeResult, size: int) -> None:
    """Check the reported totals, retained evidence and short answers for the same analysis."""
    from serena.repl.api.lsp_api import LspStructShape, LspStructShapeRenderer

    expected_fields = 1024 if size >= 1024 else 1
    unresolved = 5 if size >= 1024 else size
    assert result.status == "partial"
    assert result.field_count == expected_fields
    assert result.truncated_by_field_limit is (size == 1025)
    assert result.unresolved_candidate_count == unresolved
    assert len(result.unresolved_candidates) == min(unresolved, 40)

    # check both answer budgets independently of the retained evidence sample
    agent = MagicMock()
    for budget in (150, 200):
        answer = LspStructShape(result, LspStructShapeRenderer(agent, budget)).represent()
        assert len(answer) <= budget
        assert answer.startswith("WARNING:")
        assert f"fields={expected_fields}" in answer
        assert f"unresolved={unresolved}" in answer
        if unresolved > 40:
            assert f"omitted={unresolved - 40}" in answer
        if size == 1025:
            assert "field_limit=true" in answer


_SiteCase = Literal["flat1024", "flat1025", "assignments420", "assignments", "excluded_helper", "nested_prefix"]


def _site_source(case: _SiteCase) -> str:
    """Construct a wide shape with either shared or distinct producer contexts."""
    if case == "nested_prefix":
        return (
            "function cfg = consumer()\n"
            "cfg = struct();\n"
            "cfg.radio = struct('channel', struct('gain', 1));\n"
            "v = cfg.radio.channel.gain;\n"
            "end\n"
        )
    if case in ("assignments420", "assignments"):
        count = 420 if case == "assignments420" else 500
        body = "cfg = struct();\n" + "\n".join(f"cfg.field{i} = {i};" for i in range(count))
    else:
        count = 1025 if case == "flat1025" else 1024
        args = ", ".join(f"'field{i}', {i}" for i in range(count))
        # exercise UTF-16 offsets following a non-BMP value in the same constructor
        if case == "flat1025":
            args = args.replace("'field0', 0", "'field0', '\U0001f680'")
        body = f"cfg = struct({args});"
    return f"function cfg = consumer()\n{body}\nend\n"


def _check_site_contexts(result: StructShapeResult, case: _SiteCase, source: str) -> None:
    """Check exact locations and resolve displayed references after local filtering."""
    from serena.repl.api.lsp_api import LspStructShape, LspStructShapeRenderer

    # 420 distinct assignments with UTF-16 columns stay compact enough to retain every site
    budget = 250_000 if case == "assignments" else 160_000 if case == "assignments420" else 320_000 if case.startswith("flat") else 150_000
    answer = LspStructShape(result, LspStructShapeRenderer(MagicMock(), budget)).represent()
    assert len(answer) <= budget
    assert answer.startswith("WARNING:") == (result.status == "partial")
    body = answer.split("\n", 1)[1] if result.status == "partial" else answer
    assert body.startswith("{"), answer[:200]
    rendered = json.loads(body)
    sampled = result.site_mode == "sampled"
    assert ("site_contexts" in rendered) == sampled
    contexts = rendered.get("site_contexts", [])

    # paths start at the selected substructure and include each nested field once
    if case == "nested_prefix":
        assert result.query is not None
        assert result.query.segments == ("radio",)
        assert rendered["query"]["segments"] == ["radio"]
        assert result.query.display_path == "radio"
        assert result.field_count == rendered["field_count"] == 2
        channel = result.fields["channel"]
        gain = channel.children["gain"]
        assert (channel.name, channel.path) == ("channel", "channel")
        assert (gain.name, gain.path) == ("gain", "channel.gain")
        assert rendered["fields"]["channel"]["children"]["gain"]["producer_count"] == gain.producer_count == 1
        return

    # only the retained reader contributes to the displayed table
    if case == "excluded_helper":
        assert (result.status, result.produced_status, result.consumed_status) == ("partial", "partial", "complete")
        assert rendered["filtered_occurrence_count"] == 2
        assert rendered["fields"]["value"]["reader_count"] == 1
        assert rendered.get("dropped_locations_count", 0) == (2 if sampled else 0)
        if sampled:
            assert len(contexts) == 1
            assert contexts[0]["relative_path"].replace("\\", "/") == "src/consumer.m"
            assert rendered["fields"]["value"]["readers"] == [{"context_id": 0, "line": 2, "character": 10}]
        return

    field_count = 420 if case == "assignments420" else 500 if case == "assignments" else 1024
    assert result.field_count == len(rendered["fields"]) == field_count
    assert result.truncated_by_field_limit is (case == "flat1025")
    assert result.status == ("partial" if case == "flat1025" else "complete")
    if case == "flat1025":
        assert "field_limit=true" in answer.split("\n", 1)[0]
    separate_writes = case in ("assignments420", "assignments")
    if sampled:
        assert len(contexts) == (field_count if separate_writes else 1)
    lines = source.splitlines()
    for name, field in result.fields.items():
        assert field.name == field.path == name
        assert rendered["fields"][name]["producer_count"] == field.producer_count == 1
        if not sampled:
            assert field.producers == []
            assert "producers" not in rendered["fields"][name]
            continue
        (site,) = field.producers
        (ref,) = rendered["fields"][name]["producers"]
        context = contexts[ref["context_id"]]
        assert context["expression"] == site.context.expression
        if separate_writes:
            line = int(name.removeprefix("field")) + 2
            assert ref["line"] == site.range["start"]["line"] == line
            assert ref["character"] == site.range["start"]["character"]
            assert context["expression"] == lines[line].rstrip(";")
        else:
            start = lines[1].index(f"'{name}'") + 1
            column = len(lines[1][:start].encode("utf-16-le")) // 2
            assert ref == {"context_id": 0, "line": 1, "character": column}
            assert context["expression"] == lines[1][6:-1]
            assert site.range == {"start": {"line": 1, "character": column}, "end": {"line": 1, "character": column + len(name)}}


_HelperRead = Literal["dynamic", "literal"]
_WorkspaceCause = Literal["workspace_discovery", "release_unavailable"]


@dataclass(frozen=True)
class _FieldCoverageCase:
    """One excluded helper read with or without an independent workspace limitation."""

    read: _HelperRead
    cause: _WorkspaceCause | None = None

    def check(self, result: FieldPathUsagesResult | StructShapeResult) -> None:
        from serena.repl.api.lsp_api import LspFieldPathUsages, LspFieldPathUsagesRenderer, LspStructShape, LspStructShapeRenderer

        # distinguish filtered unresolved evidence from a filtered known occurrence
        unresolved = int(self.read == "dynamic")
        assert result.status == "partial"
        assert result.failed_files == result.skipped_files == []
        assert result.unresolved_candidate_count == result.unresolved_candidates_received == unresolved
        assert result.unresolved_candidates_filtered == unresolved
        assert result.unresolved_candidates_omitted == 0
        assert result.unresolved_candidates == []
        assert result.coverage.filtered_occurrence_count == 1 - unresolved
        # a filtered unresolved example still has a location in either mode
        counts_only = isinstance(result, StructShapeResult) and result.site_mode == "counts"
        assert len(result.dropped_locations) == (unresolved if counts_only else 1)

        # a filtered helper affects only reads unless workspace coverage is also incomplete
        other_status = "complete" if self.cause is None else "partial"
        if isinstance(result, FieldPathUsagesResult):
            workspace_dimensions = {"producer", "reader", "existence_check"}
            read_dimension = "reader"
            assert result.reader_status == "partial"
            assert result.producer_status == result.existence_check_status == other_status
        else:
            workspace_dimensions = {"produced", "consumed"}
            read_dimension = "consumed"
            assert result.consumed_status == "partial"
            assert result.produced_status == other_status
        expected_causes: dict[str, set[str]] = {}
        if self.cause is not None:
            expected_causes[self.cause] = workspace_dimensions
        if unresolved:
            expected_causes["unresolved_candidates"] = {read_dimension}
        assert {cause.kind: set(cause.affects) for cause in result.coverage.causes} == expected_causes

        # an extra unresolved-candidate cause makes the per-file summary longer
        summary_budget = 700 if unresolved else 600
        for budget in (60, 500, summary_budget, 10_000):
            if isinstance(result, FieldPathUsagesResult):
                answer = LspFieldPathUsages(result, LspFieldPathUsagesRenderer(MagicMock(), budget)).represent()
            else:
                answer = LspStructShape(result, LspStructShapeRenderer(MagicMock(), budget)).represent()
            assert len(answer) <= budget
            assert answer.startswith("WARNING:")
            assert "makeConfig" not in answer and "cfg.(key)" not in answer and "privateScan" not in answer
            if budget >= 500 and self.cause is not None:
                assert self.cause in answer
            if "\n" not in answer:
                assert budget < summary_budget, answer
                assert f"unresolved={unresolved}" in answer
                assert ("filtered=1" if unresolved else "filtered_sites=1") in answer
            else:
                body = json.loads(answer.rsplit("\n", 1)[1])
                assert body["unresolved_candidate_count"] == body["unresolved_candidates_filtered"] == unresolved
                assert body["filtered_occurrence_count"] == 1 - unresolved
                assert {cause["kind"]: set(cause["affects"]) for cause in body["coverage_causes"]} == expected_causes


@dataclass(frozen=True)
class _ShapeCounts:
    """Confirmed sites in the caller and a helper before example selection."""

    kind: Literal["read", "check", "producer", "nested"]
    local: int
    helper: int
    mode: Literal["excluded", "first", "admitted", "stale"] = "excluded"
    dot_folder: bool = False

    @property
    def exclude_helper(self) -> bool:
        return self.mode in ("excluded", "first")

    def sources(self) -> tuple[str, str]:
        if self.kind == "producer":
            # four alternative definitions reach the same field
            return (
                "function out = consumer(key)\ncfg = makeConfig(key);\nout = cfg.value;\nend\n",
                "function cfg = makeConfig(key)\ncfg = struct();\n"
                "if key == 1\n cfg.value = 1;\nelseif key == 2\n cfg.value = 2;\n"
                "elseif key == 3\n cfg.value = 3;\nelse\n cfg.value = 4;\nend\nend\n",
            )
        constructor = "struct('value', 10)"
        expression = "isfield(cfg, 'value')" if self.kind == "check" else "cfg.value"
        if self.kind == "nested":
            constructor = f"struct('inner', {constructor})"
            expression = "cfg.inner.value"
        statement = f"out = {expression};\n"
        return (
            f"function out = consumer(key)\ncfg = {constructor};\n" + statement * self.local + "out = makeConfig(cfg, key);\nend\n",
            "function out = makeConfig(cfg, key)\n" + statement * self.helper + "end\n",
        )

    def _check_wire(self, data: dict[str, Any], site_mode: StructShapeSiteMode) -> None:
        """Check the partition for the selected field before Serena applies project policy."""
        sampled = site_mode == "sampled"
        assert ("siteContexts" in data) == sampled
        fields = data["fields"]
        if self.kind == "nested":
            fields = fields["inner"]["children"]
        node = fields["value"]
        if sampled:
            expected_site_keys = {"producers", "existenceChecks" if self.kind == "check" else "readers"}
            assert {key for key in ("producers", "readers", "existenceChecks") if key in node} == expected_site_keys
            if self.mode == "stale":
                assert all(context["sourceId"] == 0 for context in data["siteContexts"])
            return
        assert all(key not in node for key in ("producers", "readers", "existenceChecks"))

        # each source contributes all occurrences of the requested role
        role = {"producer": "producers", "check": "existenceChecks"}.get(self.kind, "readers")
        rows = node["omittedBySource"]
        uris = [data["sources"][row["sourceId"]]["uri"] for row in rows]
        assert uris == sorted(uris)
        observed = {
            pathlib.Path(PathUtils.uri_to_path(uri)).name: row.get(role, 0) for uri, row in zip(uris, rows, strict=True) if row.get(role, 0)
        }
        expected = {"makeConfig.m": self.helper}
        if self.local:
            expected["consumer.m"] = self.local
        assert observed == expected

    def request(self, ls: MatlabLanguageServer, helper_file: pathlib.Path, site_mode: StructShapeSiteMode) -> StructShapeResult:
        target = _capture_target(ls, "src/consumer.m", 1, 0)
        send = ls.server.send_request

        def deliver(method: str, params: dict[str, Any] | None = None) -> object:
            payload = send(method, params)
            if method == "matlab/structShapeWithStatus":
                assert params is not None and params["siteMode"] == site_mode
                self._check_wire(cast(dict[str, Any], payload), site_mode)
                if self.mode == "stale":
                    # change a source that contributes a count and no sampled site
                    helper_file.write_bytes(helper_file.read_bytes().replace(b"cfg.value", b"cfg.other"))
            return payload

        with patch.object(ls.server, "send_request", deliver):
            return ls.request_struct_shape_with_status(target, site_mode=site_mode)

    def check(self, result: StructShapeResult) -> None:
        from serena.repl.api.lsp_api import LspStructShape, LspStructShapeRenderer

        excluded = self.helper if self.exclude_helper else 0
        expected = "partial" if excluded else "complete"
        assert result.status == expected
        assert result.coverage.filtered_occurrence_count == excluded
        assert result.coverage.causes == ()
        assert result.produced_status == (expected if self.kind == "producer" else "complete")
        assert result.consumed_status == ("complete" if self.kind == "producer" else expected)
        fields = result.fields
        if self.kind == "nested":
            assert fields["inner"].status == expected
            fields = fields["inner"].children
        node = fields["value"]
        assert node.status == expected
        if self.kind == "producer":
            total, sites, limit = node.producer_count, node.producers, 3
        elif self.kind == "check":
            total, sites, limit = node.existence_check_count, node.existence_checks, 2
        else:
            total, sites, limit = node.reader_count, node.readers, 3
        assert total == self.local + self.helper
        if result.site_mode == "counts":
            limit = 0
        dropped = min(excluded, limit if self.mode == "first" else max(0, limit - self.local))
        assert len(result.dropped_locations) == dropped
        assert len(sites) == min(limit, total) - dropped

        # distinguish all excluded occurrences from rejected examples in the answer
        answer = LspStructShape(result, LspStructShapeRenderer(MagicMock(), 10_000)).represent()
        assert answer.startswith("WARNING:") == bool(excluded)
        rendered = json.loads(answer.rsplit("\n", 1)[-1])
        assert rendered["filtered_occurrence_count"] == excluded
        assert rendered.get("dropped_locations_count", 0) == dropped
        assert ("site_contexts" in rendered) == (result.site_mode == "sampled")
        if excluded:
            assert all(drop.reason == "ignored_path" for drop in result.dropped_locations)
            assert all("makeConfig.m" not in ctx["relative_path"] for ctx in rendered.get("site_contexts", []))


def _request_resolved_throw_analysis(
    ls: MatlabLanguageServer,
    operation: _FieldRequest,
    consumer_file: pathlib.Path,
) -> FieldPathUsagesResult | StructShapeResult:
    """Check consumer revision evidence before Serena decodes a resolved-throw result."""
    method_name = "matlab/fieldPathUsagesWithStatus" if operation == "field_path" else "matlab/structShapeWithStatus"
    send = ls.server.send_request

    def deliver(method: str, params: dict[str, Any] | None = None) -> object:
        payload = send(method, params)
        if method == method_name:
            data = cast(dict[str, Any], payload)
            consumer_id = next(
                index for index, source in enumerate(data["sources"]) if pathlib.Path(PathUtils.uri_to_path(source["uri"])) == consumer_file
            )
            consumer_source = data["sources"][consumer_id]
            assert consumer_source["lifecycleState"] == "closed"
            assert consumer_source["rawByteSha256"] == hashlib.sha256(consumer_file.read_bytes()).hexdigest()
            if operation == "counts":
                assert "siteContexts" not in data
            else:
                assert data["siteContexts"]
                assert {context["sourceId"] for context in data["siteContexts"]} == {consumer_id}
        return payload

    with patch.object(ls.server, "send_request", deliver):
        line, character = (6, 6) if operation == "field_path" else (6, 4)
        return _request_field_operation(ls, operation, _capture_target(ls, "src/consumer.m", line, character))


_SiteExpectation = tuple[int, int] | tuple[int, int, bool]


@dataclass(frozen=True)
class _StableCoverageExpectation:
    """Coverage assertions shared by operations or overridden on one projection."""

    status: Literal["complete", "partial"] | None = None
    unresolved_count: int | None = None
    unresolved_kind: str | None = None
    unresolved_category: Literal["producer", "reader", "existence_check", "all"] | None = None
    expect_unresolved: bool | None = None
    coverage_cause: str | None = None
    empty_coverage: bool | None = None


@dataclass(frozen=True)
class _StableUsageExpectation(_StableCoverageExpectation):
    """Expected usage-projection evidence for one stable paired fixture."""

    verify_snippets: bool = False
    producers: tuple[_SiteExpectation, ...] | None = None
    readers: tuple[_SiteExpectation, ...] | None = None
    checks: tuple[_SiteExpectation, ...] | None = None
    forbidden_producer_line: int | None = None
    producer_path: str | None = None
    producer_snippet: str | None = None
    reader_path: str | None = None
    reader_snippet: str | None = None
    rendered_reader_columns: tuple[int, ...] | None = None
    rendered_unresolved_columns: tuple[int, ...] | None = None
    rendered_query_character: int | None = None


@dataclass(frozen=True)
class _StableShapeExpectation(_StableCoverageExpectation):
    """Expected struct-shape evidence for both sampled and counts modes."""

    field_name: str = "x"
    fields: frozenset[str] | None = frozenset({"x"})
    produced: Literal["always", "conditional", "never"] | None = None
    consumed: Literal["required", "optional", "never"] | None = None
    producer_count: int | None = None
    reader_count: int | None = None
    check_count: int | None = None
    producers: tuple[_SiteExpectation, ...] | None = None
    readers: tuple[_SiteExpectation, ...] | None = None
    checks: tuple[_SiteExpectation, ...] | None = None
    forbidden_producer_line: int | None = None
    rendered_reader_columns: tuple[int, ...] | None = None
    rendered_unresolved_columns: tuple[int, ...] | None = None
    rendered_query_character: int | None = None


@dataclass(frozen=True)
class _StableFieldExpectation:
    """Immutable shared coverage plus distinct usage and shape expectations."""

    coverage: _StableCoverageExpectation = _StableCoverageExpectation(status="complete")
    usage: _StableUsageExpectation = _StableUsageExpectation()
    shape: _StableShapeExpectation = _StableShapeExpectation()
    filtered_occurrences: int = 0
    additional_shapes: tuple[_StableShapeExpectation, ...] = ()

    def __post_init__(self) -> None:
        shared = self.coverage
        resolved_usage = replace(
            self.usage,
            status=self.usage.status or shared.status,
            unresolved_count=self.usage.unresolved_count if self.usage.unresolved_count is not None else shared.unresolved_count,
            unresolved_kind=self.usage.unresolved_kind or shared.unresolved_kind,
            unresolved_category=self.usage.unresolved_category or shared.unresolved_category,
            expect_unresolved=self.usage.expect_unresolved if self.usage.expect_unresolved is not None else shared.expect_unresolved,
            coverage_cause=self.usage.coverage_cause or shared.coverage_cause,
            empty_coverage=self.usage.empty_coverage if self.usage.empty_coverage is not None else shared.empty_coverage,
        )
        resolved_shape = replace(
            self.shape,
            status=self.shape.status or shared.status,
            unresolved_count=self.shape.unresolved_count if self.shape.unresolved_count is not None else shared.unresolved_count,
            unresolved_kind=self.shape.unresolved_kind or shared.unresolved_kind,
            unresolved_category=self.shape.unresolved_category or shared.unresolved_category,
            expect_unresolved=self.shape.expect_unresolved if self.shape.expect_unresolved is not None else shared.expect_unresolved,
            coverage_cause=self.shape.coverage_cause or shared.coverage_cause,
            empty_coverage=self.shape.empty_coverage if self.shape.empty_coverage is not None else shared.empty_coverage,
        )
        object.__setattr__(self, "usage", resolved_usage)
        object.__setattr__(self, "shape", resolved_shape)


@dataclass(frozen=True)
class _SharedFieldScenario:
    """A server-owned input and an independent client-side behavior contract."""

    fixture_id: str
    expected: _StableFieldExpectation


@dataclass(frozen=True)
class _StableFieldScenario:
    """Complete source, binding, selection and evidence for one stable paired fixture."""

    visibility: Literal["builtin", "direct", "admitted", "hidden", "skipped"]
    consumer_source: str
    helper_name: str
    helper_source: str
    usage_position: tuple[int, int]
    shape_position: tuple[int, int]
    expected: _StableFieldExpectation


_STOP_HELPER = "function b = fail()\nerror('stop');\nend\n"
_NESTED_STOP_HELPER = "function fail()\nv = (false || false) || stop();\nend\nfunction stop()\nerror('stop');\nend\n"


def _make_reachability_expectation(
    *,
    usage_producers: tuple[_SiteExpectation, ...] = ((1, 12, False),),
    usage_readers: tuple[_SiteExpectation, ...] = (),
    usage_checks: tuple[_SiteExpectation, ...] = (),
    shape_producers: tuple[_SiteExpectation, ...] | None = None,
    shape_readers: tuple[_SiteExpectation, ...] | None = None,
    shape_checks: tuple[_SiteExpectation, ...] | None = None,
    produced: Literal["always", "conditional", "never"] = "always",
    consumed: Literal["required", "optional", "never"] = "never",
    status: Literal["complete", "partial"] = "complete",
    unresolved_count: int | None = None,
    shape_status: Literal["complete", "partial"] | None = None,
    shape_unresolved_count: int | None = None,
    unresolved_kind: str | None = None,
    expect_unresolved: bool = True,
    coverage_cause: str | None = None,
    usage_unresolved_category: Literal["producer", "reader", "existence_check", "all"] | None = None,
    rendered_reader_columns: tuple[int, ...] | None = None,
    rendered_unresolved_columns: tuple[int, ...] | None = None,
    rendered_usage_query_character: int | None = None,
    rendered_shape_query_character: int | None = None,
    additional_shapes: tuple[_StableShapeExpectation, ...] = (),
) -> _StableFieldExpectation:
    """Own independent usage and shape assertions for one stable source fixture."""
    s_producers = usage_producers if shape_producers is None else shape_producers
    s_readers = usage_readers if shape_readers is None else shape_readers
    s_checks = usage_checks if shape_checks is None else shape_checks
    return _StableFieldExpectation(
        coverage=_StableCoverageExpectation(
            status=status,
            unresolved_count=unresolved_count,
            unresolved_kind=unresolved_kind,
            expect_unresolved=expect_unresolved,
            coverage_cause=coverage_cause,
            empty_coverage=status == "complete",
        ),
        usage=_StableUsageExpectation(
            status=status,
            unresolved_count=unresolved_count,
            unresolved_category=usage_unresolved_category,
            verify_snippets=True,
            producers=usage_producers,
            readers=usage_readers,
            checks=usage_checks,
            rendered_reader_columns=rendered_reader_columns,
            rendered_unresolved_columns=rendered_unresolved_columns,
            rendered_query_character=rendered_usage_query_character,
        ),
        shape=_StableShapeExpectation(
            status=shape_status or status,
            unresolved_count=shape_unresolved_count if shape_unresolved_count is not None else unresolved_count,
            empty_coverage=(shape_status or status) == "complete",
            fields=frozenset({"x", *(field.field_name for field in additional_shapes)}),
            produced=produced,
            consumed=consumed,
            producer_count=len(s_producers),
            reader_count=len(s_readers),
            check_count=len(s_checks),
            producers=s_producers,
            readers=s_readers,
            checks=s_checks,
            rendered_reader_columns=rendered_reader_columns,
            rendered_unresolved_columns=rendered_unresolved_columns,
            rendered_query_character=rendered_shape_query_character,
        ),
        additional_shapes=additional_shapes,
    )


def _make_reachability_scenario(
    consumer_source: str,
    *,
    helper_source: str = _STOP_HELPER,
    usage_position: tuple[int, int] = (1, 12),
    shape_position: tuple[int, int] = (1, 0),
    usage_producers: tuple[_SiteExpectation, ...] = ((1, 12, False),),
    usage_readers: tuple[_SiteExpectation, ...] = (),
    usage_checks: tuple[_SiteExpectation, ...] = (),
    shape_producers: tuple[_SiteExpectation, ...] | None = None,
    shape_readers: tuple[_SiteExpectation, ...] | None = None,
    shape_checks: tuple[_SiteExpectation, ...] | None = None,
    produced: Literal["always", "conditional", "never"] = "always",
    consumed: Literal["required", "optional", "never"] = "never",
    rendered_reader_columns: tuple[int, ...] | None = None,
) -> _StableFieldScenario:
    """Construct one immutable paired reachability scenario with independent usage and shape contracts."""
    return _StableFieldScenario(
        "admitted",
        consumer_source,
        "fail",
        helper_source,
        usage_position,
        shape_position,
        _make_reachability_expectation(
            usage_producers=usage_producers,
            usage_readers=usage_readers,
            usage_checks=usage_checks,
            shape_producers=shape_producers,
            shape_readers=shape_readers,
            shape_checks=shape_checks,
            produced=produced,
            consumed=consumed,
            rendered_reader_columns=rendered_reader_columns,
        ),
    )


def _load_shared_field_scenario(shared: _SharedFieldScenario) -> _StableFieldScenario:
    """Load one selected server fixture at test execution, never during pytest collection."""
    server_repo = resolve_paired_stdio_server("field").repo
    fixtures = MatlabContractFixture.FIELD_ANALYSIS.load(server_repo)["cases"]
    fixture = next((case for case in fixtures if case["id"] == shared.fixture_id), None)
    assert fixture is not None, f"Missing shared field fixture {shared.fixture_id}"
    helper = fixture.get("helper")
    return _StableFieldScenario(
        cast(Literal["builtin", "direct", "admitted", "hidden", "skipped"], fixture["visibility"]),
        fixture["source"],
        helper["name"] if helper is not None else "fail",
        helper["source"] if helper is not None else _STOP_HELPER,
        tuple(fixture["usagePosition"]),
        tuple(fixture["shapePosition"]),
        shared.expected,
    )


def _make_stable_field_scenario(case: _FieldBindingScenario) -> _StableFieldScenario:
    """Define each stable fixture once instead of distributing it across runner branches."""
    visibility = case.visibility
    usage_position = (3, 6)
    shape_position = (3, 4)
    if case.persistent:
        return _StableFieldScenario(
            visibility,
            "function v = consumer()\npersistent s\nif isempty(s)\n    error('hi');\n    s = struct('x',1);\nend\nv = s.x;\nend\n",
            "error",
            "function error(msg)\ndisp(msg);\nend\n",
            (6, 6),
            (6, 4),
            _StableFieldExpectation(
                _StableCoverageExpectation(status="complete", empty_coverage=True),
                usage=_StableUsageExpectation(producers=((4, 16),), readers=((6, 6),)),
                shape=_StableShapeExpectation(
                    produced="always",
                    producer_count=1,
                    reader_count=1,
                    producers=((4, 16),),
                    readers=((6, 6),),
                ),
            ),
        )

    mode = case.mode
    if mode == "constructor":
        value = "s.x" if visibility == "direct" else "copy(s)"
        readers = () if visibility == "hidden" else ((1, 6),) if visibility == "admitted" else ((2, 17),)
        return _StableFieldScenario(
            visibility,
            f"function t = consumer(key)\ns = struct('x',1,'name','new','z',2);\nt = struct(key,{value});\nend\n",
            "unrelated" if visibility == "direct" else "copy",
            "function v = copy(s)\nv = s.x;\nend\n" if visibility != "direct" else "function unrelated()\ndisp('unrelated');\nend\n",
            (1, 12),
            (1, 0),
            _StableFieldExpectation(
                _StableCoverageExpectation(status="partial" if visibility == "hidden" else "complete"),
                usage=_StableUsageExpectation(
                    readers=readers,
                    reader_path="src/private/copy.m" if visibility == "admitted" else None,
                    reader_snippet="v = s.x;" if visibility == "admitted" else None,
                ),
                shape=_StableShapeExpectation(
                    fields=None,
                    consumed="required",
                    reader_count=1,
                    readers=readers,
                ),
                filtered_occurrences=1 if visibility == "hidden" else 0,
            ),
        )

    if mode in {"setfield", "skipped_setfield"}:
        selected = "x" if mode == "setfield" else "y"
        hidden = visibility == "hidden"
        producers = () if hidden else ((1, 2),) if visibility == "admitted" else ((1, 12),)
        return _StableFieldScenario(
            visibility,
            f"function v = consumer()\ns = struct('x',1);\ns = setfield(s,'y',2);\nv = s.{selected};\nend\n",
            "setfield" if visibility != "builtin" else "unrelated",
            "function s = setfield(s,key,val)\ns.x = val;\nend\n"
            if visibility != "builtin"
            else "function unrelated()\ndisp('unrelated');\nend\n",
            usage_position,
            shape_position,
            _StableFieldExpectation(
                _StableCoverageExpectation(
                    status="partial" if hidden or mode == "skipped_setfield" else "complete",
                    unresolved_kind="unresolved_call_edge" if mode == "skipped_setfield" else None,
                    coverage_cause="skipped_files" if mode == "skipped_setfield" else None,
                    empty_coverage=mode == "setfield",
                ),
                usage=_StableUsageExpectation(
                    producers=producers if mode == "setfield" else (),
                    readers=((3, 6),) if mode == "setfield" else None,
                    producer_path=(
                        "src/private/setfield.m" if visibility == "admitted" else "src/consumer.m" if visibility == "builtin" else None
                    ),
                    producer_snippet="s.x = val;" if visibility == "admitted" else None,
                ),
                shape=_StableShapeExpectation(
                    field_name=selected,
                    fields=frozenset({"x", "y"}) if mode == "setfield" and visibility == "builtin" else None,
                    produced="always" if mode == "setfield" else None,
                    producer_count=1 if mode == "setfield" else 0,
                    reader_count=1 if mode == "setfield" else None,
                    producers=producers if mode == "setfield" else (),
                    readers=((3, 6),) if mode == "setfield" else None,
                ),
                filtered_occurrences=1 if hidden else 0,
            ),
        )

    if mode == "zeros":
        overridden = visibility == "admitted"
        return _StableFieldScenario(
            visibility,
            "function v = consumer()\ns = struct('x',zeros(1,2));\nv = [s.x];\nend\n",
            "zeros" if overridden else "unrelated",
            "function v = zeros(a,b)\nv = {a,b};\nend\n" if overridden else "function unrelated()\ndisp('unrelated');\nend\n",
            (1, 12),
            (1, 0),
            _StableFieldExpectation(
                _StableCoverageExpectation(
                    status="partial" if overridden else "complete",
                    unresolved_kind="non_scalar_indexing",
                    expect_unresolved=overridden,
                ),
                shape=_StableShapeExpectation(reader_count=1),
            ),
        )

    if mode in {"nested_throw", "interrupted_guard"}:
        interrupted = mode == "interrupted_guard"
        consumer_source = (
            "function v = consumer()\npersistent s\nif isempty(s)\ns = struct('y',1);\nt = setfield(s,'y',mustFail());\ns.y = 3;\nend\nv = s.y;\nend\n"
            if interrupted
            else "function v = consumer(cond)\ns = struct('y',1);\nif cond\nt = setfield(s,'y',mustFail());\ns.y = 3;\nend\nv = s.y;\nend\n"
        )
        forbidden = 5 if interrupted else 4
        return _StableFieldScenario(
            visibility,
            consumer_source,
            "mustFail",
            "function v = mustFail()\nerror('halt');\nend\n",
            (7 if interrupted else 6, 6),
            (7 if interrupted else 6, 4),
            _StableFieldExpectation(
                _StableCoverageExpectation(
                    status="partial" if interrupted else "complete",
                    unresolved_kind="mutated_persistent_storage" if interrupted else None,
                ),
                usage=_StableUsageExpectation(forbidden_producer_line=forbidden),
                shape=_StableShapeExpectation(field_name="y", fields=None, forbidden_producer_line=forbidden),
            ),
        )

    if mode in {"assignin", "evalin"}:
        overridden = visibility == "admitted"
        call = "assignin('caller','cfg',struct('x',99));" if mode == "assignin" else "evalin('caller','cfg.x');"
        return _StableFieldScenario(
            visibility,
            f"function v = consumer()\ncfg = struct('x',1);\nstep();\nv = cfg.x;\nend\nfunction step()\n{call}\nend\n",
            mode if overridden else "unrelated",
            (
                "function varargout = assignin(varargin)\ndisp('ok');\nend\n"
                if mode == "assignin" and overridden
                else "function v = evalin(varargin)\nv = 1;\nend\n"
                if overridden
                else "function unrelated()\ndisp('unrelated');\nend\n"
            ),
            (3, 8),
            (3, 4),
            _StableFieldExpectation(
                _StableCoverageExpectation(
                    status="complete" if overridden else "partial",
                    unresolved_kind="eval_or_assignin_taint",
                    expect_unresolved=not overridden,
                ),
            ),
        )

    throwing_helper = "function r = fail()\nerror('x');\nend\n"
    helper_caller = "function out = consumer(flag)\ns = struct('x',1);\nfail();\nout = s.x;\nend\n"
    if mode in {"elseif", "case"}:
        branch = (
            "if flag\na = 1;\nelseif fail()\na = 0;\nend" if mode == "elseif" else "switch flag\ncase 1\na = 1;\ncase fail()\na = 0;\nend"
        )
        reader = (7, 8) if mode == "elseif" else (8, 8)
        return _StableFieldScenario(
            visibility,
            f"function out = consumer(flag)\ns = struct('x',1);\n{branch}\nout = s.x;\nend\n",
            "fail",
            throwing_helper,
            (1, 12),
            (1, 0),
            _StableFieldExpectation(
                _StableCoverageExpectation(status="complete"),
                usage=_StableUsageExpectation(readers=(reader,)),
                shape=_StableShapeExpectation(consumed="required", reader_count=1, readers=(reader,)),
            ),
        )

    if mode in {"and", "false", "mixed"}:
        expression = {"and": "flag && fail() && s.x", "false": "flag && false && s.x", "mixed": "flag && fail() || s.x"}[mode]
        live = mode == "mixed"
        readers = ((2, 24),) if live else ()
        return _StableFieldScenario(
            visibility,
            f"function out = consumer(flag)\ns = struct('x',1);\nb = {expression};\nout = b;\nend\n",
            "fail",
            throwing_helper,
            (1, 12),
            (1, 0),
            _StableFieldExpectation(
                _StableCoverageExpectation(status="complete"),
                usage=_StableUsageExpectation(readers=readers),
                shape=_StableShapeExpectation(
                    consumed="optional" if live else "never",
                    reader_count=1 if live else 0,
                    readers=readers,
                ),
            ),
        )

    if mode in {"first_case", "dynamic"}:
        helper = (
            "function fail()\na = struct();\nswitch 1\ncase stop()\nz=0;\nend\nend\nfunction k = stop()\nerror('x');\nend\n"
            if mode == "first_case"
            else "function fail()\na = struct();\na.(stop()) = 4;\nend\nfunction k = stop()\nerror('x');\nend\n"
        )
        return _StableFieldScenario(
            visibility,
            helper_caller,
            "fail",
            helper,
            (1, 12),
            (1, 0),
            _StableFieldExpectation(
                _StableCoverageExpectation(status="complete"),
                usage=_StableUsageExpectation(readers=()),
                shape=_StableShapeExpectation(consumed="never", reader_count=0, readers=()),
            ),
        )

    if mode == "guard_key":
        return _StableFieldScenario(
            visibility,
            "function out = consumer()\npersistent s\nif isempty(s)\ns = struct('x',1);\na = struct();\na.(fail()) = 1;\ns.x = 3;\nend\nout = s.x;\nend\n",
            "fail",
            throwing_helper,
            (8, 8),
            (8, 6),
            _StableFieldExpectation(
                _StableCoverageExpectation(status="partial", unresolved_kind="mutated_persistent_storage"),
                usage=_StableUsageExpectation(producers=(), forbidden_producer_line=6),
                shape=_StableShapeExpectation(
                    produced="never",
                    producer_count=0,
                    producers=(),
                    forbidden_producer_line=6,
                ),
            ),
        )

    raise AssertionError(f"Unsupported stable binding mode: {mode}")


def _assert_expected_sites(sites: list[Any], expected: tuple[_SiteExpectation, ...]) -> None:
    """Check ordered site start positions and, when specified, conditional flags."""
    assert len(sites) == len(expected)
    for site, exp in zip(sites, expected, strict=True):
        start = site.range["start"]
        if len(exp) == 3:
            assert (start["line"], start["character"], site.context.conditional) == exp
        else:
            assert (start["line"], start["character"]) == exp


def _assert_stable_shape_node(
    result: StructShapeResult,
    value: StructShapeFieldNode,
    operation: StructShapeSiteMode,
    expected: _StableShapeExpectation,
) -> None:
    """Check one field's independent sampled sites and total counts."""
    from serena.repl.api.lsp_api import LspStructShape, LspStructShapeRenderer

    if expected.produced is not None:
        assert value.produced == expected.produced
    if expected.consumed is not None:
        assert value.consumed == expected.consumed
    if expected.producer_count is not None:
        assert value.producer_count == expected.producer_count
    if expected.reader_count is not None:
        assert value.reader_count == expected.reader_count
    if expected.check_count is not None:
        assert value.existence_check_count == expected.check_count
    if expected.forbidden_producer_line is not None:
        assert all(site.range["start"]["line"] != expected.forbidden_producer_line for site in value.producers)
    if operation == "counts":
        assert value.producers == []
        assert value.readers == []
        assert value.existence_checks == []
        if expected.rendered_reader_columns is not None:
            rendered_counts = LspStructShape(result, LspStructShapeRenderer(MagicMock(), 10_000)).represent()
            counts_json = json.loads(rendered_counts)
            assert "site_contexts" not in counts_json
            field_json = counts_json["fields"][expected.field_name]
            assert "readers" not in field_json
            assert field_json["reader_count"] == len(expected.rendered_reader_columns)
        return

    if expected.producers is not None:
        _assert_expected_sites(value.producers, expected.producers)
    if expected.readers is not None:
        _assert_expected_sites(value.readers, expected.readers)
    if expected.checks is not None:
        _assert_expected_sites(value.existence_checks, expected.checks)
    if expected.rendered_reader_columns is not None:
        rendered_shape = LspStructShape(result, LspStructShapeRenderer(MagicMock(), 10_000)).represent()
        shape_json = json.loads(rendered_shape)
        sampled_readers = shape_json["fields"][expected.field_name]["readers"]
        assert tuple(entry["character"] for entry in sampled_readers) == expected.rendered_reader_columns


def _check_stable_field_result(
    result: FieldPathUsagesResult | StructShapeResult,
    operation: _FieldRequest,
    scenario: _StableFieldScenario,
) -> None:
    """Check the complete evidence record owned by one stable scenario."""
    from serena.repl.api.lsp_api import LspFieldPathUsages, LspFieldPathUsagesRenderer, LspStructShape, LspStructShapeRenderer

    expected = scenario.expected
    selected: _StableCoverageExpectation = expected.usage if operation == "field_path" else expected.shape
    assert selected.status is not None
    assert result.status == selected.status
    assert result.coverage.filtered_occurrence_count == expected.filtered_occurrences
    if selected.empty_coverage is True:
        assert result.coverage.causes == ()
    elif selected.empty_coverage is False:
        assert result.coverage.causes != ()
    if selected.unresolved_kind is not None:
        assert any(candidate.kind == selected.unresolved_kind for candidate in result.unresolved_candidates) == (
            selected.expect_unresolved is not False
        )
    if selected.unresolved_category is not None:
        assert any(candidate.category == selected.unresolved_category for candidate in result.unresolved_candidates) == (
            selected.expect_unresolved is not False
        )
    if selected.unresolved_count is not None:
        assert result.unresolved_candidate_count == selected.unresolved_count
    if selected.coverage_cause is not None:
        assert any(cause.kind == selected.coverage_cause for cause in result.coverage.causes)

    assert result.query is not None
    assert result.query.relative_path.replace("\\", "/") == "src/consumer.m"
    target_line, target_character = scenario.usage_position if operation == "field_path" else scenario.shape_position
    q_start = result.query.range["start"]
    q_end = result.query.range["end"]
    assert q_start["line"] == target_line
    assert q_start["character"] <= target_character <= q_end["character"]

    if operation == "field_path":
        assert isinstance(result, FieldPathUsagesResult)
        usage = expected.usage
        if usage.producers is not None:
            _assert_expected_sites(result.producers, usage.producers)
        if usage.readers is not None:
            _assert_expected_sites(result.readers, usage.readers)
        if usage.checks is not None:
            _assert_expected_sites(result.existence_checks, usage.checks)
        if usage.forbidden_producer_line is not None:
            assert all(site.range["start"]["line"] != usage.forbidden_producer_line for site in result.producers)
        if usage.producer_path is not None:
            assert result.producers[0].context.relative_path.replace("\\", "/") == usage.producer_path
        if usage.producer_snippet is not None:
            assert result.producers[0].snippet == usage.producer_snippet
        if usage.reader_path is not None:
            assert result.readers[0].context.relative_path.replace("\\", "/") == usage.reader_path
        if usage.reader_snippet is not None:
            assert result.readers[0].snippet == usage.reader_snippet
        if usage.verify_snippets:
            for site in (*result.producers, *result.readers, *result.existence_checks):
                relative_path = site.context.relative_path.replace("\\", "/")
                source = scenario.helper_source if relative_path.endswith(f"/{scenario.helper_name}.m") else scenario.consumer_source
                assert site.snippet == source.splitlines()[site.range["start"]["line"]]
        if any(
            value is not None
            for value in (usage.rendered_reader_columns, usage.rendered_unresolved_columns, usage.rendered_query_character)
        ):
            rendered_full = LspFieldPathUsages(result, LspFieldPathUsagesRenderer(MagicMock(), 10_000)).represent()
            full_json = expand_field_usage_payload(rendered_full)
            smaller_budget = len(rendered_full) - 10
            rendered_smaller = LspFieldPathUsages(result, LspFieldPathUsagesRenderer(MagicMock(), smaller_budget)).represent()
            assert len(rendered_smaller) <= smaller_budget
            assert LspFieldPathUsagesRenderer.COUNTS_PREFIX not in rendered_smaller
            is_compact = LspFieldPathUsagesRenderer.COMPACT_PREFIX in rendered_smaller
            smaller_json = expand_field_usage_payload(rendered_smaller)
            for category in ("producers", "readers", "existence_checks"):
                full_by_file = {path.replace("\\", "/"): sites for path, sites in full_json[category]["by_file"].items()}
                smaller_by_file = {path.replace("\\", "/"): sites for path, sites in smaller_json[category]["by_file"].items()}
                assert set(smaller_by_file) == set(full_by_file)
                for path, full_sites in full_by_file.items():
                    smaller_sites = smaller_by_file[path]
                    assert len(smaller_sites) == len(full_sites)
                    for full_site, smaller_site in zip(full_sites, smaller_sites, strict=True):
                        for key in ("line", "character", "match_role", "conditional", "scope", "syntax_kind"):
                            assert smaller_site[key] == full_site[key]
                        assert smaller_site.get("origin_label") == full_site.get("origin_label")
                        if not is_compact:
                            assert smaller_site.get("snippet") == full_site.get("snippet")
                            assert smaller_site.get("expression") == full_site.get("expression")
                            assert smaller_site.get("via_helper") == full_site.get("via_helper")
            for rendered_json in (full_json, smaller_json):
                if usage.rendered_query_character is not None:
                    assert rendered_json["query"]["character"] == usage.rendered_query_character
                if usage.rendered_unresolved_columns is not None:
                    assert (
                        tuple(entry["character"] for entry in rendered_json["unresolved_candidates"]) == usage.rendered_unresolved_columns
                    )
                if usage.rendered_reader_columns is not None:
                    by_file = {path.replace("\\", "/"): sites for path, sites in rendered_json["readers"]["by_file"].items()}
                    readers = by_file["src/consumer.m"]
                    assert tuple(entry["character"] for entry in readers) == usage.rendered_reader_columns
        return

    assert isinstance(result, StructShapeResult)
    shape = expected.shape
    if shape.fields is not None:
        assert set(result.fields) == set(shape.fields)
    for node_expectation in (shape, *expected.additional_shapes):
        _assert_stable_shape_node(result, result.fields[node_expectation.field_name], operation, node_expectation)

    if shape.rendered_unresolved_columns is not None or shape.rendered_query_character is not None:
        rendered_shape = LspStructShape(result, LspStructShapeRenderer(MagicMock(), 10_000)).represent()
        shape_json = json.loads(rendered_shape.split("\n", 1)[-1])
        if shape.rendered_query_character is not None:
            assert shape_json["query"]["character"] == shape.rendered_query_character
        if shape.rendered_unresolved_columns is not None:
            assert tuple(entry["character"] for entry in shape_json["unresolved_candidates"]) == shape.rendered_unresolved_columns


_FieldAnalysisResult = FieldPathUsagesResult | StructShapeResult


@dataclass(frozen=True)
class _FieldSessionOutcome:
    """Transport outcome; scenario-specific assertions remain outside the session."""

    result: _FieldAnalysisResult | None
    error: SolidLSPException | None
    stats: dict[str, Any]


@dataclass(frozen=True)
class _FieldTestSession:
    """One isolated field workspace and real server process with shared transport accounting."""

    operation: _FieldRequest
    tmp_path: pathlib.Path
    name: str
    consumer_source: str
    helper_name: str
    helper_source: str
    visibility: Literal["builtin", "direct", "admitted", "hidden", "skipped"] = "direct"
    helper_directory: str = "src/private"
    expected_preparation_passes: int = 1
    helper_revisions: tuple[dict[str, Any], ...] = ()
    continuous_invalidation: bool = False
    consumer_replacement: str | None = None
    fixture_overrides: tuple[tuple[str, Any], ...] = ()
    exclude_helper: bool = False
    is_project_trusted: bool = True

    def run(
        self,
        request: Callable[[MatlabLanguageServer, pathlib.Path, pathlib.Path], _FieldAnalysisResult],
    ) -> _FieldSessionOutcome:
        """Execute one custom analysis RPC and assert common lifecycle and preparation invariants."""
        scenario_dir = self.tmp_path / f"{self.operation}_{self.name}"
        repo_root = scenario_dir / "repo"
        helper_dir = repo_root / self.helper_directory
        helper_dir.mkdir(parents=True, exist_ok=True)
        consumer_file = repo_root / "src" / "consumer.m"
        helper_file = helper_dir / f"{self.helper_name}.m"
        consumer_file.parent.mkdir(parents=True, exist_ok=True)
        consumer_file.write_bytes(self.consumer_source.encode("utf-8"))
        helper_file.write_bytes(self.helper_source.encode("utf-8"))
        fixture_payload: dict[str, Any] = {
            "workspaceRootUri": repo_root.as_uri(),
            "indexWorkspace": True,
            "consumer": {
                "uri": consumer_file.as_uri(),
                **({"replacementOnResolve": self.consumer_replacement} if self.consumer_replacement is not None else {}),
            },
            "helper": {
                "symbolName": self.helper_name,
                "uri": helper_file.as_uri(),
                "revisionsOnResolve": list(self.helper_revisions),
                "continuousInvalidation": self.continuous_invalidation,
                **({"skippedSizeLimit": True} if self.visibility == "skipped" else {}),
            },
            **dict(self.fixture_overrides),
        }
        paired_server = resolve_paired_stdio_server("field")
        launcher = paired_server.write_launcher(scenario_dir, fixture_payload)
        excluded = self.exclude_helper or self.visibility == "hidden"
        ls = launcher.create_language_server(
            repo_root,
            index_workspace=True,
            ignored_paths=[pathlib.Path(self.helper_directory, f"{self.helper_name}.m").as_posix()] if excluded else [],
            is_project_trusted=self.is_project_trusted,
        )
        result: _FieldAnalysisResult | None = None
        error: SolidLSPException | None = None
        try:
            ls.start()
            try:
                result = request(ls, consumer_file, helper_file)
            except SolidLSPException as exc:
                error = exc
        finally:
            ls.stop()

        assert ls.server_started is False
        assert ls._protocol_session is None
        assert not ls.server_ready.is_set()
        assert not ls.server.is_running()
        stats = json.loads(launcher.stats_path.read_text(encoding="utf-8"))
        method_name = "matlab/fieldPathUsagesWithStatus" if self.operation == "field_path" else "matlab/structShapeWithStatus"
        assert stats["didOpenUris"] == []
        assert stats["rpcCounts"][method_name] == 1
        assert stats["totalCustomRpcCount"] == 1
        assert stats["preparationPasses"] == self.expected_preparation_passes
        return _FieldSessionOutcome(result, error, stats)


def _run_stable_paired_field_scenario(
    operation: _FieldRequest,
    tmp_path: pathlib.Path,
    scenario: _StableFieldScenario,
) -> None:
    """Run one typed, immutable request/expectation pair in a fresh real server process."""
    session = _FieldTestSession(
        operation,
        tmp_path,
        "stable",
        scenario.consumer_source,
        scenario.helper_name,
        scenario.helper_source,
        visibility=scenario.visibility,
    )

    def request(ls: MatlabLanguageServer, _consumer: pathlib.Path, _helper: pathlib.Path) -> _FieldAnalysisResult:
        target_line, target_character = scenario.usage_position if operation == "field_path" else scenario.shape_position
        target = _capture_target(ls, "src/consumer.m", target_line, target_character)
        return _request_field_operation(ls, operation, target, include_snippets=True)

    outcome = session.run(request)
    assert outcome.error is None
    result = outcome.result
    assert result is not None
    if isinstance(result, StructShapeResult):
        assert result.site_mode == operation
    _check_stable_field_result(result, operation, scenario)


def _run_resolved_throw_scenario(operation: _FieldRequest, tmp_path: pathlib.Path, has_override: bool) -> None:
    """Run one resolved-throw input as a typed stable scenario."""
    consumer_source = (
        "function v = consumer(cond)\n"
        "s = struct('x',1);\n"
        "if cond\n"
        "    stopHere();\n"
        "    s.x = 99;\n"
        "end\n"
        "v = s.x;\n"
        "end\n"
        "function stopHere()\n"
        "error('message');\n"
        "end\n"
    )
    helper_name = "error" if has_override else "unrelated"
    session = _FieldTestSession(
        operation,
        tmp_path,
        "resolved_throw",
        consumer_source,
        helper_name,
        "function error(msg)\ndisp(msg);\nend\n" if has_override else "function unrelated()\ndisp('unrelated');\nend\n",
        helper_directory="src",
    )

    def request(ls: MatlabLanguageServer, consumer: pathlib.Path, _helper: pathlib.Path) -> _FieldAnalysisResult:
        return _request_resolved_throw_analysis(ls, operation, consumer)

    outcome = session.run(request)
    assert outcome.error is None
    result = outcome.result
    assert result is not None
    assert result.status == "complete"
    assert result.coverage.causes == ()
    assert result.coverage.filtered_occurrence_count == 0
    expected_producers = [1, 4] if has_override else [1]
    if operation == "field_path":
        assert isinstance(result, FieldPathUsagesResult)
        assert [site.range["start"]["line"] for site in result.producers] == expected_producers
        assert [site.range["start"]["line"] for site in result.readers] == [6]
    else:
        assert isinstance(result, StructShapeResult)
        assert result.site_mode == operation
        value = result.fields["x"]
        assert value.producer_count == len(expected_producers)
        assert value.reader_count == 1
        if operation == "sampled":
            assert [site.range["start"]["line"] for site in value.producers] == expected_producers
            assert [site.range["start"]["line"] for site in value.readers] == [6]
        else:
            assert value.producers == value.readers == []


def _run_field_coverage_scenario(operation: _FieldRequest, tmp_path: pathlib.Path, case: _FieldCoverageCase) -> None:
    """Run one typed excluded-helper and workspace-coverage scenario."""
    read_expression = "cfg.(key)" if case.read == "dynamic" else "cfg.value"
    fixture_overrides: tuple[tuple[str, Any], ...] = ()
    if case.cause == "workspace_discovery":
        fixture_overrides = (("discoveryError", "Directory scan incomplete for privateScan"),)
    elif case.cause == "release_unavailable":
        fixture_overrides = (("releaseAvailable", False),)
    session = _FieldTestSession(
        operation,
        tmp_path,
        "coverage",
        "function out = consumer(key)\ncfg = struct();\ncfg.value = 10;\nout = cfg.value;\nout = out + makeConfig(cfg, key);\nend\n",
        "makeConfig",
        f"function out = makeConfig(cfg, key)\nout = {read_expression};\nend\n",
        helper_directory="src",
        fixture_overrides=fixture_overrides,
        exclude_helper=True,
    )

    def request(ls: MatlabLanguageServer, _consumer: pathlib.Path, _helper: pathlib.Path) -> _FieldAnalysisResult:
        return _request_field_operation(ls, operation, _capture_target(ls, "src/consumer.m", 3, 10 if operation == "field_path" else 6))

    outcome = session.run(request)
    assert outcome.error is None
    result = outcome.result
    assert result is not None
    if isinstance(result, StructShapeResult):
        assert result.site_mode == operation
    case.check(result)


def _run_coverage_size_scenario(operation: _FieldRequest, tmp_path: pathlib.Path, size: int) -> None:
    """Run one typed coverage-size request with independent result checks."""
    selected_line: int | None = None
    if operation == "field_path":
        lines = [
            "function out = consumer(key)",
            "cfg = struct();",
            "cfg.value = 3;",
            *(["out = cfg.value;"] * 41),
            "known = isfield(cfg, 'value');",
        ]
        lines.extend(f"v{i} = cfg.(key);" for i in range(size - 1))
        consumer_source = "\n".join([*lines, "found = makeConfig(cfg, key);", "end", ""])
        helper_source = "function found = makeConfig(cfg, key)\nfound = isfield(cfg, key);\nend\n"
    else:
        consumer_source, selected_line = _struct_shape_coverage_source(size)
        helper_source = "function cfg = makeConfig()\ncfg = struct();\nend\n"
    session = _FieldTestSession(
        operation,
        tmp_path,
        f"coverage_{size}",
        consumer_source,
        "makeConfig",
        helper_source,
        helper_directory="src",
    )

    def request(ls: MatlabLanguageServer, _consumer: pathlib.Path, _helper: pathlib.Path) -> _FieldAnalysisResult:
        if operation == "field_path":
            line, character = 3, 10
        else:
            assert selected_line is not None
            line, character = selected_line, 6
        return _request_field_operation(ls, operation, _capture_target(ls, "src/consumer.m", line, character))

    outcome = session.run(request)
    assert outcome.error is None
    result = outcome.result
    assert result is not None
    if operation == "field_path":
        assert isinstance(result, FieldPathUsagesResult)
        _check_field_path_coverage(result, size)
    else:
        assert isinstance(result, StructShapeResult)
        assert result.site_mode == operation
        _check_struct_shape_coverage(result, size)


def _run_site_context_scenario(operation: _FieldRequest, tmp_path: pathlib.Path, case: _SiteCase) -> None:
    """Run one typed sampled/counts site-context scenario."""
    assert operation != "field_path"
    consumer_source = _site_source(case)
    if case == "excluded_helper":
        consumer_source = "function out = consumer()\ncfg = makeConfig();\nout = cfg.value;\nend\n"
    session = _FieldTestSession(
        operation,
        tmp_path,
        case,
        consumer_source,
        "makeConfig",
        "function cfg = makeConfig()\ncfg = struct();\ncfg.oldField = 1;\ncfg.value = 10;\nend\n",
        helper_directory="src",
        exclude_helper=case == "excluded_helper",
    )

    def request(ls: MatlabLanguageServer, _consumer: pathlib.Path, _helper: pathlib.Path) -> _FieldAnalysisResult:
        line, column = {"excluded_helper": (1, 0), "nested_prefix": (3, 8)}.get(case, (0, 9))
        target = _capture_target(ls, "src/consumer.m", line, column)
        return ls.request_struct_shape_with_status(target, max_depth=4, site_mode=operation)

    outcome = session.run(request)
    assert outcome.error is None
    result = outcome.result
    assert isinstance(result, StructShapeResult)
    assert result.site_mode == operation
    _check_site_contexts(result, case, consumer_source)


def _run_shape_counts_scenario(tmp_path: pathlib.Path, site_mode: StructShapeSiteMode, case: _ShapeCounts) -> None:
    """Run one typed count-partition scenario, retaining its stale-source hook when selected."""
    consumer_source, helper_source = case.sources()
    helper_directory = "..data" if case.dot_folder else "src/a" if case.mode == "first" else "src"
    session = _FieldTestSession(
        site_mode,
        tmp_path,
        f"counts_{case.kind}",
        consumer_source,
        "makeConfig",
        helper_source,
        helper_directory=helper_directory,
        exclude_helper=case.exclude_helper,
        is_project_trusted=not case.dot_folder,
    )

    def request(ls: MatlabLanguageServer, _consumer: pathlib.Path, helper: pathlib.Path) -> _FieldAnalysisResult:
        return case.request(ls, helper, site_mode)

    outcome = session.run(request)
    if case.mode == "stale":
        assert isinstance(outcome.error, StaleSymbolSourceError)
        return
    assert outcome.error is None
    result = outcome.result
    assert isinstance(result, StructShapeResult)
    assert result.site_mode == site_mode
    case.check(result)


def _run_paired_field_scenarios(
    operation: _FieldRequest,
    tmp_path: pathlib.Path,
    *,
    scenario_group: Literal["budget", "replace_target", "before_verification", "before_render"] = "budget",
) -> None:
    """Run revision, replacement and source-verification hooks with the shared field session."""
    replace_target = scenario_group == "replace_target"
    consumer_source = "function out = consumer()\ncfg = makeConfig();\nout = cfg.value;\nend\n"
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
            "revisions_on_resolve": [{"tag": "v1", "source": helper_v1}, {"tag": "v2", "source": helper_v2}],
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
    elif scenario_group != "budget":
        scenarios = [next(scenario for scenario in scenarios if scenario["name"] == "stable")]

    for scenario in scenarios:
        session = _FieldTestSession(
            operation,
            tmp_path,
            scenario["name"],
            consumer_source,
            "makeConfig",
            helper_v0,
            helper_directory="src",
            expected_preparation_passes=scenario["expected_passes"],
            helper_revisions=tuple(scenario["revisions_on_resolve"]),
            continuous_invalidation=scenario["continuous_invalidation"],
            consumer_replacement=consumer_source.replace("cfg.value", "cfg.other") if replace_target else None,
        )

        def request(
            ls: MatlabLanguageServer,
            consumer: pathlib.Path,
            helper: pathlib.Path,
            scenario_name: str = scenario["name"],
        ) -> _FieldAnalysisResult:
            if scenario_group == "before_render":
                repo_root = tmp_path / f"{operation}_{scenario_name}" / "repo"
                return _check_verified_snippets(ls, repo_root, helper)
            return _request_analysis(
                ls,
                operation,
                method_name,
                requested_depth,
                consumer,
                helper,
                change_before_verification=scenario_group == "before_verification",
            )

        outcome = session.run(request)
        caught_exc = outcome.error
        result = outcome.result
        stats = outcome.stats
        stats_summary = json.dumps(stats, sort_keys=True)
        if isinstance(result, StructShapeResult):
            assert result.site_mode == operation
        if scenario_group == "before_verification":
            assert isinstance(caught_exc, StaleSymbolSourceError), f"Expected stale producer revision, received {caught_exc!r}"
        elif scenario["expected_status"] == "complete":
            assert caught_exc is None, f"Unexpected exception {caught_exc!r}; stats={stats_summary}"
            assert result is not None
            assert result.status == "complete", f"Scenario {scenario['name']!r}: expected complete, got {result!r}"
            if operation == "field_path":
                assert isinstance(result, FieldPathUsagesResult)
                assert result.query is not None
                assert result.query.segments == ("value",)
                assert result.query.display_path == "value"
                assert any(
                    item.context.relative_path.replace("\\", "/") == "src/makeConfig.m"
                    and item.range["start"]["line"] == scenario["expected_producer_line"]
                    for item in result.producers
                ), (
                    f"Scenario {scenario['name']!r}: missing expected producer line {scenario['expected_producer_line']}; items={result.producers!r}"
                )
                assert any(
                    item.context.relative_path.replace("\\", "/") == "src/consumer.m" and item.range["start"]["line"] == 2
                    for item in result.readers
                ), f"Scenario {scenario['name']!r}: missing consumer reader; items={result.readers!r}"
            else:
                assert isinstance(result, StructShapeResult)
                assert result.query is not None
                assert result.query.root_variable == "cfg"
                assert result.query.segments == ()
                assert result.query.display_path == ""
                assert result.field_count == len(result.fields)
                assert result.max_depth == requested_depth
                assert scenario["expected_field"] in result.fields, (
                    f"Scenario {scenario['name']!r}: expected field {scenario['expected_field']!r} in {list(result.fields)!r}"
                )
                assert scenario["forbidden_field"] not in result.fields, (
                    f"Scenario {scenario['name']!r}: stale field {scenario['forbidden_field']!r} leaked into {list(result.fields)!r}"
                )
                assert "value" in result.fields
                value = result.fields["value"]
                assert value.producer_count == value.reader_count == 1
                if result.site_mode == "sampled":
                    assert [site.range["start"]["line"] for site in value.producers] == [scenario["expected_producer_line"]]
                else:
                    assert value.producers == value.readers == []
        else:
            assert isinstance(caught_exc, SolidLSPException), stats_summary
            assert isinstance(caught_exc.cause, LSPError)
            assert caught_exc.cause.code == LSPErrorCodes.ContentModified
            assert stats["outcomes"][0]["errorCode"] == int(LSPErrorCodes.ContentModified)
            if replace_target:
                assert [change["revisionTag"] for change in stats["committedSourceChanges"]] == ["target"]
            else:
                assert len(stats["committedSourceChanges"]) == 2, stats_summary


@pytest.mark.parametrize(
    "has_override",
    [pytest.param(False, id="builtin"), pytest.param(True, id="override")],
)
@pytest.mark.parametrize("operation", ["field_path", "sampled", "counts"])
def test_runtime_matlab_resolved_throw_reachability(
    operation: _FieldRequest,
    has_override: bool,
    tmp_path: pathlib.Path,
) -> None:
    """Let the selected error implementation decide whether the write after stopHere is reachable."""
    _run_resolved_throw_scenario(operation, tmp_path, has_override)


@pytest.mark.parametrize(
    "scenario",
    [_FieldBindingScenario("builtin"), _FieldBindingScenario("admitted"), _FieldBindingScenario("hidden")],
    ids=lambda scenario: scenario.visibility,
)
@pytest.mark.parametrize("operation", ["field_path", "sampled", "counts"])
def test_runtime_matlab_field_call_binding(
    operation: _FieldRequest,
    scenario: _FieldBindingScenario,
    tmp_path: pathlib.Path,
) -> None:
    """Bind setfield through stdio before applying its built-in field semantics."""
    _run_stable_paired_field_scenario(operation, tmp_path, _make_stable_field_scenario(scenario))


@pytest.mark.parametrize("operation", ["field_path", "sampled", "counts"])
def test_runtime_matlab_persistent_initialization_binding(operation: _FieldRequest, tmp_path: pathlib.Path) -> None:
    """Let a returning error override complete persistent initialization before the final read."""
    _run_stable_paired_field_scenario(operation, tmp_path, _make_stable_field_scenario(_FieldBindingScenario("admitted", persistent=True)))


@pytest.mark.parametrize(
    "scenario",
    [
        _FieldBindingScenario("direct", mode="constructor"),
        _FieldBindingScenario("admitted", mode="constructor"),
        _FieldBindingScenario("hidden", mode="constructor"),
    ],
    ids=lambda scenario: scenario.visibility,
)
@pytest.mark.parametrize("operation", ["field_path", "sampled", "counts"])
def test_runtime_matlab_constructor_operands(
    operation: _FieldRequest,
    scenario: _FieldBindingScenario,
    tmp_path: pathlib.Path,
) -> None:
    """Retain direct and helper reads for dynamic constructor keys across the wire."""
    _run_stable_paired_field_scenario(operation, tmp_path, _make_stable_field_scenario(scenario))


@pytest.mark.parametrize(
    "scenario",
    [
        _FieldBindingScenario("skipped", mode="skipped_setfield"),
        _FieldBindingScenario("admitted", mode="zeros"),
    ],
    ids=["skipped-setfield", "selected-zeros"],
)
@pytest.mark.parametrize("operation", ["field_path", "sampled", "counts"])
def test_runtime_matlab_skipped_and_cell_binding(
    operation: _FieldRequest,
    scenario: _FieldBindingScenario,
    tmp_path: pathlib.Path,
) -> None:
    """Keep skipped targets unresolved and revoke built-in cell proofs for selected overrides."""
    _run_stable_paired_field_scenario(operation, tmp_path, _make_stable_field_scenario(scenario))


@pytest.mark.parametrize(
    "scenario",
    [
        _FieldBindingScenario("admitted", mode="nested_throw"),
        _FieldBindingScenario("admitted", mode="interrupted_guard"),
        _FieldBindingScenario("admitted", mode="assignin"),
    ],
    ids=["nested-throw", "interrupted-guard", "returning-assignin"],
)
@pytest.mark.parametrize("operation", ["field_path", "sampled", "counts"])
def test_runtime_matlab_nested_execution_effects(
    operation: _FieldRequest,
    scenario: _FieldBindingScenario,
    tmp_path: pathlib.Path,
) -> None:
    """Propagate eager termination and selected workspace effects through the paired decoder."""
    _run_stable_paired_field_scenario(operation, tmp_path, _make_stable_field_scenario(scenario))


@pytest.mark.parametrize(
    "scenario",
    [
        _FieldBindingScenario("admitted", mode="elseif"),
        _FieldBindingScenario("admitted", mode="case"),
        _FieldBindingScenario("admitted", mode="and"),
        _FieldBindingScenario("admitted", mode="false"),
        _FieldBindingScenario("admitted", mode="mixed"),
        _FieldBindingScenario("admitted", mode="first_case"),
        _FieldBindingScenario("admitted", mode="dynamic"),
        _FieldBindingScenario("admitted", mode="guard_key"),
    ],
    ids=["elseif", "case", "and", "false", "mixed", "first-case", "dynamic", "guard-key"],
)
@pytest.mark.parametrize("operation", ["field_path", "sampled", "counts"])
def test_runtime_matlab_control_flow(
    operation: _FieldRequest,
    scenario: _FieldBindingScenario,
    tmp_path: pathlib.Path,
) -> None:
    """Preserve reachable reads and interrupted initialization through the paired v56 contract."""
    _run_stable_paired_field_scenario(operation, tmp_path, _make_stable_field_scenario(scenario))


@pytest.mark.parametrize(
    "scenario",
    [
        _make_reachability_scenario(
            "function v = consumer(false)\ns = struct('x',1);\nv = false && s.x;\nend\n",
            usage_readers=((2, 15, True),),
            consumed="optional",
        ),
        _make_reachability_scenario(
            "function v = consumer(flag)\ns = struct('x',1);\nif false & s.x\nz=1;\nend\nv = 1;\nend\n",
        ),
        _make_reachability_scenario(
            "function v = consumer(flag)\ns = struct('x',1);\nif true | fail()\nz=1;\nend\nv = s.x;\nend\n",
            usage_readers=((5, 6, False),),
            consumed="required",
        ),
        _make_reachability_scenario(
            "function v = consumer(flag)\ns = struct('x',1);\nif isfield(s,'x') & s.x\nz=1;\nend\nv = 1;\nend\n",
            usage_readers=((2, 22, True),),
            usage_checks=((2, 14, False),),
            consumed="optional",
        ),
        _make_reachability_scenario(
            "function v = consumer(flag)\ns = struct('x',1);\nv = (flag && false) && s.x;\nend\n",
        ),
        _make_reachability_scenario(
            "function v = consumer(flag)\ns = struct('x',1);\nv = (flag && fail()) && s.x;\nend\n",
        ),
        _make_reachability_scenario(
            "function v = consumer(flag)\ns = struct('x',1);\nfail();\nv = s.x;\nend\n",
            helper_source=_NESTED_STOP_HELPER,
        ),
        _make_reachability_scenario(
            "function v = consumer(flag)\ns = struct('x',1);\nif false & fail()\nz = s.x;\nend\nv = 1;\nend\n",
        ),
        _make_reachability_scenario(
            "function v = consumer(flag)\ns = struct('x',1);\nif true | fail()\nz=s.x;\nend\nv = 1;\nend\n",
            usage_readers=((3, 4, False),),
            consumed="required",
        ),
    ],
    ids=["paramF", "ifAnd", "throwOr", "guardAnd", "nest", "failAnd", "callNested", "skip-body", "skipBodyTrue"],
)
@pytest.mark.parametrize("operation", ["field_path", "sampled", "counts"])
def test_runtime_matlab_logical_reachability(
    operation: _FieldRequest,
    scenario: _StableFieldScenario,
    tmp_path: pathlib.Path,
) -> None:
    """Verify logical name binding, short-circuit evaluation, and branch reachability over paired stdio."""
    _run_stable_paired_field_scenario(operation, tmp_path, scenario)


@pytest.mark.parametrize(
    "scenario",
    [
        _make_reachability_scenario(
            "function v = consumer(flag)\ns = struct('x',1);\nwhile s.x\ns = struct('x',0);\nend\nv=1;\nend\n",
            usage_position=(3, 12),
            shape_position=(3, 0),
            usage_producers=((3, 12, True),),
            usage_readers=((2, 8, True),),
            consumed="optional",
        ),
        _make_reachability_scenario(
            "function v = consumer(flag)\ns = struct('x',1);\nwhile s.x\ns = struct('x',0);\ncontinue;\nend\nv=1;\nend\n",
            usage_position=(2, 8),
            shape_position=(1, 0),
            usage_producers=((1, 12, False), (3, 12, True)),
            usage_readers=((2, 8, False),),
            shape_producers=((1, 12, False),),
            shape_readers=((2, 8, False),),
            consumed="required",
        ),
        _make_reachability_scenario(
            "function v = consumer(flag)\ns = struct('x',1);\nwhile s.x\ns = struct('x',0);\nend\nv = 1;\nend\n",
            usage_position=(2, 8),
            shape_position=(2, 6),
            usage_producers=((1, 12, False), (3, 12, True)),
            usage_readers=((2, 8, False),),
            consumed="required",
        ),
        _make_reachability_scenario(
            "function v = consumer(flag)\ns = struct('x',1);\nwhile s.x && flag\nflag = false;\nend\nv=1;\nend\n",
            usage_readers=((2, 8, False),),
            consumed="required",
        ),
        _make_reachability_scenario(
            "function v = consumer(flag)\ns = struct('x',1);\nwhile s.x\ns = struct('x',0);\nbreak;\nend\nv=1;\nend\n",
            usage_position=(3, 12),
            shape_position=(3, 0),
            usage_producers=((3, 12, True),),
        ),
        _SharedFieldScenario("forUsed", _make_reachability_expectation()),
        _SharedFieldScenario(
            "forWriteUsed",
            _make_reachability_expectation(
                usage_producers=((3, 12, False),),
                usage_readers=((5, 4, False),),
                consumed="required",
            ),
        ),
        _SharedFieldScenario("retFirst", _make_reachability_expectation()),
    ],
    ids=["back-new", "cont-head", "mixed-head", "unchanged", "break-new", "forUsed", "forWriteUsed", "retFirst"],
)
@pytest.mark.parametrize("operation", ["field_path", "sampled", "counts"])
def test_runtime_matlab_loop_reachability(
    operation: _FieldRequest,
    scenario: _StableFieldScenario | _SharedFieldScenario,
    tmp_path: pathlib.Path,
) -> None:
    """Verify while-condition re-evaluation and exact for-loop entry over paired stdio."""
    if isinstance(scenario, _SharedFieldScenario):
        scenario = _load_shared_field_scenario(scenario)
    _run_stable_paired_field_scenario(operation, tmp_path, scenario)


@pytest.mark.parametrize(
    ("operation", "scenario"),
    [
        pytest.param(operation, scenario, id=f"{operation}-{scenario.fixture_id}")
        for scenario in [
            _SharedFieldScenario("rewrite-one", _make_reachability_expectation(usage_producers=((5, 12, False),))),
            _SharedFieldScenario(
                "reverse-one",
                _make_reachability_expectation(usage_readers=((4, 6, False),), consumed="required"),
            ),
            _SharedFieldScenario(
                "rewrite-two",
                _make_reachability_expectation(
                    usage_producers=((5, 12, False),),
                    usage_readers=((4, 6, False),),
                    consumed="required",
                ),
            ),
            _SharedFieldScenario(
                "exit-cond",
                _make_reachability_expectation(
                    usage_producers=((5, 12, False),),
                    usage_readers=((4, 6, True),),
                    consumed="optional",
                ),
            ),
            _SharedFieldScenario("read-empty", _make_reachability_expectation()),
            _SharedFieldScenario(
                "read-scalar",
                _make_reachability_expectation(usage_readers=((4, 6, False),), consumed="required"),
            ),
            _SharedFieldScenario("call-numThree", _make_reachability_expectation()),
            _SharedFieldScenario(
                "write-one",
                _make_reachability_expectation(
                    usage_producers=((4, 2, False),),
                    usage_readers=((6, 6, False),),
                    consumed="required",
                ),
            ),
            _SharedFieldScenario(
                "if-skip",
                _make_reachability_expectation(usage_readers=((6, 6, False),), consumed="required"),
            ),
            _SharedFieldScenario(
                "if-unary",
                _make_reachability_expectation(
                    usage_producers=((4, 2, False),),
                    usage_readers=((6, 6, False),),
                    consumed="required",
                ),
            ),
            _SharedFieldScenario("while-0", _make_reachability_expectation()),
            _SharedFieldScenario(
                "formal-Inf",
                _make_reachability_expectation(usage_readers=((2, 6, False),), consumed="required"),
            ),
            _SharedFieldScenario(
                "alias-NaN",
                _make_reachability_expectation(usage_readers=((5, 6, False),), consumed="required"),
            ),
            _SharedFieldScenario(
                "keys-display",
                _make_reachability_expectation(
                    usage_readers=((3, 10, False),),
                    consumed="required",
                    additional_shapes=(
                        _StableShapeExpectation(
                            field_name="y",
                            fields=None,
                            consumed="required",
                            reader_count=1,
                            readers=((3, 14, False),),
                        ),
                    ),
                ),
            ),
            _SharedFieldScenario(
                "keys-conditional",
                _make_reachability_expectation(
                    usage_readers=((3, 10, False),),
                    consumed="required",
                    additional_shapes=(
                        _StableShapeExpectation(
                            field_name="y",
                            fields=None,
                            consumed="optional",
                            reader_count=1,
                            readers=((3, 14, True),),
                        ),
                    ),
                ),
            ),
            _SharedFieldScenario(
                "cols-emoji",
                _make_reachability_expectation(
                    status="partial",
                    unresolved_count=2,
                    rendered_unresolved_columns=(17, 28),
                    rendered_usage_query_character=12,
                    rendered_shape_query_character=0,
                ),
            ),
            *[
                _SharedFieldScenario(
                    fixture_id,
                    _make_reachability_expectation(usage_readers=((6, 6, False),), consumed="required"),
                )
                for fixture_id in ["try-direct", "try-reverse", "try-helper"]
            ],
            *[_SharedFieldScenario(fixture_id, _make_reachability_expectation()) for fixture_id in ["try-empty-return", "try-catch-inner"]],
            _SharedFieldScenario(
                "try-write",
                _make_reachability_expectation(
                    usage_readers=((7, 6, False),),
                    consumed="required",
                    status="partial",
                    unresolved_count=2,
                    shape_unresolved_count=1,
                ),
            ),
            *[_SharedFieldScenario(fixture_id, _make_reachability_expectation()) for fixture_id in ["switch-after", "switch-helper"]],
            _SharedFieldScenario(
                "switch-final",
                _make_reachability_expectation(
                    usage_producers=((7, 2, False),),
                    usage_readers=((11, 6, False),),
                    shape_producers=((1, 12, False),),
                    shape_readers=(),
                ),
            ),
            _SharedFieldScenario(
                "switch-rhs",
                _make_reachability_expectation(
                    usage_readers=((5, 6, True), (7, 6, True)),
                    consumed="optional",
                ),
            ),
            _SharedFieldScenario(
                "for-column",
                _make_reachability_expectation(usage_readers=((4, 6, False),), consumed="required"),
            ),
            _SharedFieldScenario(
                "for-row",
                _make_reachability_expectation(
                    usage_producers=((1, 12, False), (5, 12, False)),
                    usage_readers=((4, 6, False),),
                    shape_producers=((1, 12, False),),
                    consumed="required",
                ),
            ),
            _SharedFieldScenario(
                "for-dynamic",
                _make_reachability_expectation(usage_readers=((3, 9, False),), consumed="required"),
            ),
            _SharedFieldScenario("for-empty-root", _make_reachability_expectation()),
            _SharedFieldScenario("for-helper", _make_reachability_expectation()),
            *[
                _SharedFieldScenario(
                    fixture_id,
                    _make_reachability_expectation(
                        status="partial",
                        unresolved_count=1,
                        shape_status="complete",
                        shape_unresolved_count=0,
                        usage_unresolved_category="existence_check",
                    ),
                )
                for fixture_id in ["state-if-after", "state-loop-empty"]
            ],
            _SharedFieldScenario(
                "state-loop-rebind",
                _make_reachability_expectation(
                    usage_producers=((5, 12, False),),
                    usage_readers=((7, 6, False),),
                    shape_producers=((1, 12, False),),
                    shape_readers=(),
                ),
            ),
            *[
                _SharedFieldScenario(
                    fixture_id,
                    _make_reachability_expectation(
                        usage_readers=((7, 6, False),),
                        consumed="required",
                    ),
                )
                for fixture_id in ["state-loop-break", "state-loop-continue"]
            ],
            _SharedFieldScenario(
                "state-loop-helper",
                _make_reachability_expectation(usage_readers=((4, 6, False),), consumed="required"),
            ),
            *[
                _SharedFieldScenario(fixture_id, _make_reachability_expectation())
                for fixture_id in ["state-assert-true", "state-assert-helper"]
            ],
            _SharedFieldScenario(
                "state-switch-hit",
                _make_reachability_expectation(
                    usage_producers=((5, 2, False),),
                    usage_readers=((9, 6, False),),
                    shape_producers=((1, 12, False),),
                    shape_readers=(),
                ),
            ),
            _SharedFieldScenario("state-switch-helper", _make_reachability_expectation()),
            _SharedFieldScenario(
                "state-for-col",
                _make_reachability_expectation(usage_readers=((4, 6, False),), consumed="required"),
            ),
            _SharedFieldScenario("state-for-empty", _make_reachability_expectation()),
            _SharedFieldScenario(
                "flow-prebound",
                _make_reachability_expectation(usage_readers=((8, 9, False),), consumed="required"),
            ),
            _SharedFieldScenario(
                "flow-scalar-double",
                _make_reachability_expectation(usage_readers=((5, 9, False), (7, 13, False)), consumed="required"),
            ),
            _SharedFieldScenario(
                "flow-self",
                _make_reachability_expectation(usage_readers=((5, 6, False),), consumed="required"),
            ),
            _SharedFieldScenario(
                "flow-scalar-break",
                _make_reachability_expectation(usage_readers=((7, 9, False),), consumed="required"),
            ),
            _SharedFieldScenario(
                "flow-rebind",
                _make_reachability_expectation(
                    usage_producers=((2, 12, False),),
                    usage_readers=((7, 9, False),),
                    shape_producers=((1, 12, False),),
                    shape_readers=(),
                ),
            ),
            _SharedFieldScenario(
                "flow-unknown-input",
                _make_reachability_expectation(
                    usage_producers=(),
                    usage_readers=((8, 9, False),),
                    shape_producers=((2, 12, False),),
                    shape_readers=(),
                    status="partial",
                    unresolved_count=1,
                    shape_status="complete",
                    shape_unresolved_count=0,
                ),
            ),
            _SharedFieldScenario("flow-inline-in-helper", _make_reachability_expectation()),
            _SharedFieldScenario("flow-loop-in-helper", _make_reachability_expectation()),
            _SharedFieldScenario(
                "flow-maybe-local",
                _make_reachability_expectation(usage_readers=((10, 6, True),), consumed="optional"),
            ),
            _SharedFieldScenario(
                "flow-clear-local",
                _make_reachability_expectation(usage_readers=((9, 6, True),), consumed="optional"),
            ),
            _SharedFieldScenario("flow-maybe-src", _make_reachability_expectation()),
            _SharedFieldScenario(
                "flow-direct",
                _make_reachability_expectation(
                    usage_producers=((2, 12, False),),
                    usage_readers=((8, 6, True),),
                    shape_producers=((1, 12, False),),
                    shape_readers=(),
                ),
            ),
            _SharedFieldScenario(
                "flow-after-call",
                _make_reachability_expectation(
                    usage_readers=((8, 6, True),),
                    consumed="optional",
                ),
            ),
            _SharedFieldScenario(
                "flow-both",
                _make_reachability_expectation(
                    usage_producers=((1, 12, False), (2, 12, False)),
                    usage_readers=((9, 6, True),),
                    shape_producers=((1, 12, False),),
                    shape_readers=((9, 6, True),),
                    consumed="optional",
                    status="partial",
                    unresolved_count=3,
                    shape_unresolved_count=1,
                    unresolved_kind="try_catch_ambiguous",
                ),
            ),
            _SharedFieldScenario(
                "flow-loop-throw",
                _make_reachability_expectation(
                    usage_producers=((2, 12, False),),
                    usage_readers=((10, 6, True),),
                    shape_producers=((1, 12, False),),
                    shape_readers=(),
                ),
            ),
            _SharedFieldScenario(
                "flow-nested",
                _make_reachability_expectation(
                    usage_producers=((2, 12, False),),
                    usage_readers=((12, 6, True),),
                    shape_producers=((1, 12, False),),
                    shape_readers=(),
                ),
            ),
            _SharedFieldScenario(
                "visit-join-same",
                _make_reachability_expectation(
                    usage_readers=((10, 9, False),),
                    consumed="required",
                ),
            ),
            _SharedFieldScenario(
                "visit-join-choice",
                _make_reachability_expectation(
                    usage_producers=((1, 12, False), (2, 12, False)),
                    usage_readers=((10, 9, False),),
                    shape_producers=((1, 12, False),),
                    shape_readers=((10, 9, False),),
                    consumed="required",
                ),
            ),
            _SharedFieldScenario(
                "visit-join-after",
                _make_reachability_expectation(
                    usage_producers=((1, 12, False), (2, 12, False)),
                    usage_readers=((12, 9, False),),
                    shape_producers=((1, 12, False),),
                    shape_readers=((12, 9, False),),
                    consumed="required",
                ),
            ),
            _SharedFieldScenario(
                "visit-join-check",
                _make_reachability_expectation(
                    usage_checks=((10, 18, False),),
                ),
            ),
            _SharedFieldScenario(
                "visit-write-sibling",
                _make_reachability_expectation(
                    usage_readers=((7, 9, False),),
                    consumed="required",
                ),
            ),
            _SharedFieldScenario(
                "visit-write-replace",
                _make_reachability_expectation(
                    usage_producers=((5, 2, False),),
                    usage_readers=((7, 9, False),),
                    shape_producers=((1, 12, False),),
                    shape_readers=(),
                ),
            ),
            _SharedFieldScenario("visit-throw-local", _make_reachability_expectation()),
            _SharedFieldScenario("visit-throw-helper", _make_reachability_expectation()),
            _SharedFieldScenario("visit-write-helper", _make_reachability_expectation()),
            _SharedFieldScenario("visit-second-local", _make_reachability_expectation()),
            _SharedFieldScenario("visit-second-helper", _make_reachability_expectation()),
            _SharedFieldScenario(
                "visit-maybe-read",
                _make_reachability_expectation(
                    usage_readers=((10, 9, True),),
                    consumed="optional",
                ),
            ),
            _SharedFieldScenario(
                "visit-maybe-check",
                _make_reachability_expectation(
                    usage_checks=((10, 18, True),),
                ),
            ),
            _SharedFieldScenario(
                "visit-after-check",
                _make_reachability_expectation(
                    usage_checks=((13, 18, False),),
                ),
            ),
            _SharedFieldScenario(
                "visit-after-rebind",
                _make_reachability_expectation(
                    usage_producers=((2, 12, False),),
                    usage_checks=((13, 18, False),),
                    shape_producers=((1, 12, False),),
                    shape_checks=(),
                ),
            ),
            _SharedFieldScenario(
                "visit-read-check",
                _make_reachability_expectation(
                    usage_readers=((11, 9, True),),
                    usage_checks=((13, 18, False),),
                    consumed="optional",
                ),
            ),
        ]
        for operation in ["field_path", "sampled", "counts"]
    ],
)
def test_runtime_matlab_reviewed_field_analysis(
    operation: _FieldRequest,
    scenario: _SharedFieldScenario,
    tmp_path: pathlib.Path,
) -> None:
    """Check the reviewed field behavior through one stdio request in all three projections."""
    _run_stable_paired_field_scenario(operation, tmp_path, _load_shared_field_scenario(scenario))


@pytest.mark.parametrize(
    "scenario",
    [
        _make_reachability_scenario(
            "function v = consumer(flag)\ns = struct('x',1);\nv = s.x + s.x;\nend\n",
            usage_readers=((2, 6, False), (2, 12, False)),
            consumed="required",
            rendered_reader_columns=(6, 12),
        ),
    ],
    ids=["double"],
)
@pytest.mark.parametrize("operation", ["field_path", "sampled", "counts"])
def test_runtime_matlab_same_line_field_columns(
    operation: _FieldRequest,
    scenario: _StableFieldScenario,
    tmp_path: pathlib.Path,
) -> None:
    """Preserve distinct UTF-16 start columns for same-line field reads across wire decoding and rendering."""
    _run_stable_paired_field_scenario(operation, tmp_path, scenario)


def test_runtime_matlab_field_path_attempt_budget(tmp_path: pathlib.Path) -> None:
    """Exercise the real Python adapter, JSON-RPC transport, and TypeScript FieldPathProvider for field-path usages."""
    _run_paired_field_scenarios("field_path", tmp_path)


@pytest.mark.parametrize("site_mode", ["sampled", "counts"])
def test_runtime_matlab_struct_shape_attempt_budget(tmp_path: pathlib.Path, site_mode: StructShapeSiteMode) -> None:
    """Exercise the real Python adapter, JSON-RPC transport, and TypeScript FieldPathProvider for struct shape."""
    _run_paired_field_scenarios(site_mode, tmp_path)


@pytest.mark.parametrize("cause", ["workspace_discovery", "release_unavailable"])
@pytest.mark.parametrize("read", ["dynamic", "literal"])
@pytest.mark.parametrize("operation", ["field_path", "sampled", "counts"])
def test_runtime_matlab_field_coverage(tmp_path: pathlib.Path, operation: _FieldRequest, read: _HelperRead, cause: _WorkspaceCause) -> None:
    """Keep workspace coverage and evidence counts distinct after excluding a helper on the client."""
    # compare complete and partial discovery for the same source and exclusion
    if cause == "workspace_discovery":
        _run_field_coverage_scenario(operation, tmp_path / "complete", _FieldCoverageCase(read))
    _run_field_coverage_scenario(operation, tmp_path, _FieldCoverageCase(read, cause))


@pytest.mark.parametrize("size", [39, 40, 41, 80], ids=str)
def test_runtime_matlab_field_path_coverage(tmp_path: pathlib.Path, size: int) -> None:
    """Keep the effect of an existence check beyond the field-path candidate sample."""
    _run_coverage_size_scenario("field_path", tmp_path, size)


@pytest.mark.parametrize("size", [39, 40, 41, 80, 1024, 1025], ids=str)
@pytest.mark.parametrize("site_mode", ["sampled", "counts"])
def test_runtime_matlab_struct_shape_coverage(tmp_path: pathlib.Path, site_mode: StructShapeSiteMode, size: int) -> None:
    """Preserve coverage counts across the MATLAB server, Python adapter and renderer."""
    _run_coverage_size_scenario(site_mode, tmp_path, size)


@pytest.mark.parametrize("case", ["flat1024", "flat1025", "assignments420", "assignments", "excluded_helper", "nested_prefix"])
@pytest.mark.parametrize("site_mode", ["sampled", "counts"])
def test_runtime_matlab_struct_shape_sites(tmp_path: pathlib.Path, site_mode: StructShapeSiteMode, case: _SiteCase) -> None:
    """Preserve distinct field locations and publish only admitted contexts over stdio."""
    _run_site_context_scenario(site_mode, tmp_path, case)


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(_ShapeCounts("read", 3, 1), id="read-beyond"),
        pytest.param(_ShapeCounts("read", 3, 1, "admitted"), id="read-admitted"),
        pytest.param(_ShapeCounts("read", 3, 1, "first"), id="read-first"),
        pytest.param(_ShapeCounts("read", 2, 1), id="read-within"),
        pytest.param(_ShapeCounts("read", 0, 4), id="read-only"),
        pytest.param(_ShapeCounts("read", 4, 4), id="read-many"),
        pytest.param(_ShapeCounts("read", 2, 3), id="read-mixed"),
        pytest.param(_ShapeCounts("check", 2, 1), id="check-beyond"),
        pytest.param(_ShapeCounts("check", 2, 1, "admitted"), id="check-admitted"),
        pytest.param(_ShapeCounts("check", 2, 1, "first"), id="check-first"),
        pytest.param(_ShapeCounts("check", 1, 1), id="check-within"),
        pytest.param(_ShapeCounts("check", 0, 3), id="check-only"),
        pytest.param(_ShapeCounts("check", 3, 4), id="check-many"),
        pytest.param(_ShapeCounts("check", 1, 3), id="check-mixed"),
        pytest.param(_ShapeCounts("producer", 0, 4), id="producer"),
        pytest.param(_ShapeCounts("nested", 3, 1), id="nested"),
        pytest.param(_ShapeCounts("read", 3, 1, "stale"), id="stale"),
        pytest.param(_ShapeCounts("read", 1, 1, "admitted", dot_folder=True), id="dot-admitted"),
        pytest.param(_ShapeCounts("read", 1, 1, dot_folder=True), id="dot-ignored"),
    ],
)
@pytest.mark.parametrize("site_mode", ["sampled", "counts"])
def test_runtime_matlab_struct_shape_counts(tmp_path: pathlib.Path, site_mode: StructShapeSiteMode, case: _ShapeCounts) -> None:
    """Count all excluded occurrences and verify revisions beyond the sample."""
    _run_shape_counts_scenario(tmp_path, site_mode, case)


def test_runtime_matlab_field_path_target_revision(tmp_path: pathlib.Path) -> None:
    """A field selection cannot move to a replacement source during analysis."""
    _run_paired_field_scenarios("field_path", tmp_path, scenario_group="replace_target")


@pytest.mark.parametrize("site_mode", ["sampled", "counts"])
def test_runtime_matlab_struct_shape_target_revision(tmp_path: pathlib.Path, site_mode: StructShapeSiteMode) -> None:
    """A struct selection cannot move to a replacement source during analysis."""
    _run_paired_field_scenarios(site_mode, tmp_path, scenario_group="replace_target")


def _move_producer(helper_file: pathlib.Path) -> None:
    # leave a valid range at the old position so only a revision check detects the change
    source = helper_file.read_bytes()
    assignment = b"cfg.value = 10;"
    assert source.count(assignment) == 1
    helper_file.write_bytes(source.replace(assignment, b"cfg.other = 99;\n" + assignment))


def _request_analysis(
    ls: MatlabLanguageServer,
    operation: _FieldRequest,
    method_name: str,
    requested_depth: int,
    consumer_file: pathlib.Path,
    helper_file: pathlib.Path,
    *,
    change_before_verification: bool,
) -> FieldPathUsagesResult | StructShapeResult:
    """Check the wire evidence of the successful attempt before the adapter consumes it."""
    send = ls.server.send_request

    def deliver(method: str, params: dict[str, Any] | None = None) -> object:
        payload = send(method, params)
        if method == method_name:
            if change_before_verification:
                _move_producer(helper_file)
            else:
                # check both files against the current bytes, including after a retry
                records = cast(dict[str, Any], payload)["sources"]
                assert len(records) == 2
                assert {pathlib.Path(PathUtils.uri_to_path(r["uri"])): r["rawByteSha256"] for r in records} == {
                    path: hashlib.sha256(path.read_bytes()).hexdigest() for path in (consumer_file, helper_file)
                }
        return payload

    with patch.object(ls.server, "send_request", deliver):
        line, character = (2, 10) if operation == "field_path" else (1, 0)
        return _request_field_operation(ls, operation, _capture_target(ls, "src/consumer.m", line, character), max_depth=requested_depth)


def _check_verified_snippets(ls: MatlabLanguageServer, root: pathlib.Path, helper_file: pathlib.Path) -> FieldPathUsagesResult:
    """Render a successful field result after the producer has moved on disk."""
    from serena.project import Project
    from serena.repl.api.lsp_api import LspApi

    agent = MagicMock()
    agent.serena_config.default_max_tool_answer_chars = 10000
    project = agent.get_active_project_or_raise.return_value
    project.read_file.side_effect = lambda path: (root / path).read_text(encoding="utf-8")
    project.retrieve_content_around_line.side_effect = lambda **kw: Project.retrieve_content_around_line(project, **kw)
    project.get_language_server_manager_or_raise.return_value.get_language_server.return_value = ls
    lookup = ls.request_field_path_usages_with_status

    # move the producer after the adapter returns and before the API assembles the answer
    def deliver(target: BoundPositionTarget, **kwargs: Any) -> FieldPathUsagesResult:
        result = lookup(target, **kwargs)
        _move_producer(helper_file)
        return result

    api = LspApi(agent)
    with patch.object(ls, "request_field_path_usages_with_status", deliver):
        answer = api.find_field_path_usages(relative_path="src/consumer.m", regex=r"cfg[.](value)", include_snippets=True)
    rendered = json.loads(answer.represent())
    assert rendered["status"] == "complete"
    producer = next(iter(rendered["producers"]["by_file"].values()))[0]
    assert producer["line"] == 3
    assert producer["expression"] == "cfg.value = 10"
    assert producer["snippet"] == "cfg.value = 10;"
    return answer.result


@pytest.mark.parametrize("operation", ["field_path", "sampled", "counts"])
def test_runtime_matlab_field_result_revision(operation: _FieldRequest, tmp_path: pathlib.Path) -> None:
    """Reject a producer changed after analysis and before local verification."""
    _run_paired_field_scenarios(operation, tmp_path, scenario_group="before_verification")


def test_runtime_matlab_verified_field_snippets(tmp_path: pathlib.Path) -> None:
    """Keep each snippet attached to the verified source of its occurrence."""
    _run_paired_field_scenarios("field_path", tmp_path, scenario_group="before_render")


@dataclass(frozen=True)
class _ShapeProjectionCase:
    """One width-and-depth fixture for struct-shape projection over stdio."""

    include_z: bool
    max_depth: int


def _projection_consumer_source(*, include_z: bool) -> str:
    """Build the 32-group recursive-visitor fixture with or without the 33rd field ``z``."""
    leaf_args = ", ".join(f"'f{i}', {i}" for i in range(31))
    group_entries = [f"'g{i}', t" for i in range(32)]
    if include_z:
        group_entries.append("'z', 1")
    group_args = ", ".join(group_entries)
    return "\n".join(
        [
            "function y = consumer()",
            f"t = struct({leaf_args});",
            f"s = struct({group_args});",
            "y = encode(s);",
            "end",
            "function text = encode(value)",
            "text = '';",
            "if isstruct(value)",
            "    keys = fieldnames(value);",
            "    for i = 1:numel(keys)",
            "        key = keys{i};",
            "        text = encode(value.(key));",
            "    end",
            "end",
            "end",
            "",
        ]
    )


def _check_struct_shape_projection(result: StructShapeResult, case: _ShapeProjectionCase) -> None:
    """Verify projected tree counts, causes, rendering, strictness and contract audit."""
    from serena.repl.api.lsp_api import IncompleteCoverageError, LspStructShape, LspStructShapeRenderer

    expected_groups = sorted(f"g{i}" for i in range(32))
    assert result.max_depth == case.max_depth
    assert result.truncated_by_depth is (case.max_depth == 1)
    assert result.truncated_by_field_limit is (case.include_z and case.max_depth == 2)
    assert result.unresolved_candidate_count == (2 if case.include_z else 0)
    assert len(result.unresolved_candidates) == (2 if case.include_z else 0)

    # verify field structure, per-category coverage and leaf evidence for each depth/width cell
    causes_by_kind = {cause.kind: cause.affects for cause in result.coverage.causes}
    if case.include_z:
        assert {candidate.expression for candidate in result.unresolved_candidates} == {"fieldnames(value)", "value.(key)"}
    if case.include_z and case.max_depth == 1:
        assert result.field_count == 33
        assert list(result.fields) == [*expected_groups, "z"]
        assert (result.status, result.produced_status, result.consumed_status) == ("partial", "complete", "partial")
        assert causes_by_kind == {"unresolved_candidates": ("consumed",)}
        for name in expected_groups:
            group = result.fields[name]
            assert group.truncated_by_depth is True
            assert group.children == {}
            assert (group.produced, group.consumed, group.has_existence_check, group.status) == ("always", "optional", True, "complete")
        leaf_z = result.fields["z"]
        assert leaf_z.truncated_by_depth is False
        assert leaf_z.children == {}
        assert (leaf_z.produced, leaf_z.consumed, leaf_z.has_existence_check, leaf_z.status) == ("always", "optional", True, "complete")
        assert (leaf_z.producer_count, leaf_z.reader_count, leaf_z.existence_check_count) == (1, 1, 1)
        expected_sites = 1 if result.site_mode == "sampled" else 0
        assert (len(leaf_z.producers), len(leaf_z.readers), len(leaf_z.existence_checks)) == (expected_sites,) * 3
    elif case.include_z and case.max_depth == 2:
        assert result.field_count == 1024
        assert list(result.fields) == expected_groups
        assert "z" not in result.fields
        assert (result.status, result.produced_status, result.consumed_status) == ("partial", "partial", "partial")
        assert causes_by_kind == {
            "unresolved_candidates": ("consumed",),
            "field_limit": ("produced", "consumed"),
        }
        assert all(not result.fields[name].truncated_by_depth and len(result.fields[name].children) == 31 for name in expected_groups)
    elif not case.include_z and case.max_depth == 1:
        assert result.field_count == 32
        assert list(result.fields) == expected_groups
        assert (result.status, result.produced_status, result.consumed_status) == ("complete", "complete", "complete")
        assert causes_by_kind == {}
        assert all(result.fields[name].truncated_by_depth and not result.fields[name].children for name in expected_groups)
    else:
        assert result.field_count == 1024
        assert list(result.fields) == expected_groups
        assert (result.status, result.produced_status, result.consumed_status) == ("complete", "complete", "complete")
        assert causes_by_kind == {}
        assert all(not result.fields[name].truncated_by_depth and len(result.fields[name].children) == 31 for name in expected_groups)

    # check normal and short answers from the renderer
    agent = MagicMock()
    normal_budget = 600_000
    normal_answer = LspStructShape(result, LspStructShapeRenderer(agent, normal_budget)).represent()
    assert len(normal_answer) <= normal_budget
    assert normal_answer.startswith("WARNING:") == (result.status == "partial")
    header, body = normal_answer.split("\n", 1) if result.status == "partial" else ("", normal_answer)
    rendered = json.loads(body)
    assert rendered["field_count"] == result.field_count
    assert rendered["truncated_by_depth"] is (case.max_depth == 1)
    assert rendered["truncated_by_field_limit"] is (case.include_z and case.max_depth == 2)
    assert ("site_contexts" in rendered) == (result.site_mode == "sampled")
    if case.include_z and case.max_depth == 1:
        assert "fields=33" in header
        assert "truncated_by_depth=true" in header
        assert "field_limit=true" not in header
        assert "z" in rendered["fields"]
    elif case.include_z and case.max_depth == 2:
        assert "fields=1024" in header
        assert "field_limit=true" in header
        assert "truncated_by_depth=true" not in header
        assert "z" not in rendered["fields"]
    for short_budget in (150, 200):
        short_answer = LspStructShape(result, LspStructShapeRenderer(agent, short_budget)).represent()
        assert len(short_answer) <= short_budget
        assert f"fields={result.field_count}" in short_answer
        if case.max_depth == 1:
            assert "truncated_by_depth=true" in short_answer
        if case.include_z and case.max_depth == 1:
            assert short_answer.startswith("WARNING:")
            assert "field_limit=true" not in short_answer
        elif case.include_z and case.max_depth == 2:
            assert short_answer.startswith("WARNING:")
            assert "field_limit=true" in short_answer

    # verify strict coverage enforcement and sound audit skipping
    truncated = result.truncated_by_depth or result.truncated_by_field_limit
    if result.status == "complete" and not truncated:
        IncompleteCoverageError.check("get_struct_shape", result.status, truncated=truncated)
    else:
        with pytest.raises(IncompleteCoverageError):
            IncompleteCoverageError.check("get_struct_shape", result.status, truncated=truncated)

    audit = result.audit_contract(include_dead_writes=True)
    if case.max_depth == 1:
        assert audit.status == "partial"
        assert audit.findings == ()
        assert set(expected_groups) <= set(audit.skipped_partial_paths)
    elif case.include_z:
        assert audit.status == "partial"
        assert audit.findings == ()
    else:
        assert audit.status == "complete"
        assert audit.findings == ()
        assert audit.skipped_partial_paths == ()


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(_ShapeProjectionCase(include_z=True, max_depth=1), id="with-z-depth1"),
        pytest.param(_ShapeProjectionCase(include_z=True, max_depth=2), id="with-z-depth2"),
        pytest.param(_ShapeProjectionCase(include_z=False, max_depth=1), id="exact-depth1"),
        pytest.param(_ShapeProjectionCase(include_z=False, max_depth=2), id="exact-depth2"),
    ],
)
@pytest.mark.parametrize("site_mode", ["sampled", "counts"])
def test_runtime_matlab_struct_shape_projection(
    tmp_path: pathlib.Path,
    site_mode: StructShapeSiteMode,
    case: _ShapeProjectionCase,
) -> None:
    """Count only returned struct fields when recursive visitors analyze deeper than ``max_depth``."""
    label = f"{'with_z' if case.include_z else 'exact'}_d{case.max_depth}"
    session = _FieldTestSession(
        site_mode,
        tmp_path,
        f"projection_{label}",
        _projection_consumer_source(include_z=case.include_z),
        "makeConfig",
        "function cfg = makeConfig()\ncfg = struct();\nend\n",
        helper_directory="src",
    )

    def request(ls: MatlabLanguageServer, _consumer: pathlib.Path, _helper: pathlib.Path) -> _FieldAnalysisResult:
        target = _capture_target(ls, "src/consumer.m", 2, 0)
        return _request_field_operation(ls, site_mode, target, max_depth=case.max_depth)

    outcome = session.run(request)
    assert outcome.error is None
    result = outcome.result
    assert isinstance(result, StructShapeResult)
    assert result.site_mode == site_mode
    _check_struct_shape_projection(result, case)
