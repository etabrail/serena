"""Decode one MATLAB field analysis against its committed source revisions."""

# SPDX-License-Identifier: MIT

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar, Literal, NoReturn, cast, get_args

from solidlsp import ls_types
from solidlsp.field_analysis import (
    FieldAnalysisCoverage,
    FieldCoverageCause,
    FieldCoverageCauseKind,
    FieldCoverageDimension,
    FieldExclusionCount,
    FieldPathUnresolvedCandidate,
    FieldPathUnresolvedKind,
    FieldPathUsagesResult,
    FieldSelection,
    FieldSiteContext,
    FieldUsageSite,
    StructShapeResult,
    StructShapeSiteMode,
)
from solidlsp.language_servers.matlab_diagnostics import MatlabFileDiagnostics
from solidlsp.language_servers.matlab_field_sources import MatlabFieldSources
from solidlsp.language_servers.matlab_navigation_files import parse_string_list, validate_lsp_range
from solidlsp.language_servers.matlab_struct_shape import MatlabStructShapeDecoder
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.navigation import BoundPositionTarget

if TYPE_CHECKING:
    from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer


@dataclass(frozen=True, kw_only=True)
class _UsageSiteEvidence:
    """A checked occurrence awaiting source verification and its optional snippet."""

    context: FieldSiteContext
    range: ls_types.Range
    match_role: str
    origin_label: str | None

    def materialize(self, snippet: str | None) -> FieldUsageSite:
        """Build the public occurrence with its final display text."""
        return FieldUsageSite(
            context=self.context,
            range=self.range,
            match_role=self.match_role,
            origin_label=self.origin_label,
            snippet=snippet,
        )


@dataclass(frozen=True, kw_only=True)
class _UnsupportedFieldAnalysis:
    reason: str
    diagnostics: MatlabFileDiagnostics


@dataclass(frozen=True, kw_only=True)
class _FieldFindings:
    """Analysis evidence with only the examples admitted by project policy."""

    causes: tuple[FieldCoverageCause, ...]
    candidate_count: int
    received: int
    candidates: list[FieldPathUnresolvedCandidate]
    diagnostics: MatlabFileDiagnostics

    def coverage(self, filtered: Mapping[FieldCoverageDimension, int]) -> FieldAnalysisCoverage:
        """Retain the server causes and the counts for categories with excluded occurrences."""
        return FieldAnalysisCoverage(
            causes=self.causes,
            filtered=tuple(FieldExclusionCount(dimension=key, count=count) for key, count in filtered.items() if count),
        )


class MatlabFieldAnalysisDecoder:
    """Decode usage and shape responses for the selected target."""

    USAGES_METHOD = "matlab/fieldPathUsagesWithStatus"
    SHAPE_METHOD = MatlabStructShapeDecoder.RPC_NAME
    _USAGE_KEYS = frozenset({"producers", "readers", "existenceChecks"})
    _SHAPE_KEYS = frozenset({"maxDepth", "truncatedByDepth", "fields"})
    _USAGE_DIMENSIONS: frozenset[FieldCoverageDimension] = frozenset({"producer", "reader", "existence_check"})
    _SHAPE_DIMENSIONS: frozenset[FieldCoverageDimension] = frozenset({"produced", "consumed"})
    _QUERY_KEYS = frozenset({"sourceId", "range", "rootVariable", "segments", "enclosingScope", "origins"})
    _CANDIDATE_KEYS = frozenset({"sourceId", "range", "expression", "category", "kind"})
    _VALID_MATCH_ROLES = frozenset({"exact", "ancestor_write", "descendant_write", "ancestor_access", "descendant_access"})
    _COMMON_KEYS = frozenset(
        {
            "outcome",
            "workspaceScope",
            "query",
            "sources",
            "coverageCauses",
            "unresolvedCandidateCount",
            "unresolvedCandidates",
            "failedFiles",
            "skippedFiles",
        }
    )
    _VALID_WORKSPACE_SCOPE = "closed_world_indexed_workspace"
    _MAX_CANDIDATE_EXAMPLES = 40
    _VALID_CANDIDATE_CATEGORIES = frozenset({"producer", "reader", "existence_check", "all"})
    _UNRESOLVED_KIND_REASONS: ClassVar[dict[FieldPathUnresolvedKind, str]] = {
        "dynamic_field_access": "Dynamic field access cannot be statically resolved to a literal field name.",
        "fieldnames_introspection": "Dynamic struct field introspection via fieldnames() cannot be statically enumerated.",
        "dynamic_rmfield": "Dynamic rmfield() call removes field names that cannot be statically determined.",
        "dynamic_setfield_getfield": "Dynamic setfield()/getfield() call uses field names that cannot be statically determined.",
        "non_scalar_indexing": "Non-scalar or dynamic struct array indexing cannot be resolved to a single field state.",
        "unresolved_call_edge": "Call target could not be statically resolved to verify its struct field effects.",
        "unknown_origin_access": "Struct origin is unknown at this access site.",
        "eval_or_assignin_taint": "Dynamic workspace execution (eval/assignin/load) may read or mutate struct fields.",
        "nested_shared_mutation": "Nested function captures and mutates shared struct state.",
        "recursive_cycle": "Recursive call cycle prevents finite field-flow expansion.",
        "fixed_point_not_converged": "Interprocedural field-flow analysis did not converge within the iteration limit.",
        "mutated_persistent_storage": "Persistent struct storage is mutated or initialized in an order-sensitive way.",
        "loop_carried_taint": "Loop-carried dynamic struct modification prevents exact field tracking.",
        "try_catch_ambiguous": "Multiple throw points produce ambiguous struct state in catch block.",
        "unsupported_syntax": "Unsupported MATLAB syntax prevents exact field-flow tracking.",
        "unbound_param": "Function parameter has no resolved workspace callers to establish its struct shape.",
    }

    def __init__(self, language_server: MatlabLanguageServer, target: BoundPositionTarget) -> None:
        self._ls = language_server
        self._target = target

    def _fail(self, message: str) -> NoReturn:
        raise SolidLSPException(f"Invalid {self._method} response: {message}")

    def _begin(self, response: object, *, shape_mode: StructShapeSiteMode | None) -> dict[str, Any] | _UnsupportedFieldAnalysis:
        shape = shape_mode is not None
        self._method = self.SHAPE_METHOD if shape else self.USAGES_METHOD
        self._dimensions = self._SHAPE_DIMENSIONS if shape else self._USAGE_DIMENSIONS
        result_keys = self._SHAPE_KEYS if shape else self._USAGE_KEYS
        if shape_mode != "counts":
            result_keys = result_keys | {"siteContexts"}
        if not isinstance(response, dict):
            raise SolidLSPException(f"Invalid {self._method} response (expected object, got {type(response).__name__})")
        payload = cast(dict[str, Any], response)
        # an unsupported selection has no query or source evidence
        if payload.get("outcome") == "unsupported":
            reason = payload.get("reason")
            if payload.keys() != {"outcome", "reason", "failedFiles", "skippedFiles"} or not isinstance(reason, str) or not reason.strip():
                self._fail("invalid unsupported outcome or reason.")
            return _UnsupportedFieldAnalysis(
                reason=self._ls._sanitize_reference_reason_text(reason),
                diagnostics=MatlabFileDiagnostics.admit(
                    self._ls,
                    self._parse_string_list(payload["failedFiles"], "failedFiles"),
                    self._parse_string_list(payload["skippedFiles"], "skippedFiles"),
                ),
            )

        # bind every analyzed location to the selected source revision
        if payload.get("outcome") != "analyzed" or payload.keys() != self._COMMON_KEYS | result_keys:
            self._fail("invalid outcome or analysis fields.")
        if payload["workspaceScope"] != self._VALID_WORKSPACE_SCOPE:
            self._fail("invalid workspaceScope.")
        self._sites = MatlabFieldSources(self._ls, self._method, self._target.source, payload["sources"])
        self._query = self._parse_query(payload["query"], allow_root=shape)
        if shape_mode != "counts":
            self._sites.bind_contexts(payload["siteContexts"])
        return payload

    def _validate_range(self, value: object, context: str) -> ls_types.Range:
        return validate_lsp_range(value, self._method, context, exact_keys=True)

    def _parse_string_list(self, value: object, field_name: str) -> list[str]:
        return parse_string_list(value, self._method, field_name)

    def _parse_query(self, raw: object, *, allow_root: bool) -> FieldSelection | None:
        if not isinstance(raw, dict) or raw.keys() != self._QUERY_KEYS:
            self._fail("unexpected query fields.")
        item = cast(dict[str, Any], raw)
        location = self._validate_range(item["range"], "query")
        root = item["rootVariable"]
        scope = item["enclosingScope"]
        segments = self._parse_string_list(item["segments"], "query.segments")
        origins = self._parse_string_list(item["origins"], "query.origins")
        if not isinstance(root, str) or not root or not isinstance(scope, str):
            self._fail("malformed query root or scope.")
        if (not allow_root and not segments) or not all(segments):
            self._fail("invalid query.segments.")

        if item["sourceId"] != 0:
            self._fail("query must reference sourceId 0.")
        source = self._sites.location(item["sourceId"], location)
        if source is None:
            return None
        if self._ls._norm_platform_path(source.absolute_path) != self._ls._norm_platform_path(self._target.source.absolute_path):
            if os.path.normcase(os.path.realpath(source.absolute_path)) != os.path.normcase(
                os.path.realpath(self._target.source.absolute_path)
            ):
                self._fail("query source does not match requested file.")
        return FieldSelection(
            uri=source.uri,
            relative_path=source.relative_path,
            range=location,
            root_variable=root,
            segments=tuple(segments),
            enclosing_scope=scope,
            origins=tuple(origins),
        )

    def _parse_occurrences(self, raw_items: object, label: str) -> tuple[list[_UsageSiteEvidence], int]:
        if not isinstance(raw_items, list):
            self._fail(f"'{label}' must be a list")
        required = {"contextId", "range", "matchRole"}
        sites: list[_UsageSiteEvidence] = []
        for raw in raw_items:
            if not isinstance(raw, dict) or raw.keys() not in (required, required | {"originLabel"}):
                self._fail(f"malformed occurrence in {label}.")
            item = cast(dict[str, Any], raw)
            role = item["matchRole"]
            origin = item.get("originLabel")
            if not isinstance(role, str) or role not in self._VALID_MATCH_ROLES or ("originLabel" in item and not isinstance(origin, str)):
                self._fail(f"invalid match role or origin in {label}.")
            site = self._sites.resolve_site(
                item,
                label,
                lambda context, location, role=role, origin=origin: _UsageSiteEvidence(
                    context=context,
                    range=location,
                    match_role=role,
                    origin_label=origin,
                ),
            )
            if site is not None:
                sites.append(site)
        return sites, len(raw_items) - len(sites)

    _GLOBAL_CAUSES = frozenset({"workspace_discovery", "release_unavailable", "failed_files", "skipped_files", "field_limit"})

    _SHAPE_CAUSES = frozenset({"field_limit", "analysis_limit", "analysis_incomplete"})

    def _decode_findings(self, payload: dict[str, Any]) -> _FieldFindings:
        """Check coverage against independent evidence before filtering the candidate sample."""
        # account for every candidate before project filtering
        total = payload.get("unresolvedCandidateCount")
        raw_candidates = payload.get("unresolvedCandidates")
        if type(total) is not int or total < 0:
            self._fail("invalid unresolvedCandidateCount.")
        expected = min(total, self._MAX_CANDIDATE_EXAMPLES)
        if not isinstance(raw_candidates, list) or len(raw_candidates) != expected:
            self._fail("unresolvedCandidates does not match unresolvedCandidateCount and the sample limit.")
        failed = self._parse_string_list(payload.get("failedFiles"), "failedFiles")
        skipped = self._parse_string_list(payload.get("skippedFiles"), "skippedFiles")

        # an impact can extend beyond the category of an individual example
        raw_causes = payload.get("coverageCauses")
        if not isinstance(raw_causes, list):
            self._fail("coverageCauses must be a list.")
        causes: list[FieldCoverageCause] = []
        seen: set[str] = set()
        for raw in raw_causes:
            if not isinstance(raw, dict) or raw.keys() != {"kind", "affects"}:
                self._fail("invalid coverageCauses entry.")
            kind = raw["kind"]
            if not isinstance(kind, str) or kind not in get_args(FieldCoverageCauseKind) or kind in seen:
                self._fail("invalid or duplicate coverage cause kind.")
            dimensions = self._parse_string_list(raw["affects"], "coverageCauses.affects")
            impacts = set(dimensions)
            if not impacts or len(impacts) != len(dimensions) or not impacts.issubset(self._dimensions):
                self._fail("coverageCauses.affects requires distinct categories for this method.")
            if kind in self._GLOBAL_CAUSES and impacts != self._dimensions:
                self._fail(f"{kind} must affect all categories.")
            if kind in self._SHAPE_CAUSES and "consumed" not in self._dimensions:
                self._fail(f"{kind} requires a struct shape.")
            if kind == "analysis_incomplete" and impacts != {"consumed"}:
                self._fail("analysis_incomplete must affect consumption only.")
            seen.add(kind)
            causes.append(
                FieldCoverageCause(
                    kind=cast(FieldCoverageCauseKind, kind),
                    affects=cast(tuple[FieldCoverageDimension, ...], tuple(dimensions)),
                )
            )

        # check independent evidence even when several causes affect the same categories
        for kind, present in (
            ("unresolved_candidates", total > 0),
            ("failed_files", bool(failed)),
            ("skipped_files", bool(skipped)),
        ):
            if (kind in seen) != present:
                self._fail(f"coverageCauses disagrees with {kind}.")

        return _FieldFindings(
            causes=tuple(causes),
            candidate_count=total,
            received=len(raw_candidates),
            candidates=self._parse_unresolved_candidates(raw_candidates),
            diagnostics=MatlabFileDiagnostics.admit(self._ls, failed, skipped),
        )

    def _parse_unresolved_candidates(self, raw_candidates: list[Any]) -> list[FieldPathUnresolvedCandidate]:
        parsed: list[FieldPathUnresolvedCandidate] = []
        seen: set[tuple[int, int, int, int, int, str, str, str]] = set()
        for raw_item in raw_candidates:
            if not isinstance(raw_item, dict) or raw_item.keys() != self._CANDIDATE_KEYS:
                self._fail("malformed unresolved candidate")
            item = cast(dict[str, Any], raw_item)
            expression = item.get("expression")
            category = item.get("category")
            kind = item.get("kind")
            if (
                not isinstance(expression, str)
                or not isinstance(category, str)
                or category not in self._VALID_CANDIDATE_CATEGORIES
                or not isinstance(kind, str)
                or kind not in self._UNRESOLVED_KIND_REASONS
            ):
                self._fail(f"malformed unresolved candidate {item!r}")
            valid_range = self._validate_range(item.get("range"), "unresolvedCandidates")
            source = self._sites.location(item["sourceId"], valid_range)
            source_id = cast(int, item["sourceId"])
            key = (
                source_id,
                valid_range["start"]["line"],
                valid_range["start"]["character"],
                valid_range["end"]["line"],
                valid_range["end"]["character"],
                expression,
                category,
                kind,
            )
            if key in seen:
                self._fail("duplicate unresolved candidate.")
            seen.add(key)
            if source is None:
                continue
            typed_kind = cast(FieldPathUnresolvedKind, kind)
            parsed.append(
                FieldPathUnresolvedCandidate(
                    uri=source.uri,
                    relative_path=source.relative_path,
                    range=valid_range,
                    expression=expression,
                    category=cast(Literal["producer", "reader", "existence_check", "all"], category),
                    kind=typed_kind,
                    reason=self._UNRESOLVED_KIND_REASONS[typed_kind],
                )
            )
        return parsed

    def decode_usages(self, response: object, *, include_snippets: bool) -> FieldPathUsagesResult:
        """Resolve every confirmed occurrence and extract snippets from verified text."""
        payload = self._begin(response, shape_mode=None)
        if isinstance(payload, _UnsupportedFieldAnalysis):
            return FieldPathUsagesResult.unsupported(
                payload.reason,
                failed_files=payload.diagnostics.failed_files,
                skipped_files=payload.diagnostics.skipped_files,
                dropped_diagnostics=payload.diagnostics.dropped,
            )

        # account for every returned location before verifying admitted files
        producers, prod_drops = self._parse_occurrences(payload["producers"], "producers")
        readers, read_drops = self._parse_occurrences(payload["readers"], "readers")
        checks, check_drops = self._parse_occurrences(payload["existenceChecks"], "existenceChecks")
        findings = self._decode_findings(payload)
        self._sites.check_coverage()
        if self._query is None:
            return FieldPathUsagesResult.unsupported(
                "Query location was filtered out by project policy.",
                dropped_locations=self._sites.dropped_locations,
                failed_files=findings.diagnostics.failed_files,
                skipped_files=findings.diagnostics.skipped_files,
                dropped_diagnostics=findings.diagnostics.dropped,
            )

        # extract requested snippets from the same verified source text
        snippets = self._sites.verify(include_snippets=include_snippets)

        def materialize(occurrences: list[_UsageSiteEvidence]) -> list[FieldUsageSite]:
            return [
                occurrence.materialize(snippets[occurrence.context.uri][occurrence.range["start"]["line"]] if include_snippets else None)
                for occurrence in occurrences
            ]

        return FieldPathUsagesResult(
            coverage=findings.coverage({"producer": prod_drops, "reader": read_drops, "existence_check": check_drops}),
            query=self._query,
            snippets_included=include_snippets,
            producers=materialize(producers),
            readers=materialize(readers),
            existence_checks=materialize(checks),
            unresolved_candidate_count=findings.candidate_count,
            unresolved_candidates_received=findings.received,
            unresolved_candidates=findings.candidates,
            failed_files=list(findings.diagnostics.failed_files),
            skipped_files=list(findings.diagnostics.skipped_files),
            dropped_diagnostics=findings.diagnostics.dropped,
            dropped_locations=list(self._sites.dropped_locations),
        )

    def decode_shape(self, response: object, max_depth: int, *, site_mode: StructShapeSiteMode) -> StructShapeResult:
        """Verify all contributing sources and build the tree for the requested site mode."""
        payload = self._begin(response, shape_mode=site_mode)
        if isinstance(payload, _UnsupportedFieldAnalysis):
            return StructShapeResult.unsupported(
                payload.reason,
                site_mode=site_mode,
                max_depth=max_depth,
                failed_files=payload.diagnostics.failed_files,
                skipped_files=payload.diagnostics.skipped_files,
                dropped_diagnostics=payload.diagnostics.dropped,
            )

        raw_max_depth = payload.get("maxDepth")
        if type(raw_max_depth) is not int or not (1 <= raw_max_depth <= StructShapeResult.MAX_DEPTH):
            self._fail(f"'maxDepth' must be an int in 1..{StructShapeResult.MAX_DEPTH}")
        if raw_max_depth != max_depth:
            self._fail(f"returned maxDepth={raw_max_depth} does not match requested maxDepth={max_depth}")
        raw_truncated_by_depth = payload.get("truncatedByDepth")
        if type(raw_truncated_by_depth) is not bool:
            self._fail("'truncatedByDepth' must be a boolean")

        # derive the tree from all reported fields before verifying admitted sources
        findings = self._decode_findings(payload)
        tree = MatlabStructShapeDecoder(self._sites, raw_max_depth, site_mode=site_mode).decode(payload["fields"], findings.causes)
        coverage = findings.coverage({"produced": tree.dropped_producers, "consumed": tree.dropped_consumers})

        self._sites.check_coverage()
        if self._query is None:
            return StructShapeResult.unsupported(
                "Query location was filtered out by project policy.",
                site_mode=site_mode,
                max_depth=max_depth,
                dropped_locations=self._sites.dropped_locations,
                failed_files=findings.diagnostics.failed_files,
                skipped_files=findings.diagnostics.skipped_files,
                dropped_diagnostics=findings.diagnostics.dropped,
            )
        self._sites.verify()

        return StructShapeResult(
            coverage=coverage,
            query=self._query,
            site_mode=site_mode,
            max_depth=raw_max_depth,
            truncated_by_depth=raw_truncated_by_depth,
            field_count=tree.field_count,
            unresolved_candidate_count=findings.candidate_count,
            unresolved_candidates_received=findings.received,
            unresolved_candidates=findings.candidates,
            fields=tree.fields,
            failed_files=list(findings.diagnostics.failed_files),
            skipped_files=list(findings.diagnostics.skipped_files),
            dropped_diagnostics=findings.diagnostics.dropped,
            dropped_locations=list(self._sites.dropped_locations),
        )
