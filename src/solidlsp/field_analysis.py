"""Field usage, coverage and struct contracts shared by language servers and clients."""

# SPDX-License-Identifier: MIT

import dataclasses
from collections.abc import Sequence
from typing import ClassVar, Literal, get_args

from solidlsp import ls_types
from solidlsp.navigation import DroppedNavigationDiagnostic, DroppedReferenceLocation

FieldPathCompletenessStatus = Literal["complete", "partial", "unsupported"]


@dataclasses.dataclass(frozen=True, kw_only=True)
class FieldSelection:
    """A field path relative to its root variable. An empty path selects the entire struct."""

    uri: str
    relative_path: str
    range: ls_types.Range
    root_variable: str
    segments: tuple[str, ...]
    enclosing_scope: str
    origins: tuple[str, ...] = ()

    @property
    def display_path(self) -> str:
        """Return the dotted path relative to the root variable."""
        return ".".join(self.segments)


@dataclasses.dataclass(frozen=True, kw_only=True)
class FieldSiteContext:
    """Source and expression shared by admitted field occurrences."""

    uri: str
    relative_path: str
    expression: str
    enclosing_scope: str
    syntax_kind: str
    conditional: bool = False
    via_helper: str | None = None


@dataclasses.dataclass(frozen=True, kw_only=True)
class FieldSite:
    """One producer, reader or existence check at its exact UTF-16 range."""

    context: FieldSiteContext
    range: ls_types.Range


@dataclasses.dataclass(frozen=True, kw_only=True)
class FieldUsageSite(FieldSite):
    """A field occurrence with its relationship to the selected path."""

    match_role: str
    origin_label: str | None = None
    snippet: str | None = None


FieldPathUnresolvedKind = Literal[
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
]


_VALID_FIELD_PATH_UNRESOLVED_KINDS: frozenset[str] = frozenset(get_args(FieldPathUnresolvedKind))
_VALID_FIELD_PATH_CANDIDATE_CATEGORIES: frozenset[str] = frozenset({"producer", "reader", "existence_check", "all"})


@dataclasses.dataclass(frozen=True, kw_only=True)
class FieldPathUnresolvedCandidate:
    """An unresolved dynamic, aggregate, or unknown-origin site that may affect struct field-path completeness."""

    uri: str
    relative_path: str | None
    range: ls_types.Range
    expression: str
    category: Literal["producer", "reader", "existence_check", "all"]
    kind: FieldPathUnresolvedKind
    reason: str

    def __post_init__(self) -> None:
        if self.category not in _VALID_FIELD_PATH_CANDIDATE_CATEGORIES:
            raise ValueError(f"Invalid FieldPathUnresolvedCandidate.category: {self.category!r}.")
        if self.kind not in _VALID_FIELD_PATH_UNRESOLVED_KINDS:
            raise ValueError(f"Invalid FieldPathUnresolvedCandidate.kind: {self.kind!r}.")
        if not isinstance(self.reason, str) or not self.reason.strip():
            raise ValueError("FieldPathUnresolvedCandidate.reason must be a non-blank string.")


FieldCoverageCauseKind = Literal[
    "unresolved_candidates",
    "workspace_discovery",
    "failed_files",
    "skipped_files",
    "release_unavailable",
    "field_limit",
    "analysis_limit",
    "analysis_incomplete",
]
FieldCoverageDimension = Literal["producer", "reader", "existence_check", "produced", "consumed"]

_VALID_FIELD_COVERAGE_CAUSE_KINDS: frozenset[str] = frozenset(get_args(FieldCoverageCauseKind))
_VALID_FIELD_COVERAGE_DIMENSIONS: frozenset[str] = frozenset(get_args(FieldCoverageDimension))


@dataclasses.dataclass(frozen=True, kw_only=True)
class FieldCoverageCause:
    """A source-independent reason for partial analysis and the categories it affects."""

    kind: FieldCoverageCauseKind
    affects: tuple[FieldCoverageDimension, ...]

    def __post_init__(self) -> None:
        if self.kind not in _VALID_FIELD_COVERAGE_CAUSE_KINDS:
            raise ValueError(f"Invalid FieldCoverageCause.kind: {self.kind!r}.")
        if (
            not isinstance(self.affects, tuple)
            or not self.affects
            or len(set(self.affects)) != len(self.affects)
            or any(dim not in _VALID_FIELD_COVERAGE_DIMENSIONS for dim in self.affects)
        ):
            raise ValueError(f"Invalid FieldCoverageCause.affects: {self.affects!r}.")


@dataclasses.dataclass(frozen=True, kw_only=True)
class FieldExclusionCount:
    """Confirmed occurrences excluded by project policy in one category."""

    dimension: FieldCoverageDimension
    count: int


@dataclasses.dataclass(frozen=True, kw_only=True)
class FieldAnalysisCoverage:
    """Server findings and effective coverage after project filtering."""

    causes: tuple[FieldCoverageCause, ...] = ()
    unsupported_reason: str | None = None
    filtered: tuple[FieldExclusionCount, ...] = ()

    @property
    def filtered_occurrence_count(self) -> int:
        """Total number of excluded confirmed occurrences."""
        return sum(item.count for item in self.filtered)

    def status_for(self, dimension: FieldCoverageDimension | None = None) -> FieldPathCompletenessStatus:
        """Return coverage for one category or the entire result."""
        if self.unsupported_reason is not None:
            return "unsupported"

        # combine server effects with excluded confirmed occurrences
        if dimension is None:
            return "partial" if self.causes or self.filtered_occurrence_count else "complete"
        affected = any(dimension in cause.affects for cause in self.causes)
        excluded = any(item.dimension == dimension and item.count > 0 for item in self.filtered)
        return "partial" if affected or excluded else "complete"

    @property
    def truncated_by_field_limit(self) -> bool:
        """Whether the server omitted a field at the tree limit."""
        return any(cause.kind == "field_limit" for cause in self.causes)


@dataclasses.dataclass(kw_only=True)
class FieldAnalysisResult:
    """
    A field analysis with admitted examples and the original candidate counts.

    :ivar unresolved_candidate_count: Total distinct candidates before server sampling.
    :ivar unresolved_candidates_received: Number of candidates before project filtering.
    :ivar unresolved_candidates: Examples admitted by project policy.
    :ivar dropped_diagnostics: Rejected file diagnostics with the category and rejection reason only.
    """

    coverage: FieldAnalysisCoverage
    query: FieldSelection | None = None
    workspace_scope: str = "closed_world_indexed_workspace"
    unresolved_candidate_count: int
    unresolved_candidates_received: int
    unresolved_candidates: list[FieldPathUnresolvedCandidate] = dataclasses.field(default_factory=list)
    failed_files: list[str] = dataclasses.field(default_factory=list)
    skipped_files: list[str] = dataclasses.field(default_factory=list)
    dropped_locations: list[DroppedReferenceLocation] = dataclasses.field(default_factory=list)
    dropped_diagnostics: tuple[DroppedNavigationDiagnostic, ...] = ()

    @property
    def status(self) -> FieldPathCompletenessStatus:
        return self.coverage.status_for()

    @property
    def unresolved_candidates_omitted(self) -> int:
        """Number of candidates omitted by the server's sample limit."""
        return self.unresolved_candidate_count - self.unresolved_candidates_received

    @property
    def unresolved_candidates_filtered(self) -> int:
        """Number of received examples excluded by project policy."""
        return self.unresolved_candidates_received - len(self.unresolved_candidates)


@dataclasses.dataclass(kw_only=True)
class FieldPathUsagesResult(FieldAnalysisResult):
    """Cross-file struct field-path producers, readers and existence checks."""

    snippets_included: bool = False
    producers: list[FieldUsageSite] = dataclasses.field(default_factory=list)
    readers: list[FieldUsageSite] = dataclasses.field(default_factory=list)
    existence_checks: list[FieldUsageSite] = dataclasses.field(default_factory=list)

    @property
    def producer_status(self) -> FieldPathCompletenessStatus:
        return self.coverage.status_for("producer")

    @property
    def reader_status(self) -> FieldPathCompletenessStatus:
        return self.coverage.status_for("reader")

    @property
    def existence_check_status(self) -> FieldPathCompletenessStatus:
        return self.coverage.status_for("existence_check")

    @classmethod
    def unsupported(
        cls,
        reason: str,
        *,
        failed_files: Sequence[str] = (),
        skipped_files: Sequence[str] = (),
        dropped_diagnostics: tuple[DroppedNavigationDiagnostic, ...] = (),
        dropped_locations: list[DroppedReferenceLocation] | None = None,
    ) -> "FieldPathUsagesResult":
        return cls(
            coverage=FieldAnalysisCoverage(unsupported_reason=reason),
            unresolved_candidate_count=0,
            unresolved_candidates_received=0,
            failed_files=list(failed_files),
            skipped_files=list(skipped_files),
            dropped_diagnostics=dropped_diagnostics,
            dropped_locations=list(dropped_locations or ()),
        )


StructShapeSiteMode = Literal["counts", "sampled"]
StructFieldPresence = Literal["always", "conditional", "never"]
StructFieldConsumption = Literal["required", "optional", "never"]
StructContractFindingKind = Literal["missing_required_field", "unchecked_conditional_read", "dead_write"]


@dataclasses.dataclass(frozen=True, kw_only=True)
class StructContractFinding:
    """A single provable closed-world struct contract anomaly."""

    kind: StructContractFindingKind
    path: str
    produced: StructFieldPresence
    consumed: StructFieldConsumption
    has_existence_check: bool
    reason: str
    sites: tuple[FieldSite, ...] = ()


@dataclasses.dataclass(frozen=True, kw_only=True)
class StructContractAudit:
    """Opt-in closed-world contract audit derived solely from complete regions of a struct shape."""

    status: FieldPathCompletenessStatus
    findings: tuple[StructContractFinding, ...]
    skipped_partial_paths: tuple[str, ...]
    include_dead_writes: bool = False


@dataclasses.dataclass(kw_only=True)
class StructShapeFieldNode:
    """A single node in the unified produced/consumed nested struct field tree."""

    name: str
    path: str
    produced: StructFieldPresence
    consumed: StructFieldConsumption
    has_existence_check: bool
    status: FieldPathCompletenessStatus
    truncated_by_depth: bool = False
    producer_count: int = 0
    reader_count: int = 0
    existence_check_count: int = 0
    producers: list[FieldSite] = dataclasses.field(default_factory=list)
    readers: list[FieldSite] = dataclasses.field(default_factory=list)
    existence_checks: list[FieldSite] = dataclasses.field(default_factory=list)
    children: dict[str, "StructShapeFieldNode"] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass(kw_only=True)
class StructShapeResult(FieldAnalysisResult):
    """
    Produced and consumed fields with independent field and depth limits.

    :ivar site_mode: Whether the result includes representative sites. In counts mode
        the site lists are empty and the counts still cover all confirmed occurrences.
    """

    MAX_DEPTH: ClassVar[int] = 8

    site_mode: StructShapeSiteMode
    max_depth: int = 4
    truncated_by_depth: bool = False
    field_count: int = 0
    fields: dict[str, StructShapeFieldNode] = dataclasses.field(default_factory=dict)

    @classmethod
    def validate_options(cls, max_depth: int, site_mode: StructShapeSiteMode) -> None:
        """Check the requested depth and site selection before resolving the target."""
        if type(max_depth) is not int or not 1 <= max_depth <= cls.MAX_DEPTH:
            raise ValueError(f"max_depth must be an integer between 1 and {cls.MAX_DEPTH}; got {max_depth!r}")
        if site_mode not in get_args(StructShapeSiteMode):
            raise ValueError(f"site_mode must be 'counts' or 'sampled', got {site_mode!r}")

    @property
    def produced_status(self) -> FieldPathCompletenessStatus:
        return self.coverage.status_for("produced")

    @property
    def consumed_status(self) -> FieldPathCompletenessStatus:
        return self.coverage.status_for("consumed")

    @property
    def truncated_by_field_limit(self) -> bool:
        return self.coverage.truncated_by_field_limit

    def audit_contract(self, *, include_dead_writes: bool = False) -> StructContractAudit:
        """Check required reads and optional dead writes where the relevant coverage is complete."""
        return _StructContractAuditor(self, include_dead_writes=include_dead_writes).audit()

    @classmethod
    def unsupported(
        cls,
        reason: str,
        *,
        site_mode: StructShapeSiteMode,
        max_depth: int = 4,
        failed_files: Sequence[str] = (),
        skipped_files: Sequence[str] = (),
        dropped_diagnostics: tuple[DroppedNavigationDiagnostic, ...] = (),
        dropped_locations: list[DroppedReferenceLocation] | None = None,
    ) -> "StructShapeResult":
        return cls(
            coverage=FieldAnalysisCoverage(unsupported_reason=reason),
            site_mode=site_mode,
            max_depth=max_depth,
            unresolved_candidate_count=0,
            unresolved_candidates_received=0,
            failed_files=list(failed_files),
            skipped_files=list(skipped_files),
            dropped_diagnostics=dropped_diagnostics,
            dropped_locations=list(dropped_locations or ()),
        )


@dataclasses.dataclass(frozen=True)
class _SubtreeFacts:
    """Evidence needed to decide whether a write is unused."""

    consumed: bool
    complete: bool


class _StructContractAuditor:
    """Evaluate one shape in path order. A missing or unused parent covers its descendants."""

    def __init__(self, shape: StructShapeResult, *, include_dead_writes: bool) -> None:
        self._shape = shape
        self._include_dead_writes = include_dead_writes
        self._produced_complete = shape.produced_status == "complete"
        self._consumed_complete = shape.consumed_status == "complete"
        self._field_limit = shape.truncated_by_field_limit
        self._subtrees: dict[str, _SubtreeFacts] = {}
        self._findings: list[StructContractFinding] = []
        self._skipped: list[str] = []

    def audit(self) -> StructContractAudit:
        status = self._shape.status
        if status != "unsupported":
            # collect descendant evidence once for the optional write analysis
            if self._include_dead_writes and not self._field_limit:
                for node in self._shape.fields.values():
                    self._summarize(node)

            # report parent findings before independent child findings
            self._walk(self._shape.fields, ancestor_consumed=False)
            if self._shape.truncated_by_depth or self._field_limit or self._skipped:
                status = "partial"
        return StructContractAudit(
            status=status,
            findings=tuple(self._findings),
            skipped_partial_paths=tuple(self._skipped),
            include_dead_writes=self._include_dead_writes,
        )

    def _summarize(self, node: StructShapeFieldNode) -> _SubtreeFacts:
        consumed = node.consumed != "never" or node.has_existence_check
        complete = node.status == "complete" and not node.truncated_by_depth
        for child in node.children.values():
            facts = self._summarize(child)
            consumed |= facts.consumed
            complete &= facts.complete
        result = _SubtreeFacts(consumed=consumed, complete=complete)
        self._subtrees[node.path] = result
        return result

    def _walk(self, nodes: dict[str, StructShapeFieldNode], *, ancestor_consumed: bool) -> None:
        for key in sorted(nodes):
            node = nodes[key]
            if self._field_limit or node.truncated_by_depth:
                self._skipped.append(node.path)
                continue

            # partial parents can still have complete children
            if node.status != "complete":
                self._skipped.append(node.path)
            elif node.consumed == "required":
                if self._check_read(node) == "missing_required_field":
                    continue
            elif self._include_dead_writes and node.produced != "never" and not ancestor_consumed:
                if self._check_write(node):
                    continue

            if node.children:
                consumed = ancestor_consumed or node.consumed != "never" or node.has_existence_check
                self._walk(node.children, ancestor_consumed=consumed)

    def _check_read(self, node: StructShapeFieldNode) -> StructContractFindingKind | None:
        if node.produced == "always" or (node.produced == "conditional" and node.has_existence_check):
            return None
        if not self._produced_complete:
            self._skipped.append(node.path)
            return None

        kind: StructContractFindingKind
        if node.produced == "never":
            kind = "missing_required_field"
            reason = f"Field '{node.path}' is unconditionally read but never produced in the closed-world struct."
        else:
            kind = "unchecked_conditional_read"
            reason = f"Field '{node.path}' is only conditionally produced yet unconditionally read without an isfield existence check."
        self._report(node, kind, reason, node.readers or node.existence_checks)
        return kind

    def _check_write(self, node: StructShapeFieldNode) -> bool:
        facts = self._subtrees[node.path]
        if facts.consumed:
            return False
        if not self._consumed_complete or not facts.complete:
            self._skipped.append(node.path)
            return False
        reason = f"Field '{node.path}' is written but neither it nor any descendant is ever read or checked."
        self._report(node, "dead_write", reason, node.producers)
        return True

    def _report(self, node: StructShapeFieldNode, kind: StructContractFindingKind, reason: str, sites: Sequence[FieldSite]) -> None:
        self._findings.append(
            StructContractFinding(
                kind=kind,
                path=node.path,
                produced=node.produced,
                consumed=node.consumed,
                has_existence_check=node.has_existence_check,
                reason=reason,
                sites=tuple(sites),
            )
        )
