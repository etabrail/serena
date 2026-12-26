"""Unit tests for reference completeness rendering, unconditional FS sync, safe_delete guards, and file-change polling."""

from __future__ import annotations

import json
import os
import pickle
import threading
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from serena.code_editor import LanguageServerCodeEditor
from serena.config.serena_config import LanguageServerFileSystemSyncStrategy
from serena.ls_manager import LanguageServerFileChangeNotifier
from serena.repl.api.lsp_api import LspApi, LspReferenceCollection, LspReferenceCollectionRenderer
from serena.repl.facade import SUCCESS_RESULT
from serena.symbol import (
    LanguageServerSymbol,
    LanguageServerSymbolDictGrouper,
    ReferenceInLanguageServerSymbol,
    ReferencingLanguageServerSymbolsResult,
)
from solidlsp import ls_types
from solidlsp.ls import ReferenceLocationsResult
from solidlsp.ls_config import FilenameMatcher
from solidlsp.lsp_protocol_handler.lsp_types import FileChangeType, SymbolKind
from solidlsp.navigation import (
    AuthoritativeReferenceOccurrence,
    DroppedReferenceLocation,
    NavigationPosition,
    NavigationRange,
    NavigationUnresolvedCandidate,
    ReferenceCoverage,
)
from solidlsp.symbol_source import DiskSourceEvidence, SymbolSourceSnapshot


def _make_ref(name: str, rel_path: str, line: int) -> ReferenceInLanguageServerSymbol:
    rng: ls_types.Range = {
        "start": {"line": line, "character": 0},
        "end": {"line": line + 2, "character": 10},
    }
    raw: ls_types.UnifiedSymbolInformation = {
        "name": name,
        "kind": SymbolKind.Function,
        "range": rng,
        "selectionRange": rng,
        "location": {
            "uri": f"file:///repo/{rel_path}",
            "range": rng,
            "absolutePath": f"/repo/{rel_path}",
            "relativePath": rel_path,
        },
        "children": [],
    }
    return ReferenceInLanguageServerSymbol(symbol=LanguageServerSymbol(raw), line=line, character=4)


def _make_renderer(max_answer_chars: int) -> LspReferenceCollectionRenderer:
    agent = MagicMock()
    agent.serena_config.default_max_tool_answer_chars = 10_000
    grouper = LanguageServerSymbolDictGrouper(["relative_path", "kind"], ["kind"], collapse_singleton=True)
    return LspReferenceCollectionRenderer(agent, max_answer_chars, grouper)


def test_reference_collection_renderer_complete_output_is_plain_json() -> None:
    refs = [_make_ref("callerA", "a.m", 3)]
    contents = ["  3: foo(x);\n"]
    renderer = _make_renderer(max_answer_chars=10_000)

    rendered = LspReferenceCollection(refs, contents, renderer, completeness_warning=None).represent()

    parsed = json.loads(rendered)
    assert isinstance(parsed, dict)
    assert "a.m" in parsed


def test_reference_collection_renderer_surfaces_warning_in_all_branches() -> None:
    warning = "WARNING: Reference results are partial (scope: workspace, failed_files=1): 1 file failed"
    refs = [_make_ref(f"caller_{i}", f"dir_{i % 3}/file_{i}.m", i + 1) for i in range(6)]
    contents = [f"  {i}: " + ("x = targetFunction(arg);\n" * 6) for i in range(6)]

    # 1. Full JSON branch
    full = LspReferenceCollection(refs, contents, _make_renderer(20_000), completeness_warning=warning).represent()
    assert full.startswith(f"{warning}\n")
    json_body = full[len(warning) + 1 :]
    assert isinstance(json.loads(json_body), dict)

    # 2. References without surrounding lines branch (smaller than full, larger than no-context)
    no_ctx_limit = len(full) - 50
    no_ctx = LspReferenceCollection(refs, contents, _make_renderer(no_ctx_limit), completeness_warning=warning).represent()
    assert "References without surrounding lines:" in no_ctx
    assert warning in no_ctx

    # 3. Reference counts per file branch (smaller than no-context, larger than per-file counts)
    per_file_limit = len(no_ctx) - 50
    per_file = LspReferenceCollection(refs, contents, _make_renderer(per_file_limit), completeness_warning=warning).represent()
    assert "Reference counts per file:" in per_file
    assert warning in per_file

    # 4. Summary ("Found N references.") branch (smaller than per-file counts, large enough for warning + summary)
    summary_limit = len(per_file) - 20
    summary = LspReferenceCollection(refs, contents, _make_renderer(summary_limit), completeness_warning=warning).represent()
    assert f"Found {len(refs)} references." in summary
    assert warning in summary

    # 5. Extreme tiny limit fallback (smaller than too_long_msg) still preserves warning
    tiny = LspReferenceCollection(refs, contents, _make_renderer(20), completeness_warning=warning).represent()
    assert "The answer is too long" in tiny
    assert tiny.startswith(f"{warning}\n")


def test_lsp_api_find_referencing_symbols_syncs_unconditionally_and_attaches_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    agent = MagicMock()
    agent.serena_config.default_max_tool_answer_chars = 10_000
    project = MagicMock()
    api = LspApi(agent)
    monkeypatch.setattr(api, "_get_project", lambda: project)

    ref = _make_ref("callerA", "caller.m", 2)
    retriever = MagicMock()
    retriever.find_referencing_symbols_with_status.return_value = ReferencingLanguageServerSymbolsResult(
        references=[ref],
        coverage=ReferenceCoverage(
            reason="1 workspace file failed",
            failed_files=("file:///repo/broken.m",),
            dropped_locations=(DroppedReferenceLocation(uri="file:///repo/ignored/a.m", reason="ignored_path"),),
        ),
    )
    monkeypatch.setattr(api, "_create_symbol_retriever", lambda: retriever)
    project.retrieve_content_around_line.return_value.to_display_string.return_value = "  2: foo();"

    collection = api.find_referencing_symbols("foo", relative_path="")

    project.ls_sync_file_system_changes.assert_called_once()
    assert collection.contents_around_references_ == ["  2: foo();"]
    assert collection.completeness_warning is not None
    assert "partial" in collection.completeness_warning
    assert "failed_files=1" in collection.completeness_warning
    assert "dropped_locations=1" in collection.completeness_warning
    assert "1 workspace file failed" in collection.completeness_warning
    assert collection.represent().startswith(f"{collection.completeness_warning}\n")


def _extract_evidence_json(rendered: str) -> dict:
    marker = "Incomplete reference evidence"
    idx = rendered.index(marker)
    after_header = rendered[idx:].split("\n", 1)[1]
    return json.loads(after_header)


def _make_candidate(
    rel_path: str | None,
    line: int,
    *,
    start_char: int = 4,
    end_char: int = 12,
    expression: str = "sharedFn",
    reason: str = "Unresolved conditional import",
    uri: str | None = None,
) -> NavigationUnresolvedCandidate:
    return NavigationUnresolvedCandidate(
        uri=uri or (f"file:///repo/{rel_path}" if rel_path else "file:///secret/outside.m"),
        relative_path=rel_path,
        range=NavigationRange(
            start=NavigationPosition(line=line, character=start_char),
            end=NavigationPosition(line=line, character=end_char),
        ),
        expression=expression,
        cause_code="conditional_import",
        reason=reason,
    )


def _make_unresolved_owner() -> AuthoritativeReferenceOccurrence:
    snapshot = SymbolSourceSnapshot(
        uri="file:///repo/script.m",
        relative_path="script.m",
        absolute_path="/repo/script.m",
        evidence=DiskSourceEvidence(raw_byte_sha256="a" * 64),
    )
    return AuthoritativeReferenceOccurrence(
        uri=snapshot.uri,
        relative_path=snapshot.relative_path,
        absolute_path=snapshot.absolute_path,
        range=NavigationRange(start=NavigationPosition(line=2, character=4), end=NavigationPosition(line=2, character=12)),
        role="identifier",
        source_snapshot=snapshot,
        unresolved_owner_reason="Ambiguous enclosing section",
    )


def test_find_referencing_symbols_partial_zero_confirmed_exposes_typed_result_and_actionable_mcp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = MagicMock()
    agent.serena_config.default_max_tool_answer_chars = 10_000
    project = MagicMock()
    api = LspApi(agent)
    monkeypatch.setattr(api, "_get_project", lambda: project)

    cand = _make_candidate(
        "matlab/src/condCaller.m",
        4,
        start_char=8,
        end_char=16,
        expression="sharedFn",
        reason="Unresolved conditional import of sharedFn",
    )
    ref_result = ReferencingLanguageServerSymbolsResult(
        references=[],
        coverage=ReferenceCoverage(
            reason="1 candidate reference unresolved",
            failed_files=("matlab/src/broken.m",),
            skipped_files=("matlab/src/huge.m",),
            unresolved_candidates=(cand,),
            dropped_locations=(DroppedReferenceLocation(uri="", reason="ignored_path"),),
        ),
    )
    retriever = MagicMock()
    retriever.find_referencing_symbols_with_status.return_value = ref_result
    monkeypatch.setattr(api, "_create_symbol_retriever", lambda: retriever)

    refs = api.find_referencing_symbols("sharedFn", relative_path="matlab/src/sharedFn.m")

    with pytest.raises(ValueError, match="find_referencing_symbols coverage is partial"):
        api.find_referencing_symbols("sharedFn", relative_path="matlab/src/sharedFn.m", require_complete=True)

    # retain typed evidence independently of the number of confirmed matches
    assert len(refs) == 0
    assert refs.references == []
    assert refs.result.coverage.status == "partial"
    assert refs.result.coverage.symbol_scope == "workspace"
    assert refs.result.coverage.unresolved_candidates == (cand,)
    assert refs.result.coverage.failed_files == ("matlab/src/broken.m",)
    assert refs.result.coverage.skipped_files == ("matlab/src/huge.m",)
    assert refs.result.coverage.dropped_locations == (DroppedReferenceLocation(uri="", reason="ignored_path"),)

    # 2. MCP output preserves WARNING, {} confirmed references, and actionable bounded evidence section
    rendered = refs.represent()
    assert refs.completeness_warning is not None
    assert rendered.startswith(f"{refs.completeness_warning}\n{{}}\n\nIncomplete reference evidence (0-based line/character;")
    evidence = _extract_evidence_json(rendered)
    assert evidence["status"] == "partial"
    assert evidence["symbol_scope"] == "workspace"
    assert evidence["non_exhaustive"] is True
    assert evidence["range_coordinates"] == "0-based line and UTF-16 character offsets"
    assert evidence["unresolved_candidates_total"] == 1
    assert "unresolved_candidates_omitted" not in evidence
    assert evidence["unresolved_candidates"] == [
        {
            "relative_path": "matlab/src/condCaller.m",
            "range": {"start": {"line": 4, "character": 8}, "end": {"line": 4, "character": 16}},
            "expression": "sharedFn",
            "reason": "Unresolved conditional import of sharedFn",
        }
    ]
    assert evidence["failed_files"] == ["matlab/src/broken.m"]
    assert evidence["skipped_files"] == ["matlab/src/huge.m"]
    assert evidence["dropped_locations_count"] == 1
    assert evidence["dropped_location_reasons"] == {"ignored_path": 1}


def test_reference_evidence_separates_unresolved_owners_from_possible_matches() -> None:
    """Count each kind of evidence independently, including items beyond the shared display limit."""
    candidate = _make_candidate("conditional.m", 1)
    owner = _make_unresolved_owner()
    result = ReferencingLanguageServerSymbolsResult(
        references=[],
        coverage=ReferenceCoverage(
            coverage_causes=("unresolved_candidates", "unresolved_owners"),
            unresolved_candidates=(candidate,),
            unresolved_owners=(owner,),
        ),
    )
    warning = LspApi._format_navigation_completeness_warning(result)
    assert warning is not None and "unresolved_candidates=1" in warning and "unresolved_owners=1" in warning
    rendered = LspReferenceCollection([], [], _make_renderer(10_000), completeness_warning=warning, result=result).represent()
    evidence = _extract_evidence_json(rendered)
    assert evidence["unresolved_candidates_total"] == evidence["unresolved_owners_total"] == 1
    assert [item["relative_path"] for item in evidence["unresolved_candidates"]] == ["conditional.m"]
    assert evidence["unresolved_owners"] == [
        {
            "relative_path": "script.m",
            "range": {"start": {"line": 2, "character": 4}, "end": {"line": 2, "character": 12}},
            "reason": "Ambiguous enclosing section",
        }
    ]

    # keep separate omitted counts when only the possible matches fit
    many = replace(
        result,
        coverage=replace(result.coverage, unresolved_candidates=tuple(_make_candidate("conditional.m", i) for i in range(30))),
    )
    shortened = LspReferenceCollection([], [], _make_renderer(50_000), result=many).represent()
    omitted = _extract_evidence_json(shortened)
    assert omitted["unresolved_candidates_omitted"] == 5
    assert omitted["unresolved_owners_omitted"] == 1
    tiny = LspReferenceCollection([], [], _make_renderer(40), result=many).represent()
    assert "unresolved_candidates=30" in tiny and "unresolved_owners=1" in tiny


def test_empty_outcomes_remain_distinct_across_complete_unsupported_and_partial() -> None:
    renderer = _make_renderer(10_000)

    # 1. Complete empty -> plain "{}"
    complete_res = ReferencingLanguageServerSymbolsResult(references=[])
    complete_coll = LspReferenceCollection([], [], renderer, completeness_warning=None, result=complete_res)
    assert complete_coll.represent() == "{}"
    assert complete_coll.result.coverage.status == "complete"

    # 2. Unsupported empty (no evidence) -> WARNING + "{}"
    unsupported_res = ReferencingLanguageServerSymbolsResult(
        references=[],
        coverage=ReferenceCoverage(
            status="unsupported",
            reason="Untyped instance member reference resolution is unsupported.",
            symbol_scope="class",
        ),
    )
    unsupported_warn = LspApi._format_navigation_completeness_warning(unsupported_res)
    assert unsupported_warn is not None
    unsupported_coll = LspReferenceCollection([], [], renderer, completeness_warning=unsupported_warn, result=unsupported_res)
    unsupported_rendered = unsupported_coll.represent()
    assert unsupported_rendered == f"{unsupported_warn}\n{{}}"
    assert "Incomplete reference evidence" not in unsupported_rendered

    # 3. Partial with reason only (no candidates/files/drops) -> WARNING + "{}"
    partial_reason_only = ReferencingLanguageServerSymbolsResult(
        references=[],
        coverage=ReferenceCoverage(
            status="partial",
            reason="Workspace indexing timed out.",
        ),
    )
    partial_warn = LspApi._format_navigation_completeness_warning(partial_reason_only)
    assert partial_warn is not None
    partial_reason_coll = LspReferenceCollection([], [], renderer, completeness_warning=partial_warn, result=partial_reason_only)
    assert partial_reason_coll.represent() == f"{partial_warn}\n{{}}"

    # 4. Unsupported with dropped_locations -> WARNING + "{}" + evidence section WITHOUT range_coordinates
    unsupported_dropped = ReferencingLanguageServerSymbolsResult(
        references=[],
        coverage=ReferenceCoverage(
            status="unsupported",
            reason="Legacy LS fallback",
            symbol_scope="file",
            dropped_locations=(
                DroppedReferenceLocation(uri="file:///secret/outside.m", path="/secret/outside.m", reason="outside_repository"),
            ),
        ),
    )
    ud_warn = LspApi._format_navigation_completeness_warning(unsupported_dropped)
    ud_rendered = LspReferenceCollection([], [], renderer, completeness_warning=ud_warn, result=unsupported_dropped).represent()
    assert "/secret/outside.m" not in ud_rendered
    assert "0-based line/character;" not in ud_rendered
    ud_evidence = _extract_evidence_json(ud_rendered)
    assert "range_coordinates" not in ud_evidence
    assert ud_evidence["status"] == "unsupported"
    assert ud_evidence["dropped_locations_count"] == 1
    assert ud_evidence["dropped_location_reasons"] == {"outside_repository": 1}


def test_reference_renderer_redacts_unnormalized_uris_and_bounds_warning_reason() -> None:
    cand_unnormalized = _make_candidate(None, 3, uri="file:///secret/outside.m", expression="foo", reason="unresolved")
    res = ReferencingLanguageServerSymbolsResult(
        references=[],
        coverage=ReferenceCoverage(
            reason="line1\nline2   " + ("x" * 300),
            failed_files=("file:///secret/broken.m",),
            unresolved_candidates=(cand_unnormalized,),
            dropped_locations=(DroppedReferenceLocation(uri="file:///secret/drop.m", path="/secret/drop.m", reason="outside_repository"),),
        ),
    )
    warning = LspApi._format_navigation_completeness_warning(res)
    assert warning is not None
    assert "\n" not in warning
    assert warning.endswith("...")
    assert len(warning.rsplit("): ", 1)[1]) == 240

    rendered = LspReferenceCollection([], [], _make_renderer(10_000), completeness_warning=warning, result=res).represent()
    assert "/secret/" not in rendered
    assert "file:///" not in rendered
    evidence = _extract_evidence_json(rendered)
    assert evidence["unresolved_candidates"][0]["relative_path"] == "<unresolved_path>"
    assert evidence["failed_files"] == ["<unresolved_path>"]


def test_reference_result_exposes_confirmed_sites_without_a_known_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    agent = MagicMock()
    agent.serena_config.default_max_tool_answer_chars = 10_000
    project = MagicMock()
    api = LspApi(agent)
    monkeypatch.setattr(api, "_get_project", lambda: project)
    retriever = MagicMock()
    owner = _make_unresolved_owner()
    retriever.find_referencing_symbols_with_status.return_value = ReferencingLanguageServerSymbolsResult(
        references=[],
        coverage=ReferenceCoverage(unresolved_owners=(owner,)),
    )
    monkeypatch.setattr(api, "_create_symbol_retriever", lambda: retriever)

    coll = api.find_referencing_symbols("foo", relative_path="foo.m")
    assert coll.result.coverage.status == "partial"
    assert coll.completeness_warning is not None
    assert "partial" in coll.completeness_warning
    assert "unresolved_owners=1" in coll.completeness_warning
    assert coll.result.coverage.unresolved_candidates == ()
    assert coll.result.coverage.unresolved_owners == (owner,)
    evidence = _extract_evidence_json(coll.represent())
    assert evidence["unresolved_owners"][0]["relative_path"] == "script.m"


def test_reference_renderer_caps_and_budget_fits_evidence_without_dropping_or_starving() -> None:
    # limit the display to 25 entries while preserving all evidence in the REPL
    many_cands = tuple(_make_candidate(f"src/cand_{i:02d}.m", i + 1, expression=f"fn_{i}", reason=f"reason {i}") for i in range(30))
    many_res = ReferencingLanguageServerSymbolsResult(
        references=[],
        coverage=ReferenceCoverage(
            reason="30 candidate references unresolved",
            unresolved_candidates=many_cands,
        ),
    )
    warn = LspApi._format_navigation_completeness_warning(many_res)
    coll_many = LspReferenceCollection([], [], _make_renderer(50_000), completeness_warning=warn, result=many_res)
    assert len(coll_many.result.coverage.unresolved_candidates) == 30
    ev_full = _extract_evidence_json(coll_many.represent())
    assert ev_full["unresolved_candidates_total"] == 30
    assert ev_full["unresolved_candidates_omitted"] == 5
    assert len(ev_full["unresolved_candidates"]) == 25

    # 2. Tight budget with 0 confirmed refs fits concrete subset + explicit omitted count
    tight_rendered = LspReferenceCollection([], [], _make_renderer(1_100), completeness_warning=warn, result=many_res).represent()
    assert len(tight_rendered) <= 1_100
    assert warn is not None and warn in tight_rendered
    ev_tight = _extract_evidence_json(tight_rendered)
    assert 1 <= len(ev_tight["unresolved_candidates"]) < 25
    assert ev_tight["unresolved_candidates_omitted"] == 30 - len(ev_tight["unresolved_candidates"])

    # 3. Huge confirmed refs + few candidates under tight budget: never silently drops evidence on Tier 2/3
    refs = [_make_ref(f"caller_{i}", f"pkg/dir_{i % 5}/caller_file_{i}.m", i + 1) for i in range(20)]
    contents = [f"  {i}: " + ("res = targetSymbol(arg1, arg2);\n" * 4) for i in range(20)]
    few_cands = tuple(_make_candidate(f"src/unresolved_{i}.m", i + 2, reason=f"conditional import {i}") for i in range(3))
    huge_res = ReferencingLanguageServerSymbolsResult(
        references=refs,
        coverage=ReferenceCoverage(
            reason="3 candidate references unresolved",
            unresolved_candidates=few_cands,
        ),
    )
    huge_warn = LspApi._format_navigation_completeness_warning(huge_res)
    # Budget large enough for "Found 20 references." + all 3 candidates (~1050 chars), too small for no-context refs + candidates
    tight_huge = LspReferenceCollection(refs, contents, _make_renderer(1_250), completeness_warning=huge_warn, result=huge_res).represent()
    assert len(tight_huge) <= 1_250
    assert huge_warn is not None and huge_warn in tight_huge
    ev_huge = _extract_evidence_json(tight_huge)
    assert len(ev_huge["unresolved_candidates"]) >= 1
    assert ev_huge["unresolved_candidates"][0]["relative_path"] == "src/unresolved_0.m"

    # 4. Mixed candidates + failed_files + skipped_files under tight budget: file gaps are not starved by candidates
    mixed_res = ReferencingLanguageServerSymbolsResult(
        references=[],
        coverage=ReferenceCoverage(
            reason="Partial indexing and unresolved candidates",
            unresolved_candidates=many_cands[:15],
            failed_files=("src/broken_a.m", "src/broken_b.m"),
            skipped_files=("src/huge_a.m", "src/huge_b.m"),
        ),
    )
    mixed_warn = LspApi._format_navigation_completeness_warning(mixed_res)
    mixed_rendered = LspReferenceCollection([], [], _make_renderer(1_200), completeness_warning=mixed_warn, result=mixed_res).represent()
    assert len(mixed_rendered) <= 1_200
    ev_mixed = _extract_evidence_json(mixed_rendered)
    assert len(ev_mixed["failed_files"]) >= 1
    assert len(ev_mixed["skipped_files"]) >= 1
    assert len(ev_mixed["unresolved_candidates"]) >= 1

    # 5. Tiny-budget fallback preserves warning, omitted counts (including dropped_locations), and works with warning=None
    dropped_only = ReferencingLanguageServerSymbolsResult(
        references=[],
        coverage=ReferenceCoverage(
            reason="Dropped 2 locations",
            dropped_locations=(
                DroppedReferenceLocation(uri="", reason="ignored_path"),
                DroppedReferenceLocation(uri="", reason="outside_repository"),
            ),
        ),
    )
    drop_warn = LspApi._format_navigation_completeness_warning(dropped_only)
    tiny_drop = LspReferenceCollection([], [], _make_renderer(40), completeness_warning=drop_warn, result=dropped_only).represent()
    assert drop_warn is not None and tiny_drop.startswith(f"{drop_warn}\n")
    assert tiny_drop.count("dropped_locations=2") == 1
    assert "Detailed evidence omitted." in tiny_drop

    tiny_no_warn = LspReferenceCollection([], [], _make_renderer(40), completeness_warning=None, result=many_res).represent()
    assert "Omitted evidence: unresolved_candidates=30." in tiny_no_warn

    # 6. Non-positive max_answer_chars raises ValueError
    with pytest.raises(ValueError, match="max_answer_chars must be positive"):
        LspReferenceCollection([], [], _make_renderer(0), completeness_warning=warn, result=many_res).represent()


def test_lsp_api_kind_filter_removing_all_confirmed_refs_preserves_partial_and_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = MagicMock()
    agent.serena_config.default_max_tool_answer_chars = 10_000
    project = MagicMock()
    api = LspApi(agent)
    monkeypatch.setattr(api, "_get_project", lambda: project)

    cand = _make_candidate("condCaller.m", 6, expression="sharedFn", reason="conditional import")
    retriever = MagicMock()
    retriever.find_referencing_symbols_with_status.return_value = ReferencingLanguageServerSymbolsResult(
        references=[],
        coverage=ReferenceCoverage(
            reason="1 candidate reference unresolved",
            unresolved_candidates=(cand,),
        ),
    )
    monkeypatch.setattr(api, "_create_symbol_retriever", lambda: retriever)

    refs = api.find_referencing_symbols(
        "sharedFn",
        relative_path="sharedFn.m",
        include_kinds=[int(SymbolKind.Class)],
        exclude_kinds=[int(SymbolKind.Function)],
    )
    assert len(refs) == 0
    assert refs.result.coverage.status == "partial"
    assert refs.result.coverage.unresolved_candidates == (cand,)
    rendered = refs.represent()
    assert rendered.startswith("WARNING: Reference results are partial")
    evidence = _extract_evidence_json(rendered)
    assert evidence["unresolved_candidates"][0]["relative_path"] == "condCaller.m"


def test_reference_collection_invariants_and_pickle_roundtrip() -> None:
    ref = _make_ref("callerA", "caller.m", 2)
    cand = _make_candidate("condCaller.m", 5)
    res = ReferencingLanguageServerSymbolsResult(
        references=[],  # intentionally out of sync with passed refs to verify sync
        coverage=ReferenceCoverage(
            reason="1 candidate reference unresolved",
            failed_files=("broken.m",),
            skipped_files=("huge.m",),
            unresolved_candidates=(cand,),
            dropped_locations=(DroppedReferenceLocation(uri="", reason="ignored_path"),),
        ),
    )
    renderer = _make_renderer(10_000)

    with pytest.raises(ValueError, match="contents_around_references"):
        LspReferenceCollection([ref], [], renderer, completeness_warning=None, result=res)

    warn = LspApi._format_navigation_completeness_warning(res)
    coll = LspReferenceCollection([ref], ["  2: sharedFn();"], renderer, completeness_warning=warn, result=res)
    assert len(coll.result.references) == 1
    assert coll.result.references[0] == ref

    restored = pickle.loads(pickle.dumps(coll))
    assert len(restored) == 1
    assert restored.result.coverage.status == "partial"
    assert restored.result.coverage.unresolved_candidates == (cand,)
    assert restored.result.coverage.failed_files == ("broken.m",)
    assert restored.result.coverage.skipped_files == ("huge.m",)
    assert restored.result.coverage.dropped_locations == (DroppedReferenceLocation(uri="", reason="ignored_path"),)
    assert restored.represent() == coll.represent()


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        ("unsupported", "Untyped instance member reference resolution is unsupported."),
        ("partial", "1 workspace file failed to parse"),
    ],
)
def test_safe_delete_symbol_refuses_when_reference_status_is_incomplete_or_unsupported(
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    reason: str,
) -> None:
    """Conservative refusal: never delete when reference completeness is partial or unsupported (including upstream MLS)."""
    from typing import Literal, cast

    agent = MagicMock()
    project = MagicMock()
    api = LspApi(agent)
    monkeypatch.setattr(api, "_get_project", lambda: project)

    symbol = MagicMock()
    symbol.relative_path = "Calculator.m"
    symbol.line = 10
    symbol.column = 25
    symbol.get_name_path.return_value = "Calculator/add"

    lang_server = MagicMock()
    lang_server.request_references_with_status.return_value = ReferenceLocationsResult(
        locations=[],
        coverage=ReferenceCoverage(
            status=cast(Literal["complete", "partial", "unsupported"], status),
            reason=reason,
            symbol_scope="class",
        ),
    )

    retriever = MagicMock()
    retriever.find_unique.return_value = symbol
    retriever.get_language_server.return_value = lang_server
    lang_server.get_authoritative_mutations.return_value = None
    code_editor = LanguageServerCodeEditor(retriever)
    delete = MagicMock()
    monkeypatch.setattr(code_editor, "delete_symbol", delete)
    monkeypatch.setattr(api, "_create_ls_code_editor", lambda: code_editor)

    result = api.safe_delete_symbol("Calculator/add", relative_path="Calculator.m")

    assert "Cannot safely delete" in result
    assert status in result
    delete.assert_not_called()


def test_safe_delete_preserves_unicode_reference_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    api = LspApi(MagicMock())
    monkeypatch.setattr(api, "_get_project", MagicMock())
    retriever = MagicMock()
    symbol = retriever.find_unique.return_value
    symbol.relative_path = "main.py"
    symbol.get_name_path.return_value = "helper"
    server = retriever.get_language_server.return_value
    server.get_authoritative_mutations.return_value = None
    server.request_references_with_status.return_value = ReferenceLocationsResult(
        locations=[
            {
                "uri": "file:///tests/\u03b4.py",
                "absolutePath": "/tests/\u03b4.py",
                "relativePath": "tests/\u03b4.py",
                "range": {"start": {"line": 3, "character": 0}, "end": {"line": 3, "character": 6}},
            }
        ],
    )
    monkeypatch.setattr(api, "_create_symbol_retriever", lambda: retriever)

    result = api.safe_delete_symbol("helper", relative_path="main.py")
    assert "tests/\u03b4.py" in result


def test_safe_delete_symbol_succeeds_when_complete_and_unreferenced(monkeypatch: pytest.MonkeyPatch) -> None:
    agent = MagicMock()
    project = MagicMock()
    api = LspApi(agent)
    monkeypatch.setattr(api, "_get_project", lambda: project)

    symbol = MagicMock()
    symbol.relative_path = "src/unusedHelper.m"
    symbol.line = 0
    symbol.column = 9
    symbol.get_name_path.return_value = "unusedHelper"

    lang_server = MagicMock()
    lang_server.request_references_with_status.return_value = ReferenceLocationsResult(
        locations=[],
    )

    retriever = MagicMock()
    retriever.find_unique.return_value = symbol
    retriever.get_language_server.return_value = lang_server
    lang_server.get_authoritative_mutations.return_value = None
    code_editor = LanguageServerCodeEditor(retriever)
    delete = MagicMock()
    monkeypatch.setattr(code_editor, "delete_symbol", delete)
    monkeypatch.setattr(api, "_create_ls_code_editor", lambda: code_editor)

    result = api.safe_delete_symbol("unusedHelper", relative_path="src/unusedHelper.m")

    assert result == SUCCESS_RESULT
    delete.assert_called_once_with("/unusedHelper", relative_file_path="src/unusedHelper.m")


def test_file_change_notifier_detects_reverted_mtime_and_same_mtime_size_change(tmp_path: Path) -> None:
    source_file = tmp_path / "caller.m"
    source_file.write_text("x = foo(1);\n", encoding="utf-8")

    class _SourceEntry:
        def __init__(self, path: Path) -> None:
            self.rel_path = path.name
            self.dir_entry = next(entry for entry in os.scandir(path.parent) if entry.name == path.name)

    project = MagicMock()
    project.project_root = str(tmp_path)
    project.ls_file_system_sync_strategy = LanguageServerFileSystemSyncStrategy.FULL
    project.gather_source_files.side_effect = lambda: [_SourceEntry(source_file)] if source_file.exists() else []

    ls = MagicMock()
    ls._abs_workspace_folders_additional = []
    ls.is_ignored_path.return_value = False
    ls_manager = MagicMock()
    ls_manager.iter_configured_language_servers.return_value = [ls]
    ls_manager.iter_running_language_servers.return_value = [ls]

    notifier = LanguageServerFileChangeNotifier(project, ls_manager, initial_poll=True)
    ls.server.notify.did_change_watched_files.assert_not_called()

    # 1. Reverted mtime (older timestamp than baseline, e.g. git checkout / restore)
    orig_stat = source_file.stat()
    source_file.write_text("x = foo(2);\n", encoding="utf-8")
    os.utime(source_file, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns - 60_000_000_000))

    assert notifier.poll_and_notify() == 1
    params = ls.server.notify.did_change_watched_files.call_args[0][0]
    assert params["changes"] == [{"uri": source_file.resolve().as_uri(), "type": FileChangeType.Changed}]
    ls.resync_open_buffer_for_path.assert_called_once_with(source_file.resolve())

    # 2. Same mtime_ns but different file size
    ls.server.notify.did_change_watched_files.reset_mock()
    ls.resync_open_buffer_for_path.reset_mock()
    prev_stat = source_file.stat()
    source_file.write_text("x = foo(2) + foo(3);\n", encoding="utf-8")
    os.utime(source_file, ns=(prev_stat.st_atime_ns, prev_stat.st_mtime_ns))

    assert notifier.poll_and_notify() == 1
    params = ls.server.notify.did_change_watched_files.call_args[0][0]
    assert params["changes"] == [{"uri": source_file.resolve().as_uri(), "type": FileChangeType.Changed}]
    ls.resync_open_buffer_for_path.assert_called_once_with(source_file.resolve())


def test_file_change_notifier_concurrent_polls_never_emit_phantom_deletion(tmp_path: Path) -> None:
    """Two concurrent polls interleaved around file creation must serialize and never emit a phantom Deleted."""
    new_file = tmp_path / "new_caller.m"
    poll_a_started = threading.Event()
    allow_poll_a_finish = threading.Event()
    call_index = 0

    class _SourceEntry:
        def __init__(self, path: Path) -> None:
            self.rel_path = path.name
            self.dir_entry = next(entry for entry in os.scandir(path.parent) if entry.name == path.name)

    def gather_sources() -> list[_SourceEntry]:
        nonlocal call_index
        call_index += 1
        # Call 1 is baseline; Call 2 is Poll A (holds lock while stalling before file creation completes)
        if call_index == 2:
            poll_a_started.set()
            assert allow_poll_a_finish.wait(timeout=5.0)
        return [_SourceEntry(new_file)] if new_file.exists() else []

    project = MagicMock()
    project.project_root = str(tmp_path)
    project.ls_file_system_sync_strategy = LanguageServerFileSystemSyncStrategy.FULL
    project.gather_source_files.side_effect = gather_sources

    all_events: list[dict] = []
    ls = MagicMock()
    ls._abs_workspace_folders_additional = []
    ls.is_ignored_path.return_value = False
    ls.open_file.return_value = nullcontext()
    ls.server.notify.did_change_watched_files.side_effect = lambda params: all_events.extend(params["changes"])

    ls_manager = MagicMock()
    ls_manager.iter_configured_language_servers.return_value = [ls]
    ls_manager.iter_running_language_servers.return_value = [ls]

    notifier = LanguageServerFileChangeNotifier(project, ls_manager, initial_poll=True)

    results: list[int] = []
    thread_a = threading.Thread(target=lambda: results.append(notifier.poll_and_notify()))
    thread_b = threading.Thread(target=lambda: results.append(notifier.poll_and_notify()))

    thread_a.start()
    assert poll_a_started.wait(timeout=5.0)

    # Create file while Poll A is in-flight, start Poll B, then release Poll A
    new_file.write_text("foo();\n", encoding="utf-8")
    thread_b.start()
    allow_poll_a_finish.set()

    thread_a.join(timeout=5.0)
    thread_b.join(timeout=5.0)

    assert not thread_a.is_alive() and not thread_b.is_alive()
    assert [e["type"] for e in all_events] == [FileChangeType.Created]
    assert all(e["type"] != FileChangeType.Deleted for e in all_events)


def test_file_change_notifier_tracks_external_additional_workspace_folders(tmp_path: Path) -> None:
    project_root = tmp_path / "repo_a"
    project_root.mkdir()
    external_root = tmp_path / "repo_b"
    external_root.mkdir()
    ignored_dir = external_root / "codegen"
    ignored_dir.mkdir()
    (ignored_dir / "ignored.m").write_text("foo();\n", encoding="utf-8")

    ext_file = external_root / "ext_caller.m"
    ext_file.write_text("foo(1);\n", encoding="utf-8")

    project = MagicMock()
    project.project_root = str(project_root)
    project.ls_file_system_sync_strategy = LanguageServerFileSystemSyncStrategy.FULL
    project.is_trusted.return_value = True
    project.gather_source_files.return_value = []

    ls = MagicMock()
    ls._abs_workspace_folders_additional = [str(external_root.resolve())]
    ls._abs_workspace_folders_all = [str(project_root.resolve()), str(external_root.resolve())]
    ls.is_ignored_dirname.side_effect = lambda name: name in {".git", "codegen"}
    ls.get_source_fn_matcher.return_value = FilenameMatcher(".m")
    ls.open_file.return_value = nullcontext()

    ls_manager = MagicMock()
    ls_manager.iter_configured_language_servers.return_value = [ls]
    ls_manager.iter_running_language_servers.return_value = [ls]

    notifier = LanguageServerFileChangeNotifier(project, ls_manager, initial_poll=True)
    ls.server.notify.did_change_watched_files.assert_not_called()

    # 1. Edit existing file in external additional folder (with reverted mtime)
    orig_stat = ext_file.stat()
    ext_file.write_text("foo(1) + foo(2);\n", encoding="utf-8")
    os.utime(ext_file, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns - 60_000_000_000))
    assert notifier.poll_and_notify() == 1
    assert ls.server.notify.did_change_watched_files.call_args[0][0]["changes"] == [
        {"uri": ext_file.resolve().as_uri(), "type": FileChangeType.Changed}
    ]
    ls.resync_open_buffer_for_path.assert_called_once_with(ext_file.resolve())

    # 2. Create new file in external folder (ignored dir file should NOT trigger events)
    ls.server.notify.did_change_watched_files.reset_mock()
    (ignored_dir / "ignored2.m").write_text("foo();\n", encoding="utf-8")
    new_ext_file = external_root / "new_ext.m"
    new_ext_file.write_text("foo(3);\n", encoding="utf-8")
    assert notifier.poll_and_notify() == 1
    assert ls.server.notify.did_change_watched_files.call_args[0][0]["changes"] == [
        {"uri": new_ext_file.resolve().as_uri(), "type": FileChangeType.Created}
    ]
    ls.open_file.assert_called_once()

    # 3. Delete file in external folder
    ls.server.notify.did_change_watched_files.reset_mock()
    new_ext_file.unlink()
    assert notifier.poll_and_notify() == 1
    assert ls.server.notify.did_change_watched_files.call_args[0][0]["changes"] == [
        {"uri": new_ext_file.resolve().as_uri(), "type": FileChangeType.Deleted}
    ]


def test_file_change_notifier_refreshes_cross_drive_created_file_with_absolute_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When PathUtils.get_relative_path returns None (different Windows drives), Created still notifies & opens via absolute path."""
    project_root = tmp_path / "repo_c"
    project_root.mkdir()
    external_root = tmp_path / "repo_d"
    external_root.mkdir()

    project = MagicMock()
    project.project_root = str(project_root)
    project.ls_file_system_sync_strategy = LanguageServerFileSystemSyncStrategy.FULL
    project.is_trusted.return_value = True
    project.gather_source_files.return_value = []

    ls = MagicMock()
    ls._abs_workspace_folders_additional = [str(external_root.resolve())]
    ls.is_ignored_dirname.return_value = False
    ls.get_source_fn_matcher.return_value = FilenameMatcher(".py")
    ls.open_file.return_value = nullcontext()

    ls_manager = MagicMock()
    ls_manager.iter_configured_language_servers.return_value = [ls]
    ls_manager.iter_running_language_servers.return_value = [ls]

    monkeypatch.setattr("serena.ls_manager.PathUtils.get_relative_path", lambda _path, _base: None)

    notifier = LanguageServerFileChangeNotifier(project, ls_manager, initial_poll=True)

    new_file = external_root / "cross_drive_caller.py"
    new_file.write_text("def caller():\n    return 1\n", encoding="utf-8")

    assert notifier.poll_and_notify() == 1
    expected_abs = str(new_file.resolve())
    ls.notify_files_created.assert_called_once_with([expected_abs])
    ls.open_file.assert_called_once_with(expected_abs)


def test_file_change_notifier_refreshes_created_files_through_trusted_symlinks(tmp_path: Path) -> None:
    """Trusted symlinks pointing outside repo/external roots keep lexical origin, extension, and open path."""
    project_root = tmp_path / "repo"
    project_root.mkdir()
    ext_root = tmp_path / "ext_ws"
    ext_root.mkdir()
    outside_target_dir = tmp_path / "outside_targets"
    outside_target_dir.mkdir()

    in_repo_link = project_root / "linked"
    ext_link_dir = ext_root / "ext_linked"
    try:
        in_repo_link.symlink_to(outside_target_dir, target_is_directory=True)
        ext_link_dir.symlink_to(outside_target_dir, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"Symbolic links are unavailable: {exc}")

    class _SourceEntry:
        def __init__(self, rel_path: str, entry: os.DirEntry) -> None:
            self.rel_path = rel_path
            self.dir_entry = entry

    def gather_project_sources() -> list[_SourceEntry]:
        results: list[_SourceEntry] = []
        if in_repo_link.exists():
            for entry in os.scandir(in_repo_link):
                if entry.name.endswith(".py"):
                    results.append(_SourceEntry(os.path.join("linked", entry.name), entry))
        return results

    project = MagicMock()
    project.project_root = str(project_root)
    project.ls_file_system_sync_strategy = LanguageServerFileSystemSyncStrategy.FULL
    project.is_trusted.return_value = True
    project.gather_source_files.side_effect = gather_project_sources

    ls = MagicMock()
    ls._abs_workspace_folders_additional = [str(ext_root.resolve())]
    ls.is_ignored_path.return_value = False
    ls.is_ignored_dirname.return_value = False
    ls.get_source_fn_matcher.return_value = FilenameMatcher(".py")
    ls.open_file.return_value = nullcontext()

    ls_manager = MagicMock()
    ls_manager.iter_configured_language_servers.return_value = [ls]
    ls_manager.iter_running_language_servers.return_value = [ls]

    notifier = LanguageServerFileChangeNotifier(project, ls_manager, initial_poll=True)

    # 1. File created under trusted in-repo symlink pointing outside repo
    in_repo_created = outside_target_dir / "in_repo_new.py"
    in_repo_created.write_text("x = 1\n", encoding="utf-8")
    assert notifier.poll_and_notify() == 1
    expected_in_repo_rel = os.path.join("linked", "in_repo_new.py")
    ls.notify_files_created.assert_called_once_with([expected_in_repo_rel])
    ls.open_file.assert_called_once_with(expected_in_repo_rel)

    # 2. File symlink alias inside external additional root whose target has a different extension (.txt)
    ls.notify_files_created.reset_mock()
    ls.open_file.reset_mock()
    raw_blob = tmp_path / "outside_blob.txt"
    raw_blob.write_text("y = 2\n", encoding="utf-8")
    ext_alias = ext_root / "alias_caller.py"
    try:
        ext_alias.symlink_to(raw_blob)
    except OSError as exc:
        pytest.skip(f"File symbolic links are unavailable: {exc}")

    assert notifier.poll_and_notify() == 1
    assert ls.notify_files_created.call_count == 1
    opened_paths = ls.notify_files_created.call_args[0][0]
    assert len(opened_paths) == 1
    assert opened_paths[0].endswith("alias_caller.py")
    ls.open_file.assert_called_once_with(opened_paths[0])
