"""Decode one MATLAB field analysis against its committed source revisions."""

# SPDX-License-Identifier: MIT

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, TypeVar, cast, get_args

from solidlsp import ls_types
from solidlsp.language_servers.matlab_diagnostics import MatlabFileDiagnostics
from solidlsp.language_servers.matlab_sources import MatlabSourceTable
from solidlsp.language_servers.matlab_struct_shape import MatlabStructShapeDecoder
from solidlsp.ls import (
    DroppedReferenceLocation,
    FieldAnalysisCoverage,
    FieldCoverageCause,
    FieldCoverageCauseKind,
    FieldCoverageDimension,
    FieldExclusionCount,
    FieldPathUnresolvedCandidate,
    FieldPathUsagesResult,
    FieldSelection,
    FieldSite,
    FieldSiteContext,
    FieldUsageSite,
    StructShapeResult,
    StructShapeSiteMode,
)
from solidlsp.ls_exceptions import InvalidTextLocationError, SolidLSPException, StaleSymbolSourceError
from solidlsp.navigation import BoundPositionTarget
from solidlsp.symbol_source import SymbolSourceSnapshot, SymbolSourceVerifier, VerifiedSourceView

if TYPE_CHECKING:
    from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer


_SiteResult = TypeVar("_SiteResult")


@dataclass(kw_only=True)
class _FieldFile:
    """Locations from one admitted file in a field analysis response."""

    snapshot: SymbolSourceSnapshot
    ranges: list[ls_types.Range] = field(default_factory=list)

    def verify(self, view: VerifiedSourceView, method: str, *, include_snippets: bool) -> dict[int, str]:
        """Check exact UTF-16 endpoints and retain only requested source lines."""
        snippets: dict[int, str] = {}
        cached_line = -1
        text = ""
        ascii_line = False
        encoded = b""
        for location in self.ranges:
            for pos in (location["start"], location["end"]):
                line, col = pos["line"], pos["character"]
                try:
                    # A single struct constructor can have hundreds of sites on one line.
                    if line != cached_line:
                        text = view.analysis_line(line)
                        ascii_line = text.isascii()
                        encoded = b"" if ascii_line else text.encode("utf-16-le")
                        cached_line = line
                    if ascii_line:
                        if col > len(text):
                            raise InvalidTextLocationError("column past the end of the line")
                    else:
                        offset = 2 * col
                        if offset > len(encoded):
                            raise InvalidTextLocationError("column past the end of the line")
                        # A character boundary cannot start on a low surrogate.
                        if offset < len(encoded) and 0xDC00 <= int.from_bytes(encoded[offset : offset + 2], "little") <= 0xDFFF:
                            raise InvalidTextLocationError("column splits a UTF-16 surrogate pair")
                except (StaleSymbolSourceError, InvalidTextLocationError) as exc:
                    raise SolidLSPException(f"Invalid {method} response: invalid UTF-16 position ({line}, {col}): {exc}") from exc
                if include_snippets and pos is location["start"]:
                    snippets[line] = text
        return snippets


@dataclass(frozen=True, kw_only=True)
class _BoundContext:
    """An admitted site context and its file for range verification."""

    source: _FieldFile
    context: FieldSiteContext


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
    """Bind source and context indices for a single response and verify all admitted locations."""

    USAGES_METHOD = "matlab/fieldPathUsagesWithStatus"
    SHAPE_METHOD = MatlabStructShapeDecoder.RPC_NAME
    _USAGE_KEYS = frozenset({"producers", "readers", "existenceChecks"})
    _SHAPE_KEYS = frozenset({"maxDepth", "truncatedByDepth", "fields"})
    _USAGE_DIMENSIONS: frozenset[FieldCoverageDimension] = frozenset({"producer", "reader", "existence_check"})
    _SHAPE_DIMENSIONS: frozenset[FieldCoverageDimension] = frozenset({"produced", "consumed"})
    _QUERY_KEYS = frozenset({"sourceId", "range", "rootVariable", "segments", "enclosingScope", "origins"})
    _CANDIDATE_KEYS = frozenset({"sourceId", "range", "expression", "category", "kind", "reason"})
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
    _VALID_SYNTAX_KINDS = frozenset(
        {
            "dotted_write",
            "struct_literal",
            "setfield_literal",
            "dotted_read",
            "getfield_literal",
            "isfield_literal",
            "helper_read",
            "helper_existence_check",
            "helper_write",
        }
    )
    _VALID_UNRESOLVED_KINDS = frozenset(
        {
            "dynamic_field_access",
            "fieldnames_introspection",
            "dynamic_rmfield",
            "dynamic_setfield_getfield",
            "non_scalar_indexing",
            "unresolved_call_edge",
            "unknown_origin_access",
            "eval_or_assignin_taint",
            "nested_shared_mutation",
            "recursive_cycle",
            "fixed_point_not_converged",
            "mutated_persistent_storage",
            "loop_carried_taint",
            "try_catch_ambiguous",
            "unsupported_syntax",
            "unbound_param",
        }
    )

    def __init__(self, language_server: MatlabLanguageServer, target: BoundPositionTarget) -> None:
        self._ls = language_server
        self._target = target
        self._dropped_locations: list[DroppedReferenceLocation] = []
        self._source_cache: dict[int, _FieldFile | DroppedReferenceLocation] = {}
        self._next_context_id = 0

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
        prefix = f"Invalid {self._method} response: "
        if payload.get("outcome") == "unsupported":
            reason = payload.get("reason")
            if payload.keys() != {"outcome", "reason", "failedFiles", "skippedFiles"} or not isinstance(reason, str) or not reason.strip():
                raise SolidLSPException(prefix + "invalid unsupported outcome or reason.")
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
            raise SolidLSPException(prefix + "invalid outcome or analysis fields.")
        if payload["workspaceScope"] != self._VALID_WORKSPACE_SCOPE:
            raise SolidLSPException(prefix + "invalid workspaceScope.")
        self._sources = MatlabSourceTable(payload["sources"], self._method, self._target.source)
        self._uris = tuple(self._sources.uris)
        self._query = self._parse_query(payload["query"], allow_root=shape)
        self._contexts = [] if shape_mode == "counts" else self._parse_site_contexts(payload["siteContexts"])
        return payload

    def _validate_range(self, value: object, context: str) -> ls_types.Range:
        return self._ls._MatlabWireValidators._validate_lsp_range(value, context, rpc_name=self._method, exact_keys=True)

    def _parse_string_list(self, value: object, field_name: str) -> list[str]:
        return self._ls._MatlabWireValidators._parse_string_list(value, field_name, allow_none=False, rpc_name=self._method)

    def _source(self, source_id: object) -> _FieldFile | DroppedReferenceLocation:
        """Cache one admission decision per referenced source ID."""
        if type(source_id) is not int or not 0 <= source_id < len(self._uris):
            raise SolidLSPException(f"Invalid {self._method} response: invalid sourceId.")
        if source_id not in self._source_cache:
            uri = self._uris[source_id]
            absolute, relative, reason = self._ls._normalize_workspace_file_uri(uri, require_exists=False)
            if reason is not None or absolute is None or relative is None:
                self._source_cache[source_id] = DroppedReferenceLocation(uri="", reason=reason or "invalid_item")
            else:
                self._source_cache[source_id] = _FieldFile(snapshot=self._sources.admit(uri, absolute, relative))
        return self._source_cache[source_id]

    def _location(self, source_id: object, location: ls_types.Range) -> SymbolSourceSnapshot | None:
        source = self._source(source_id)
        if isinstance(source, DroppedReferenceLocation):
            self._dropped_locations.append(source)
            return None
        source.ranges.append(location)
        return source.snapshot

    def _check_source_coverage(self) -> None:
        """Check all references, including locations excluded by project policy."""
        if len(self._source_cache) != len(self._uris) or self._next_context_id != len(self._contexts):
            raise SolidLSPException(f"Invalid {self._method} response: unreferenced source or site context.")

    def _parse_query(self, raw: object, *, allow_root: bool) -> FieldSelection | None:
        if not isinstance(raw, dict) or raw.keys() != self._QUERY_KEYS:
            raise SolidLSPException(f"Invalid {self._method} response: unexpected query fields.")
        item = cast(dict[str, Any], raw)
        location = self._validate_range(item["range"], "query")
        root = item["rootVariable"]
        scope = item["enclosingScope"]
        segments = self._parse_string_list(item["segments"], "query.segments")
        origins = self._parse_string_list(item["origins"], "query.origins")
        if not isinstance(root, str) or not root or not isinstance(scope, str):
            raise SolidLSPException(f"Invalid {self._method} response: malformed query root or scope.")
        if (not allow_root and not segments) or not all(segments):
            raise SolidLSPException(f"Invalid {self._method} response: invalid query.segments.")

        if item["sourceId"] != 0:
            raise SolidLSPException(f"Invalid {self._method} response: query must reference sourceId 0.")
        source = self._location(item["sourceId"], location)
        if source is None:
            return None
        if self._ls._norm_platform_path(source.absolute_path) != self._ls._norm_platform_path(self._target.source.absolute_path):
            raise SolidLSPException(f"Invalid {self._method} response: query source does not match requested file.")
        return FieldSelection(
            uri=source.uri,
            relative_path=source.relative_path,
            range=location,
            root_variable=root,
            segments=tuple(segments),
            enclosing_scope=scope,
            origins=tuple(origins),
        )

    def _parse_site_contexts(self, raw: object) -> list[_BoundContext | DroppedReferenceLocation]:
        """Bind each distinct context to its source without counting it as an occurrence."""
        if not isinstance(raw, list):
            raise SolidLSPException(f"Invalid {self._method} response: siteContexts must be a list.")

        # validate the complete context identity even for files excluded by project policy
        required = {"sourceId", "expression", "enclosingScope", "syntaxKind", "conditional"}
        seen: set[tuple[int, str, str, str, bool, str | None]] = set()
        contexts: list[_BoundContext | DroppedReferenceLocation] = []
        for index, raw_item in enumerate(raw):
            if not isinstance(raw_item, dict) or raw_item.keys() not in (required, required | {"viaHelper"}):
                raise SolidLSPException(f"Invalid {self._method} response: unexpected keys in siteContexts[{index}].")
            item = cast(dict[str, Any], raw_item)
            source_id = item["sourceId"]
            source = self._source(source_id)
            expression = item["expression"]
            scope = item["enclosingScope"]
            syntax = item["syntaxKind"]
            conditional = item["conditional"]
            helper = item.get("viaHelper")
            if (
                not isinstance(expression, str)
                or not isinstance(scope, str)
                or not isinstance(syntax, str)
                or syntax not in self._VALID_SYNTAX_KINDS
                or type(conditional) is not bool
                or ("viaHelper" in item and not isinstance(helper, str))
            ):
                raise SolidLSPException(f"Invalid {self._method} response: malformed siteContexts[{index}].")
            key = (source_id, expression, scope, syntax, conditional, helper)
            if key in seen:
                raise SolidLSPException(f"Invalid {self._method} response: duplicate context at siteContexts[{index}].")
            seen.add(key)

            # keep excluded contexts free of source text
            if isinstance(source, DroppedReferenceLocation):
                contexts.append(source)
                continue
            context = FieldSiteContext(
                uri=source.snapshot.uri,
                relative_path=source.snapshot.relative_path,
                expression=expression,
                enclosing_scope=scope,
                syntax_kind=syntax,
                conditional=conditional,
                via_helper=helper,
            )
            contexts.append(_BoundContext(source=source, context=context))
        return contexts

    def _resolve_site(
        self,
        item: dict[str, Any],
        label: str,
        create: Callable[[FieldSiteContext, ls_types.Range], _SiteResult],
    ) -> _SiteResult | None:
        context_id = item["contextId"]
        if type(context_id) is not int or not 0 <= context_id < len(self._contexts) or context_id > self._next_context_id:
            raise SolidLSPException(f"Invalid {self._method} response: invalid contextId in {label}.")
        if context_id == self._next_context_id:
            self._next_context_id += 1

        bound = self._contexts[context_id]
        location = self._validate_range(item["range"], label)
        if isinstance(bound, DroppedReferenceLocation):
            self._dropped_locations.append(bound)
            return None
        bound.source.ranges.append(location)
        return create(bound.context, location)

    def admit_shape_source(self, source_id: int) -> bool:
        """Register a contributing revision even when it has no sampled sites."""
        return isinstance(self._source(source_id), _FieldFile)

    def read_shape_site(self, raw: object, label: str) -> FieldSite | None:
        """Resolve one sampled shape site or account for its exclusion."""
        if not isinstance(raw, dict) or raw.keys() != {"contextId", "range"}:
            raise SolidLSPException(f"Invalid {self._method} response: malformed site in {label}.")
        return self._resolve_site(
            cast(dict[str, Any], raw),
            label,
            lambda context, location: FieldSite(context=context, range=location),
        )

    def _parse_occurrences(self, raw_items: object, label: str) -> tuple[list[_UsageSiteEvidence], int]:
        if not isinstance(raw_items, list):
            raise SolidLSPException(f"Invalid {self._method} response: '{label}' must be a list")
        required = {"contextId", "range", "matchRole"}
        sites: list[_UsageSiteEvidence] = []
        for raw in raw_items:
            if not isinstance(raw, dict) or raw.keys() not in (required, required | {"originLabel"}):
                raise SolidLSPException(f"Invalid {self._method} response: malformed occurrence in {label}.")
            item = cast(dict[str, Any], raw)
            role = item["matchRole"]
            origin = item.get("originLabel")
            if not isinstance(role, str) or role not in self._VALID_MATCH_ROLES or ("originLabel" in item and not isinstance(origin, str)):
                raise SolidLSPException(f"Invalid {self._method} response: invalid match role or origin in {label}.")
            site = self._resolve_site(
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
        prefix = f"Invalid {self._method} response: "
        # account for every candidate before project filtering
        total = payload.get("unresolvedCandidateCount")
        raw_candidates = payload.get("unresolvedCandidates")
        if type(total) is not int or total < 0:
            raise SolidLSPException(prefix + "invalid unresolvedCandidateCount.")
        expected = min(total, self._MAX_CANDIDATE_EXAMPLES)
        if not isinstance(raw_candidates, list) or len(raw_candidates) != expected:
            raise SolidLSPException(prefix + "unresolvedCandidates does not match unresolvedCandidateCount and the sample limit.")
        failed = self._parse_string_list(payload.get("failedFiles"), "failedFiles")
        skipped = self._parse_string_list(payload.get("skippedFiles"), "skippedFiles")

        # an impact can extend beyond the category of an individual example
        raw_causes = payload.get("coverageCauses")
        if not isinstance(raw_causes, list):
            raise SolidLSPException(prefix + "coverageCauses must be a list.")
        causes: list[FieldCoverageCause] = []
        seen: set[str] = set()
        for raw in raw_causes:
            if not isinstance(raw, dict) or raw.keys() != {"kind", "affects"}:
                raise SolidLSPException(prefix + "invalid coverageCauses entry.")
            kind = raw["kind"]
            if not isinstance(kind, str) or kind not in get_args(FieldCoverageCauseKind) or kind in seen:
                raise SolidLSPException(prefix + "invalid or duplicate coverage cause kind.")
            dimensions = self._parse_string_list(raw["affects"], "coverageCauses.affects")
            impacts = set(dimensions)
            if not impacts or len(impacts) != len(dimensions) or not impacts.issubset(self._dimensions):
                raise SolidLSPException(prefix + "coverageCauses.affects requires distinct categories for this method.")
            if kind in self._GLOBAL_CAUSES and impacts != self._dimensions:
                raise SolidLSPException(prefix + f"{kind} must affect all categories.")
            if kind in self._SHAPE_CAUSES and "consumed" not in self._dimensions:
                raise SolidLSPException(prefix + f"{kind} requires a struct shape.")
            if kind == "analysis_incomplete" and impacts != {"consumed"}:
                raise SolidLSPException(prefix + "analysis_incomplete must affect consumption only.")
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
                raise SolidLSPException(prefix + f"coverageCauses disagrees with {kind}.")

        return _FieldFindings(
            causes=tuple(causes),
            candidate_count=total,
            received=len(raw_candidates),
            candidates=self._parse_unresolved_candidates(raw_candidates),
            diagnostics=MatlabFileDiagnostics.admit(self._ls, failed, skipped),
        )

    def _verify_sources(self, *, include_snippets: bool = False) -> dict[str, dict[int, str]]:
        """Verify each admitted source once and retain only requested lines."""
        snippets: dict[str, dict[int, str]] = {}
        for admitted in self._source_cache.values():
            if isinstance(admitted, DroppedReferenceLocation):
                continue
            buffer = self._ls.find_open_buffer_for_path(admitted.snapshot.absolute_path)
            view = SymbolSourceVerifier.read_verified_source(admitted.snapshot, buffer)
            lines = admitted.verify(view, self._method, include_snippets=include_snippets)
            if lines:
                snippets[admitted.snapshot.uri] = lines
        return snippets

    def _parse_unresolved_candidates(self, raw_candidates: list[Any]) -> list[FieldPathUnresolvedCandidate]:
        parsed: list[FieldPathUnresolvedCandidate] = []
        for raw_item in raw_candidates:
            if not isinstance(raw_item, dict) or raw_item.keys() != self._CANDIDATE_KEYS:
                raise SolidLSPException(f"Invalid {self._method} response: malformed unresolved candidate")
            item = cast(dict[str, Any], raw_item)
            expression = item.get("expression")
            category = item.get("category")
            kind = item.get("kind")
            reason = item.get("reason")
            if (
                not isinstance(expression, str)
                or not isinstance(category, str)
                or category not in self._VALID_CANDIDATE_CATEGORIES
                or not isinstance(kind, str)
                or kind not in self._VALID_UNRESOLVED_KINDS
                or not isinstance(reason, str)
                or not reason
            ):
                raise SolidLSPException(f"Invalid {self._method} response: malformed unresolved candidate {item!r}")
            valid_range = self._validate_range(item.get("range"), "unresolvedCandidates")
            source = self._location(item["sourceId"], valid_range)
            if source is None:
                continue
            parsed.append(
                FieldPathUnresolvedCandidate(
                    uri=source.uri,
                    relative_path=source.relative_path,
                    range=valid_range,
                    expression=expression,
                    category=category,
                    kind=kind,
                    reason=reason,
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
        self._check_source_coverage()
        if self._query is None:
            return FieldPathUsagesResult.unsupported(
                "Query location was filtered out by project policy.",
                dropped_locations=self._dropped_locations,
                failed_files=findings.diagnostics.failed_files,
                skipped_files=findings.diagnostics.skipped_files,
                dropped_diagnostics=findings.diagnostics.dropped,
            )

        # extract requested snippets from the same verified source text
        snippets = self._verify_sources(include_snippets=include_snippets)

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
            dropped_locations=list(self._dropped_locations),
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
            raise SolidLSPException(f"Invalid {self._method} response: 'maxDepth' must be an int in 1..{StructShapeResult.MAX_DEPTH}")
        if raw_max_depth != max_depth:
            raise SolidLSPException(
                f"Invalid {self._method} response: returned maxDepth={raw_max_depth} does not match requested maxDepth={max_depth}"
            )
        raw_truncated_by_depth = payload.get("truncatedByDepth")
        if type(raw_truncated_by_depth) is not bool:
            raise SolidLSPException(f"Invalid {self._method} response: 'truncatedByDepth' must be a boolean")

        # derive the tree from all reported fields before verifying admitted sources
        findings = self._decode_findings(payload)
        tree = MatlabStructShapeDecoder(self, raw_max_depth, site_mode=site_mode).decode(payload["fields"], findings.causes)
        coverage = findings.coverage({"produced": tree.dropped_producers, "consumed": tree.dropped_consumers})

        self._check_source_coverage()
        if self._query is None:
            return StructShapeResult.unsupported(
                "Query location was filtered out by project policy.",
                site_mode=site_mode,
                max_depth=max_depth,
                dropped_locations=self._dropped_locations,
                failed_files=findings.diagnostics.failed_files,
                skipped_files=findings.diagnostics.skipped_files,
                dropped_diagnostics=findings.diagnostics.dropped,
            )
        self._verify_sources()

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
            dropped_locations=list(self._dropped_locations),
        )
