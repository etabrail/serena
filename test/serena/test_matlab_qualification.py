"""Exercise the independent acceptance checks without a MATLAB installation."""

# SPDX-License-Identifier: MIT
import argparse
import asyncio
import json
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from scripts.probe_matlab_pair import CACHE, IncompleteAnalysis
from scripts.qualify_matlab_pair import (
    PROJECTS,
    PUBLIC,
    TOY,
    TOY_WORKER,
    CoverageBlocked,
    Trial,
    check_cache_origins,
    check_codec_links,
    check_consumers,
    check_depth_refusal,
    check_golden_shape,
    check_multipath_shape,
    codec_origins,
    compare_inputs,
    compare_runs,
    configure_batch_inputs,
    expected_changes,
    partial_references,
    prepared_bin_edit,
    run_matrix,
)
from scripts.qualify_matlab_toy import ReleaseRoutes, handle_targets


def test_batch_dispatch_requires_both_sites_and_complete_status() -> None:
    binding = {"edge_kind": "function_handle", "range": {"start": {"line": 7, "character": 24}}}
    invocation = {"edge_kind": "direct_call", "range": {"start": {"line": 8, "character": 43}}}
    target = {"qualified_name": "aa.study.methodReplay", "sites": [binding, invocation]}
    response = {"status": "complete", "workspace_callees": [target]}
    assert handle_targets(response) == ["aa.study.methodReplay"]
    assert handle_targets({**response, "unresolved_sites": []}) == ["aa.study.methodReplay"]
    for change in ({"status": "partial"}, {"unresolved_sites": [{}]}, {"workspace_callees": [{**target, "sites": [binding]}]}):
        with pytest.raises(RuntimeError):
            handle_targets({**response, **change})


def test_release_routes_match_each_test_to_its_publisher() -> None:
    routes = ReleaseRoutes(
        1, ("publish01", "publish02"), {"TestRelease/release02": "publish01"}, {"publish01": [["relay.team03.rank", "relay.live.cutoff"]]}
    )
    chain = [
        f"{routes.SOURCE}::cutoff",
        "matlab/src/+relay/+team03/rank.m::rank",
        "matlab/src/+relay/publish01.m::publish01",
        "matlab/tests/TestRelease.m::TestRelease/release02",
    ]
    test = {"relative_path": "matlab/tests/TestRelease.m", "test_symbol": "TestRelease/release02", "distance": 3, "call_chain": chain}
    assert routes.selection({"impacted_tests": [test]}) == routes.affected
    wrong = [*chain[:2], "matlab/src/+relay/publish02.m::publish02", chain[-1]]
    detour = [chain[0], "matlab/src/+relay/+team02/rank.m::rank", *chain[2:]]
    for selection in ([], [test, test], [{**test, "call_chain": wrong}], [{**test, "distance": 2}], [{**test, "call_chain": detour}]):
        with pytest.raises(RuntimeError):
            routes.selection({"impacted_tests": selection})


def test_private_reference_evidence_retains_the_unresolved_sites() -> None:
    sites = {"tailQuantile.m": {}, "finalize.m": {}}
    candidates = [{"relative_path": "worker.m", "expression": "run(startupFile)"}]
    status = {"unresolved_candidates_total": 1, "unresolved_candidates": candidates, "symbol_scope": "workspace"}
    evidence = "WARNING: partial\n" + json.dumps(sites) + "\n" + json.dumps(status)
    assert partial_references(evidence) == {"confirmed": sites, "candidates": candidates, "unresolved": 1, "scope": "workspace"}


def test_solver_rename_requires_the_file_dependency_and_help_example() -> None:
    change = PUBLIC["resell-mattress"]
    old = change.old.encode()
    source = {
        change.file: b"function " + old + b"()\n%   annualIrr = sim." + old + b"()\n",
        "SimulationCache.m": b'files = ["' + old + b'.m"];',
        "caller.m": (b"sim." + old + b"()\n") * 4,
    }
    expected = expected_changes(source, change, True)
    for name in ["SimulationCache.m", change.file.replace(change.old, change.new)]:
        missed = expected.copy()
        prefix, _, suffix = expected[name].rpartition(change.new.encode())
        missed[name] = prefix + old + suffix
        with pytest.raises(RuntimeError, match="Unexpected changes"):
            compare_inputs(expected, missed)


@pytest.mark.parametrize("strict", [False, True])
def test_partial_analysis_cannot_authorize_any_edit(tmp_path: Path, strict: bool) -> None:
    project = tmp_path / "jam-da"
    subprocess.run(["git", "init", "-q", str(project)], check=True)
    path = project / CACHE
    path.parent.mkdir(parents=True)
    original = b"findKeyIndex()\nfindKeyIndex()\nfunction findKeyIndex()\nend\n"
    path.write_bytes(original)
    probe = MagicMock()
    probe.record = {"operations": []}
    calls = []

    async def call(method: str, **params: object) -> str:
        calls.append(method)
        probe.record["operations"].append({"operation": method})
        if params.get("require_complete"):
            raise IncompleteAnalysis("IncompleteCoverageError: find_referencing_symbols coverage is partial.")
        return "WARNING: Reference results are partial (scope: workspace)\n{}"

    probe.call = call
    with pytest.raises(CoverageBlocked):
        asyncio.run(Trial(project, probe, tmp_path, strict).refactor("local"))
    assert path.read_bytes() == original
    assert calls == ["find_referencing_symbols"] * (2 if strict else 1)
    assert probe.record["operations"][0]["coverage"] == "partial"


@pytest.mark.parametrize("project", ["jam-ba", TOY])
def test_expected_edit_requires_handle_and_preserves_unrelated_content(project: str) -> None:
    change = PROJECTS[project].local
    start = {change.file: b"cellfun(@tailScoreCount, bins)\r\nfunction n=tailScoreCount(s)\r\n", "golden.json": b"baseline"}
    expected = expected_changes(start, change, False)
    assert expected[change.file] == b"cellfun(@countTailScores, bins)\r\nfunction n=countTailScores(s)\r\n"
    with pytest.raises(RuntimeError, match="golden.json"):
        compare_inputs(expected, {**expected, "golden.json": b"modified"})
    with pytest.raises(RuntimeError, match="finalize.m"):
        compare_inputs(expected, {**expected, change.file: start[change.file].replace(b"n=tailScoreCount", b"n=countTailScores")})


@pytest.mark.parametrize("width", [8, 12])
def test_prepared_bin_edit_preserves_nesting(width: int) -> None:
    margin = " " * width
    original = (
        "binCounts = double(cellfun(@numel, state.binScores));\n\nfor b = 1:nBins\n"
        + margin
        + "cleanMaxVals(b) = max(double(state.binScores{b}));"
    )
    needle, replacement = prepared_bin_edit(original)
    assert needle == original
    assert replacement.splitlines()[-6:] == [
        margin + line
        for line in (
            "if prepared",
            "    sortedScores = scores.sortedScoresDesc;",
            "    cleanMaxVals(b) = sortedScores(1);",
            "else",
            "    cleanMaxVals(b) = max(double(scores));",
            "end",
        )
    ]


@pytest.mark.parametrize("selection", [None, ["jam-ba"], ["jam-da", "resell-mattress"]])
def test_routine_qualification_uses_only_the_toy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, selection: list[str] | None) -> None:
    args = argparse.Namespace(root=tmp_path, project=selection, interface=None, case=["trace", "unbound"], repeats=1, jobs=1)
    execute = AsyncMock(return_value={"status": "passed"})
    monkeypatch.setattr("scripts.qualify_matlab_pair.execute", execute)
    monkeypatch.setattr("scripts.qualify_matlab_pair.revision", lambda repo: "current")
    asyncio.run(run_matrix(args, MagicMock(), tmp_path))
    expected = [(name, "trace") for name in (selection or [TOY])]
    if selection is None:
        expected.append((TOY, "unbound"))
    assert {(c.args[0].name, c.args[4], c.args[3]) for c in execute.await_args_list} == {
        (name, case, interface) for name, case in expected for interface in ("tools", "REPL")
    }


def test_default_toy_tasks_cover_both_interfaces_without_pressure_or_real_repositories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    args = argparse.Namespace(root=tmp_path, project=None, interface=None, case=None, repeats=1, jobs=1)
    execute = AsyncMock(return_value={"status": "passed"})
    monkeypatch.setattr("scripts.qualify_matlab_pair.execute", execute)
    monkeypatch.setattr("scripts.qualify_matlab_pair.revision", lambda repo: "current")
    monkeypatch.setattr("scripts.qualify_matlab_pair.git", lambda *args: "historical")
    asyncio.run(run_matrix(args, MagicMock(), tmp_path))
    cases = {
        "trace",
        "unbound",
        "refuse",
        "historical",
        "local",
        "public",
        "fields",
        "seed",
        "waveform",
        "json",
        "scenario",
        "batch",
        "handle",
        "items",
        "mitigation",
        "scale-small",
        "scale-medium",
        "scale-large",
        "wide",
        "chain",
    }
    assert {(c.args[0].name, c.args[4], c.args[3]) for c in execute.await_args_list} == {
        (TOY, case, interface) for case in cases for interface in ("tools", "REPL")
    }


def test_toy_uses_its_own_reference_and_can_drop_both_bindings(tmp_path: Path) -> None:
    project = tmp_path / TOY
    template = project / "reference/matlab/startup.m.in"
    template.parent.mkdir(parents=True)
    template.write_text("fixture")
    environment = {"JAM_BA_REFERENCE_ROOT": "live", "MATLAB_LSP_BATCH_INPUTS": "old"}
    trial = {"case": "trace", "revision": "current"}
    configure_batch_inputs(project, MagicMock(), trial, environment)
    external = tmp_path / "reference"
    assert (external / "matlab/startup.m").read_text() == "fixture"
    assert json.loads(environment["MATLAB_LSP_BATCH_INPUTS"]) == {
        "worker": str(project / TOY_WORKER),
        "inputs": {"repoRoot": str(project), "referenceRoot": str(external)},
        "independentInput": "referenceRoot",
    }
    configure_batch_inputs(project, MagicMock(), {"case": "unbound"}, environment)
    assert "MATLAB_LSP_BATCH_INPUTS" not in environment


@pytest.mark.parametrize("second_input", ["referenceRoot", "repoRoot"])
def test_unbound_requires_two_distinct_worker_sites(tmp_path: Path, second_input: str) -> None:
    probe = MagicMock()
    probe.record = {"operations": []}
    queries = []

    async def call(method: str, **params: object) -> str:
        probe.record["operations"].append({"operation": method})
        if params.get("require_complete"):
            queries.append(params["name_path"])
            raise IncompleteAnalysis("IncompleteCoverageError: find_referencing_symbols coverage is partial.")
        candidates = [
            {"relative_path": TOY_WORKER, "expression": f"run(fullfile({root}, 'matlab', 'startup.m'))"}
            for root in ("repoRoot", second_input)
        ]
        return "WARNING: partial\n{}\n" + json.dumps({"unresolved_candidates_total": 2, "unresolved_candidates": candidates})

    probe.call = call
    trial = Trial(tmp_path / TOY, probe, tmp_path, True)
    if second_input == "referenceRoot":
        asyncio.run(trial.unbound())
        assert queries == ["tailQuantile", "gpdTailQuantile"]
        assert probe.record["outcome"] == "refused"
    else:
        with pytest.raises(RuntimeError, match="Unexpected partial sites"):
            asyncio.run(trial.unbound())


def test_shape_checks_nested_production_across_distinct_compile_cases() -> None:
    parent = {"kind": "struct", "fields": [{"name": "cfg", "value": {"kind": "struct", "fields": []}}]}
    child = {
        "kind": "struct",
        "fields": [{"name": "cfg", "value": {"kind": "struct", "fields": [{"name": "rate", "value": {"kind": "numeric"}}]}}],
    }
    cases = [{"kind": "compile", "output": v} for v in (parent, child)] + [{"kind": "jammer"}]
    fields = {"cfg": {"produced": "always", "children": {"rate": {"produced": "conditional"}}}}
    assert check_golden_shape(cases, fields) == dict(cases=2, observed=2, common=1, additional=[])
    with pytest.raises(RuntimeError, match="cfg.rate"):
        check_golden_shape(cases, {"cfg": {"produced": "always"}, "rate": {"produced": "conditional"}})
    for wrong in ("always", "never"):
        fields["cfg"]["children"]["rate"]["produced"] = wrong
        with pytest.raises(RuntimeError, match="cfg.rate"):
            check_golden_shape(cases, fields)


def test_phase2_shape_budget_and_strict_retry(tmp_path: Path) -> None:
    probe = MagicMock()
    probe.record = {"operations": []}
    calls = []

    async def call(method: str, **params: object) -> str:
        calls.append(params)
        probe.record["operations"].append({})
        if params.get("require_complete"):
            raise IncompleteAnalysis("IncompleteCoverageError: get_struct_shape coverage is partial.")
        return 'WARNING: partial\n{"status":"partial"}'

    probe.call = call
    trial = Trial(tmp_path / "jam-da", probe, tmp_path, True)
    with pytest.raises(CoverageBlocked):
        asyncio.run(trial.query("get_struct_shape", max_depth=8))
    assert [q["max_answer_chars"] for q in calls] == [500000, 500000]
    assert not calls[1].get("require_complete")
    assert probe.record["operations"][-1]["diagnostic_only"]


def test_shallow_view_must_be_refused_for_depth_alone() -> None:
    view = dict(
        status="complete",
        produced_status="complete",
        consumed_status="complete",
        truncated_by_depth=True,
        truncated_by_field_limit=False,
        unresolved_candidate_count=0,
        coverage_causes=[],
    )
    check_depth_refusal(view)
    for change in (
        dict(truncated_by_depth=False),
        dict(truncated_by_field_limit=True),
        dict(unresolved_candidate_count=1),
        dict(consumed_status="partial"),
        dict(coverage_causes=["unresolved_candidates"]),
    ):
        with pytest.raises(RuntimeError, match="depth limit"):
            check_depth_refusal({**view, **change})


@pytest.mark.parametrize("phase5,count", [(False, 285), (True, 333)])
def test_multipath_inventory_rejects_missing_fields_and_producers(phase5: bool, count: int) -> None:
    tree = {"field_count": count, "fields": {str(i): {"produced": "never"} for i in range(count)}}
    with pytest.raises(RuntimeError, match="producer inventory"):
        check_multipath_shape(tree, phase5)
    tree["fields"].pop("0")
    with pytest.raises(RuntimeError, match="field inventory"):
        check_multipath_shape(tree, phase5)


def test_codec_checks_every_path_and_preserves_both_channel_sources() -> None:
    expected = codec_origins()
    assert len(expected) == 44
    tree: dict = {"fields": {}, "site_contexts": []}
    codec = "matlab/tests/+testutil/typedJsonCodec.m"
    parity = "matlab/tests/+testutil/verifyScenarioParity.m"
    extra = {
        "metadata.channel.guardSymbols": (31, 59),
        "metadata.generator.channel.jammerMeanPower": (33, 52),
        "metadata.generator.channel.refSamplePower": (35, 52),
    }
    for path, sources in expected.items():
        children = tree["fields"]
        for part in path.split("."):
            node = children.setdefault(part, {})
            children = node.setdefault("children", {})
        node["status"] = "partial"
        readers = [(codec, 70, 48), (parity, 36, 48)]
        if path in extra:
            readers.append(("matlab/tests/TestScenarioCompiler.m", *extra[path]))
        for role, sites in (("producer", sources), ("reader", readers), ("existence_check", [(codec, 65, 5), (parity, 27, 16)])):
            node[role + "_count"] = len(sites)
            node[role + "s"] = []
            for file, line, column in sites:
                node[role + "s"].append({"context_id": len(tree["site_contexts"]), "line": line, "character": column})
                tree["site_contexts"].append({"relative_path": file, "conditional": True})
    links = check_codec_links(tree)
    assert len(links["metadata.generator.channel.pSignal"]["producers"]) == 2
    assert links["metadata.waveform.symbolPower"]["status"] == "partial"
    node = tree["fields"]["metadata"]["children"]["waveform"]["children"]["symbolPower"]
    node["existence_checks"][0]["line"] += 1
    with pytest.raises(RuntimeError, match="existence_check sites"):
        check_codec_links(tree)
    node["existence_checks"][0]["line"] -= 1
    node["readers"].pop()
    with pytest.raises(RuntimeError, match="reader sites"):
        check_codec_links(tree)


def test_cache_hit_requires_the_same_namespace_and_source_positions() -> None:
    names = ["txRRC", "rxRRC", "L", "beta", "span", "numTaps", "delaySamples", "gain"]
    tree = {
        "status": "partial",
        "unresolved_candidate_count": 1,
        "site_contexts": {1: {"relative_path": "matlab/src/+aa/iqRrcChain.m"}},
        "fields": {
            key: {"producer_count": 1, "producers": [{"context_id": 1, "line": line, "character": 6}]} for line, key in enumerate(names, 64)
        },
    }
    assert check_cache_origins("iqRrcChain", tree)["status"] == "partial"
    with pytest.raises(RuntimeError, match="cache members"):
        check_cache_origins("iqWaveform", tree)
    tree["fields"]["gain"]["producers"][0]["line"] = 70
    with pytest.raises(RuntimeError, match="gain cache origin"):
        check_cache_origins("iqRrcChain", tree)


@pytest.mark.parametrize("line, count", [(20, 3), (17, 4)])
def test_consumer_check_rejects_swapped_reader_or_incomplete_sample(line: int, count: int) -> None:
    name = {
        "producer_count": 1,
        "producers": [{"context_id": "source", "line": 4, "character": 6}],
        "reader_count": count,
        "readers": [
            {"context_id": "test", "line": line, "character": 57},
            {"context_id": "codec", "line": 70, "character": 48},
            {"context_id": "parity", "line": 36, "character": 48},
        ],
    }
    tree = {
        "fields": {"metadata": {"children": {"model": {"children": {"name": name}}}}},
        "site_contexts": {
            "source": {"relative_path": "matlab/config/iqScenarioModel.m"},
            "test": {"relative_path": "matlab/tests/TestScenarioCompiler.m"},
            "codec": {"relative_path": "matlab/tests/+testutil/typedJsonCodec.m"},
            "parity": {"relative_path": "matlab/tests/+testutil/verifyScenarioParity.m"},
        },
    }
    with pytest.raises(RuntimeError, match="metadata.model.name reader"):
        check_consumers(tree, {})


def test_interface_comparison_uses_disk_changes_and_coverage(tmp_path: Path) -> None:
    for route in ("tools", "REPL"):
        folder = tmp_path / "jam-da" / route / "local" / "1"
        folder.mkdir(parents=True)
        record = {
            "repository": "jam-da",
            "case": "local",
            "interface": route,
            "status": "passed",
            "operations": [{"operation": "find_referencing_symbols", "coverage": "complete", "seconds": 1.0}],
        }
        (folder / "result.json").write_text(json.dumps(record))
        (folder / "changes.diff").write_bytes(b"same edit")
    assert compare_runs(tmp_path) == []
    other = tmp_path / "jam-da" / "tools" / "local" / "1"
    (other / "changes.diff").write_bytes(b"changed edit")
    assert len(compare_runs(tmp_path)) == 1
    (other / "changes.diff").write_bytes(b"same edit")
    receipt = other / "result.json"
    late = json.loads(receipt.read_text())
    late["operations"][0]["coverage"] = "partial"
    receipt.write_text(json.dumps(late))
    assert len(compare_runs(tmp_path)) == 1
