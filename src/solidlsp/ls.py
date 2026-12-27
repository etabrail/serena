# SPDX-License-Identifier: MIT

import contextvars
import dataclasses
import hashlib
import json
import logging
import os
import pathlib
import re
import shutil
import threading
import uuid
from abc import ABC, abstractmethod
from collections import defaultdict
from collections.abc import Callable, Collection, Hashable, Iterable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from copy import copy
from dataclasses import dataclass
from pathlib import Path, PurePath
from time import monotonic, perf_counter, sleep
from typing import Any, ClassVar, Literal, Self, Union, cast, get_args
from urllib.parse import urlparse

import pathspec
from ruamel.yaml.scalarstring import DoubleQuotedScalarString, SingleQuotedScalarString
from sensai.util.helper import mark_used
from sensai.util.pickle import getstate

from serena.util.file_system import is_symlink_or_junction, match_path
from serena.util.text_utils import MatchedConsecutiveLines
from solidlsp import ls_types
from solidlsp.dependency_provider import (
    LanguageServerDependencyProvider,
    LanguageServerDependencyProviderBaseCommand,
    LanguageServerDependencyProviderSinglePath,
    LanguageServerDependencyProviderUvx,
)
from solidlsp.initialize_params import DefaultInitializeParamsBuilder, InitializeParamsBuilder
from solidlsp.ls_config import FilenameMatcher, LanguageServerConfig
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.ls_process import DEFAULT_LS_REQUEST_TIMEOUT, LanguageServerInterface, StdioLanguageServer, TCPLanguageServer
from solidlsp.ls_progress import WorkDoneProgressTracker
from solidlsp.ls_types import UnifiedSymbolInformation
from solidlsp.ls_utils import FileUtils, PathUtils, TextUtils
from solidlsp.lsp_protocol_handler import lsp_types
from solidlsp.lsp_protocol_handler import lsp_types as LSPTypes
from solidlsp.lsp_protocol_handler.lsp_constants import LSPConstants
from solidlsp.lsp_protocol_handler.lsp_types import (
    Definition,
    DefinitionParams,
    DocumentSymbol,
    ErrorCodes,
    ImplementationParams,
    InitializeParams,
    InitializeResult,
    LocationLink,
    RenameParams,
    SymbolInformation,
    SymbolKind,
    TypeHierarchyItem,
    WorkspaceFolder,
)
from solidlsp.lsp_protocol_handler.server import (
    LSPError,
    ProcessLaunchInfo,
    StringDict,
)
from solidlsp.navigation import (
    NON_DECLARATION_REFERENCE_ROLES,
    AuthoritativeDefinitionResult,
    AuthoritativeImplementationsResult,
    AuthoritativeMutations,
    AuthoritativeNavigation,
    AuthoritativeReferencesResult,
    BoundPositionTarget,
    DroppedLocationReason,
    DroppedNavigationDiagnostic,
    DroppedReferenceLocation,
    ExternalDefinitionCandidate,
    ExternalNavigationTarget,
    ExternalTargetOrigin,
    FileExternalTarget,
    ImplementationCoverage,
    LabelOnlyDefinitionCandidate,
    LocalDefinitionCandidate,
    NavigationDefinitionCandidate,
    NavigationPosition,
    NavigationRange,
    NavigationUnresolvedCandidate,
    ReferenceCompletenessStatus,
    ReferenceCoverage,
    ReferenceRole,
    ReferenceSymbolScope,
    SymbolBody,
    SymbolQueryCoverage,
)
from solidlsp.settings import SolidLSPSettings
from solidlsp.symbol_source import SymbolSourceSnapshot
from solidlsp.test_impact import AuthoritativeTestImpact
from solidlsp.util.cache import RelativePathCache
from solidlsp.util.pickle_util import SafePickleLoader
from solidlsp.workspace_configuration import WorkspaceConfiguration

RawDocumentSymbol = Union[DocumentSymbol, SymbolInformation]
"""
Type alias for the raw symbol information returned by a language server in response to a
`textDocument/documentSymbol` request.
The `DocumentSymbol` is the preferred type, but the legacy type `SymbolInformation` is also still used.
"""

log = logging.getLogger(__name__)

# backward compatibility (support old imports of these classes from this module)
mark_used(
    LanguageServerDependencyProvider,
    LanguageServerDependencyProviderBaseCommand,
    LanguageServerDependencyProviderUvx,
    LanguageServerDependencyProviderSinglePath,
)

_debug_enabled = log.isEnabledFor(logging.DEBUG)
"""Serves as a flag that triggers additional computation when debug logging is enabled."""


@dataclasses.dataclass(kw_only=True)
class ReferenceInSymbol:
    """A symbol retrieved when requesting reference to a symbol, together with the location of the reference"""

    symbol: ls_types.UnifiedSymbolInformation
    line: int
    character: int
    source_snapshot: SymbolSourceSnapshot | None = None


FieldPathCompletenessStatus = Literal["complete", "partial", "unsupported"]
SymbolQueryScopeKind = Literal["workspace", "directory", "file"]
SymbolQueryView = Literal["physical", "logical"]
SymbolMatchMode = Literal["exact", "suffix", "substring", "anchored_substring"]
DefinitionResolutionStatus = Literal["resolved", "external", "ambiguous", "unsupported", "not_found"]


@dataclasses.dataclass(kw_only=True)
class ReferenceLocationsResult:
    """Reference locations together with completeness metadata from the language server and SolidLSP normalization."""

    locations: list[ls_types.Location]
    coverage: ReferenceCoverage = dataclasses.field(default_factory=ReferenceCoverage)


@dataclasses.dataclass(kw_only=True)
class ReferencingSymbolsResult:
    """Referencing symbols together with completeness metadata."""

    references: list[ReferenceInSymbol]
    coverage: ReferenceCoverage = dataclasses.field(default_factory=ReferenceCoverage)


@dataclasses.dataclass(kw_only=True)
class ImplementationLocationsResult:
    """Implementation locations and coverage of the search."""

    locations: list[ls_types.Location]
    coverage: ImplementationCoverage = dataclasses.field(default_factory=ImplementationCoverage)


@dataclasses.dataclass(frozen=True, kw_only=True)
class DocumentDiagnosticsResult:
    """Diagnostics of a document, qualified by whether the language server has reported on the document."""

    diagnostics: list[ls_types.Diagnostic]
    is_reported: bool = True
    """
    whether the diagnostics rest on a report of the language server.
    If False, the server did not report in time, and the absence of diagnostics has no significance.
    """


@dataclasses.dataclass(kw_only=True)
class ImplementingSymbolsResult:
    """Implementing symbols and coverage after location-to-symbol resolution."""

    symbols: list[ls_types.UnifiedSymbolInformation]
    coverage: ImplementationCoverage = dataclasses.field(default_factory=ImplementationCoverage)


@dataclasses.dataclass(frozen=True, kw_only=True)
class ExternalDefinitionTarget:
    """Metadata for a symbol whose declaration resolves outside the repository (e.g., MATLAB toolbox/built-in)."""

    qualified_name: str
    origin: ExternalTargetOrigin | None = None
    uri: str | None = None
    fs_path: str | None = None
    kind: str | None = None


@dataclasses.dataclass(frozen=True, kw_only=True)
class DefinitionCandidate:
    """A candidate declaration returned when a definition lookup is ambiguous."""

    label: str
    uri: str | None = None
    range: ls_types.Range | None = None
    external_target: ExternalDefinitionTarget | None = None


@dataclasses.dataclass(kw_only=True)
class DefinitionLocationsResult:
    """Definition locations together with structured resolution status and external/ambiguity metadata."""

    locations: list[ls_types.Location]
    status: DefinitionResolutionStatus = "resolved"
    reason: str | None = None
    external_target: ExternalDefinitionTarget | None = None
    candidates: list[DefinitionCandidate] = dataclasses.field(default_factory=list)
    dropped_locations: list[DroppedReferenceLocation] = dataclasses.field(default_factory=list)


@dataclasses.dataclass(kw_only=True)
class DefiningSymbolResult:
    """Defining symbol together with structured resolution status and external/ambiguity metadata."""

    symbol: ls_types.UnifiedSymbolInformation | None
    status: DefinitionResolutionStatus = "resolved"
    reason: str | None = None
    external_target: ExternalDefinitionTarget | None = None
    candidates: list[DefinitionCandidate] = dataclasses.field(default_factory=list)
    dropped_locations: list[DroppedReferenceLocation] = dataclasses.field(default_factory=list)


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

    @staticmethod
    def _subtree_has_consumption(node: StructShapeFieldNode) -> bool:
        """Whether this field or any known descendant is read or existence-checked."""
        if node.consumed != "never" or node.has_existence_check:
            return True
        return any(StructShapeResult._subtree_has_consumption(child) for child in node.children.values())

    @staticmethod
    def _subtree_has_incomplete_or_truncated(node: StructShapeFieldNode) -> bool:
        """Whether this field or any known descendant is partial/incomplete or depth-truncated."""
        if node.status != "complete" or node.truncated_by_depth:
            return True
        return any(StructShapeResult._subtree_has_incomplete_or_truncated(child) for child in node.children.values())

    def audit_contract(self, *, include_dead_writes: bool = False) -> StructContractAudit:
        """
        Perform a strictly sound, opt-in closed-world struct contract audit.

        Findings are emitted only for fields whose relevant direction (``produced_status`` for
        missing/unchecked reads; ``consumed_status`` for optional dead-write detection) AND node
        status are ``"complete"``, with no depth or field-limit truncation. Partial or truncated
        subtrees are recorded in ``skipped_partial_paths`` rather than guessed.
        """
        if self.status == "unsupported":
            return StructContractAudit(
                status="unsupported",
                findings=(),
                skipped_partial_paths=(),
                include_dead_writes=include_dead_writes,
            )

        findings: list[StructContractFinding] = []
        skipped: list[str] = []
        produced_complete = self.produced_status == "complete"
        consumed_complete = self.consumed_status == "complete"
        field_limit_hit = self.truncated_by_field_limit

        def _walk(nodes: dict[str, StructShapeFieldNode], *, ancestor_consumed: bool = False) -> None:
            for key in sorted(nodes.keys()):
                node = nodes[key]
                node_consumed_here = ancestor_consumed or node.consumed != "never" or node.has_existence_check
                node_complete = node.status == "complete" and not node.truncated_by_depth and not field_limit_hit
                if not node_complete:
                    skipped.append(node.path)
                    if not node.truncated_by_depth and not field_limit_hit and node.children:
                        _walk(node.children, ancestor_consumed=node_consumed_here)
                    continue

                emitted_missing_required = False
                emitted_dead_write = False

                if node.consumed == "required" and node.produced != "always":
                    if node.produced == "never":
                        if produced_complete:
                            evidence_sites = tuple(node.readers) if node.readers else tuple(node.existence_checks)
                            findings.append(
                                StructContractFinding(
                                    kind="missing_required_field",
                                    path=node.path,
                                    produced=node.produced,
                                    consumed=node.consumed,
                                    has_existence_check=node.has_existence_check,
                                    reason=f"Field '{node.path}' is unconditionally read but never produced in the closed-world struct.",
                                    sites=evidence_sites,
                                )
                            )
                            emitted_missing_required = True
                        else:
                            skipped.append(node.path)
                    elif node.produced == "conditional" and not node.has_existence_check:
                        if produced_complete:
                            evidence_sites = tuple(node.readers) if node.readers else tuple(node.existence_checks)
                            findings.append(
                                StructContractFinding(
                                    kind="unchecked_conditional_read",
                                    path=node.path,
                                    produced=node.produced,
                                    consumed=node.consumed,
                                    has_existence_check=node.has_existence_check,
                                    reason=(
                                        f"Field '{node.path}' is only conditionally produced yet unconditionally read "
                                        "without an isfield existence check."
                                    ),
                                    sites=evidence_sites,
                                )
                            )
                        else:
                            skipped.append(node.path)

                if include_dead_writes and node.produced != "never" and not ancestor_consumed and not self._subtree_has_consumption(node):
                    if consumed_complete and not self._subtree_has_incomplete_or_truncated(node):
                        findings.append(
                            StructContractFinding(
                                kind="dead_write",
                                path=node.path,
                                produced=node.produced,
                                consumed=node.consumed,
                                has_existence_check=node.has_existence_check,
                                reason=f"Field '{node.path}' is written but neither it nor any descendant is ever read or checked.",
                                sites=tuple(node.producers),
                            )
                        )
                        emitted_dead_write = True
                    else:
                        skipped.append(node.path)

                if node.children and not emitted_dead_write and not emitted_missing_required:
                    _walk(node.children, ancestor_consumed=node_consumed_here)

        _walk(self.fields)
        dedup_skipped = tuple(dict.fromkeys(skipped))
        audit_status: FieldPathCompletenessStatus = (
            "complete"
            if (self.status == "complete" and not self.truncated_by_depth and not field_limit_hit and not dedup_skipped)
            else "partial"
        )
        return StructContractAudit(
            status=audit_status,
            findings=tuple(findings),
            skipped_partial_paths=dedup_skipped,
            include_dead_writes=include_dead_writes,
        )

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


@dataclasses.dataclass(frozen=True, kw_only=True)
class SymbolQueryPathSegment:
    """A single file-local path component with an optional 0-based overload index."""

    name: str
    overload_index: int | None = None


@dataclasses.dataclass(frozen=True, kw_only=True)
class SymbolQueryAllSelector:
    """Selects all symbols in scope (or only top-level declarations when ``top_level_only`` is True)."""

    top_level_only: bool = False


@dataclasses.dataclass(frozen=True, kw_only=True)
class SymbolQueryNamePathSelector:
    """Selects symbols by file-local physical name-path segments."""

    segments: tuple[SymbolQueryPathSegment, ...]
    match_mode: SymbolMatchMode = "suffix"


@dataclasses.dataclass(frozen=True, kw_only=True)
class SymbolQueryQualifiedNameSelector:
    """Selects symbols by language-qualified namespace path plus optional local ``/`` tail."""

    qualified_path: str
    overload_index: int | None = None
    local_segments: tuple[SymbolQueryPathSegment, ...] = ()
    match_mode: SymbolMatchMode = "suffix"


SymbolQuerySelector = SymbolQueryAllSelector | SymbolQueryNamePathSelector | SymbolQueryQualifiedNameSelector


@dataclasses.dataclass(frozen=True, kw_only=True)
class SymbolQuery:
    """Typed request for an authoritative server-owned symbol catalog query."""

    scope_kind: SymbolQueryScopeKind
    selector: SymbolQuerySelector
    scope_relative_path: str | None = None
    view: SymbolQueryView = "logical"
    include_kinds: tuple[ls_types.SymbolKind, ...] | None = None
    exclude_kinds: tuple[ls_types.SymbolKind, ...] | None = None
    depth: int = 0


@dataclasses.dataclass(frozen=True, kw_only=True)
class CatalogSymbolRecord:
    """A projected symbol declaration physically owned by its enclosing :class:`SymbolQueryFile`."""

    id: str
    name: str
    kind: ls_types.SymbolKind
    name_path: str
    range: ls_types.Range
    selection_range: ls_types.Range
    qualified_name: str | None = None
    container_name: str = ""
    overload_index: int | None = None
    child_ids: tuple[str, ...] | None = None


@dataclasses.dataclass(frozen=True, kw_only=True)
class SymbolQueryFile:
    """A canonical file revision and the non-empty symbols physically owned by that file."""

    snapshot: SymbolSourceSnapshot
    symbols: tuple[CatalogSymbolRecord, ...]

    def __post_init__(self) -> None:
        if not self.symbols:
            raise ValueError("SymbolQueryFile requires a non-empty symbols tuple.")


@dataclasses.dataclass(kw_only=True)
class SymbolQueryResult:
    """Admitted file-grouped symbol catalog and evidence for the requested view."""

    coverage: SymbolQueryCoverage = dataclasses.field(default_factory=SymbolQueryCoverage)
    scope_kind: SymbolQueryScopeKind = "workspace"
    view: SymbolQueryView = "logical"
    depth: int = 0
    matched_root_ids: list[str] = dataclasses.field(default_factory=list)
    files: tuple[SymbolQueryFile, ...] = ()


_ACTIVE_TRANSACTION_TOKEN: contextvars.ContextVar[str | None] = contextvars.ContextVar("solidlsp_active_transaction_token", default=None)


class PathReservedError(SolidLSPException):
    """Raised when a caller attempts to open a path currently reserved by an active workspace edit transaction."""


class WorkspaceEditRollbackError(SolidLSPException):
    """Raised when rollback after a failed transactional workspace edit encounters one or more errors."""

    def __init__(self, original_error: Exception, rollback_errors: list[Exception]) -> None:
        self.original_error = original_error
        self.rollback_errors = rollback_errors
        details = "; ".join(f"{type(e).__name__}: {e}" for e in rollback_errors)
        super().__init__(f"Workspace edit failed ({type(original_error).__name__}: {original_error}) and rollback also failed: {details}")


class CommittedSyncFailedError(SolidLSPException):
    """Raised when disk mutations have already committed, but post-commit LS synchronization failed."""

    def __init__(self, executed_operations: list[str], failed_uris: list[str], reason: str) -> None:
        self.executed_operations = executed_operations
        self.failed_uris = failed_uris
        self.reason = reason
        super().__init__(
            f"Workspace edit committed to disk ({len(executed_operations)} operation(s)), "
            f"but post-commit language server synchronization failed: {reason}"
        )


@dataclass(frozen=True)
class MutationResourceInventory:
    """The server-owned inventory of files and directories bound into a mutation plan."""

    files: tuple[tuple[str, str], ...] = ()
    directories: tuple[str, ...] = ()

    @property
    def file_hashes(self) -> dict[str, str]:
        """The inventoried file URI mapped to its expected raw-byte SHA-256."""
        return dict(self.files)


@dataclass(frozen=True)
class MutationPlanToken:
    """Opaque server-issued mutation plan binding for freshness sealing."""

    plan_id: str
    edit_digest: str
    resources: MutationResourceInventory = dataclasses.field(default_factory=MutationResourceInventory)


@dataclass(frozen=True)
class DocumentTextEdit:
    """Ordered text replacements applied to one bound document revision."""

    uri: str
    version: int | None
    edits: tuple[ls_types.TextEdit, ...]


@dataclass(frozen=True)
class ResourceRename:
    """A file or folder move from one canonical URI to another."""

    old_uri: str
    new_uri: str
    overwrite: bool = False
    ignore_if_exists: bool = False


@dataclass(frozen=True)
class ResourceDelete:
    """Removal of one file or folder."""

    uri: str
    recursive: bool = False
    ignore_if_not_exists: bool = False


@dataclass(frozen=True)
class ResourceCreate:
    """Creation of one new file."""

    uri: str
    overwrite: bool = False
    ignore_if_exists: bool = False


MutationOperation = Union[DocumentTextEdit, ResourceRename, ResourceDelete, ResourceCreate]


@dataclass(frozen=True)
class WorkspaceEditPlan:
    """An ordered workspace edit for transactional application."""

    workspace_edit: ls_types.WorkspaceEdit
    expected_file_hashes: tuple[tuple[str, str], ...] | None = dataclasses.field(default=None, kw_only=True)


@dataclass(frozen=True, kw_only=True)
class CallHierarchyEdge:
    """Normalized LSP 3.17 call-hierarchy edge (outgoing callee or incoming caller)."""

    item: lsp_types.CallHierarchyItem
    from_ranges: tuple[lsp_types.Range, ...] = ()


@dataclass(frozen=True, kw_only=True)
class CodeActionItem:
    """Normalized LSP code action (quick-fix or refactoring) with stable selection id."""

    action_id: str
    title: str
    kind: str | None = None
    is_preferred: bool = False
    diagnostic_messages: tuple[str, ...] = ()
    workspace_edit: ls_types.WorkspaceEdit | None = None
    command_title: str | None = None
    command_id: str | None = None
    disabled_reason: str | None = None
    is_resolvable: bool = False
    requires_confirmation: bool = False
    confirmation_descriptions: tuple[str, ...] = ()
    raw_action_: dict[str, Any] | None = dataclasses.field(default=None, repr=False, compare=False)

    @property
    def is_applicable_edit(self) -> bool:
        """Whether this action can be applied cleanly via a client-side ``WorkspaceEdit``."""
        if self.disabled_reason is not None or self.command_id is not None or self.requires_confirmation:
            return False
        return self.workspace_edit is not None or self.is_resolvable


@dataclass(frozen=True)
class MutationPlan(WorkspaceEditPlan):
    """A server-issued workspace edit with a mandatory freshness token and one immutable decoding."""

    plan_token: MutationPlanToken
    operations: tuple[MutationOperation, ...] = ()
    summary: str | None = None


MutationDecision = Literal["partial", "unsupported", "rejected"]
ReferenceScan = Literal["not_run", "partial", "complete"]


@dataclass(frozen=True, kw_only=True)
class BlockingSite:
    """A confirmed non-declaration reference site admitted by the project."""

    relative_path: str
    range: NavigationRange
    role: ReferenceRole
    expression: str | None = None

    def __post_init__(self) -> None:
        if self.role not in NON_DECLARATION_REFERENCE_ROLES:
            raise ValueError(f"Blocking sites require a non-declaration role, got {self.role!r}.")
        requires_expression = self.role in ("string_dispatch", "run_script")
        if requires_expression:
            if not isinstance(self.expression, str) or not self.expression.strip():
                raise ValueError(f"Blocking site role {self.role!r} requires a non-blank expression.")
        elif self.expression is not None:
            raise ValueError(f"Blocking site role {self.role!r} forbids an expression.")


@dataclass(frozen=True, kw_only=True)
class MutationRefusal:
    """The decision and evidence for an operation that cannot proceed."""

    code: MutationDecision
    reason_code: str
    reason: str
    scan: ReferenceScan
    failed_files: tuple[str, ...] = ()
    skipped_files: tuple[str, ...] = ()
    unresolved_candidates: tuple[NavigationUnresolvedCandidate, ...] = ()
    blocking_sites: tuple[BlockingSite, ...] = ()
    dropped_diagnostics: tuple[DroppedNavigationDiagnostic, ...] = ()
    dropped_sites: tuple[DroppedLocationReason, ...] = ()

    def hidden_count(self, kind: Literal["failed_files", "skipped_files", "unresolved_candidates"]) -> int:
        """Count withheld diagnostics independently of the examples selected for display."""
        return sum(item.kind == kind for item in self.dropped_diagnostics)


RenameSiteConflictCause = Literal[
    "pre_r2026a_class_precedence",
    "shadows_bare_reference",
    "step1_variable_capture",
    "step2_exact_import_capture",
    "step2_import_hijack",
    "step3_nested_function_capture",
    "step4_local_function_capture",
    "step5_wildcard_import_capture",
    "step5_wildcard_reverse_capture",
    "step6_private_function_capture",
    "step7_object_function_capture",
    "step8_simulink_model_capture",
    "step9_current_folder_capture",
    "step10_builtin_capture",
    "step10_path_capture",
]

RenameDestinationConflictCause = Literal[
    "builtin_shadowing",
    "namespace_or_path_shadowing",
    "namespace_precedence_shadowing",
    "path_shadowing",
    "pre_r2026a_class_precedence",
    "simulink_model_shadowing",
]


@dataclass(frozen=True, kw_only=True)
class RenameSiteConflict:
    """A confirmed caller-site capture or reference conflict at an exact UTF-16 range."""

    relative_path: str
    cause: RenameSiteConflictCause
    range: NavigationRange
    message: str
    related_path: str | None = None
    kind: Literal["site_conflict"] = "site_conflict"

    def __post_init__(self) -> None:
        if self.kind != "site_conflict":
            raise ValueError(f"Rename site conflicts require kind 'site_conflict', got {self.kind!r}.")
        if self.cause not in get_args(RenameSiteConflictCause):
            raise ValueError(f"Rename site conflicts require a known cause, got {self.cause!r}.")
        if not isinstance(self.relative_path, str) or not self.relative_path.strip():
            raise ValueError("Rename site conflicts require a non-blank relative path.")
        if not isinstance(self.range, NavigationRange):
            raise ValueError("Rename site conflicts require a NavigationRange.")
        if not isinstance(self.message, str) or not self.message.strip():
            raise ValueError("Rename site conflicts require a non-blank message.")


@dataclass(frozen=True, kw_only=True)
class RenameDestinationConflict:
    """A confirmed destination conflict with a MATLAB built-in, model, namespace, or path entry."""

    relative_path: str
    cause: RenameDestinationConflictCause
    message: str
    related_path: str | None = None
    kind: Literal["destination_conflict"] = "destination_conflict"

    def __post_init__(self) -> None:
        if self.kind != "destination_conflict":
            raise ValueError(f"Rename destination conflicts require kind 'destination_conflict', got {self.kind!r}.")
        if self.cause not in get_args(RenameDestinationConflictCause):
            raise ValueError(f"Rename destination conflicts require a known cause, got {self.cause!r}.")
        if not isinstance(self.relative_path, str) or not self.relative_path.strip():
            raise ValueError("Rename destination conflicts require a non-blank relative path.")
        if not isinstance(self.message, str) or not self.message.strip():
            raise ValueError("Rename destination conflicts require a non-blank message.")


RenameResourceConflictCause = Literal["destination_exists", "filesystem_shadowing"]

RenameBindingKind = Literal[
    "variable",
    "explicit_import",
    "primary_function",
    "local_function",
    "nested_function",
    "class_name",
    "method",
    "property",
    "event",
    "enumeration_member",
]


@dataclass(frozen=True, kw_only=True)
class RenameResourceConflict:
    """A confirmed filesystem conflict at one resource, retaining every applicable cause."""

    relative_path: str
    causes: tuple[RenameResourceConflictCause, ...]
    message: str
    kind: Literal["resource_conflict"] = "resource_conflict"

    def __post_init__(self) -> None:
        if self.kind != "resource_conflict" or not self.relative_path.strip() or not self.message.strip():
            raise ValueError("Rename resource conflicts require kind 'resource_conflict' and non-blank path and message.")
        allowed = get_args(RenameResourceConflictCause)
        if (
            not isinstance(self.causes, tuple)
            or not self.causes
            or any(not isinstance(cause, str) or cause not in allowed for cause in self.causes)
            or len(set(self.causes)) != len(self.causes)
            or tuple(cause for cause in allowed if cause in self.causes) != self.causes
        ):
            raise ValueError(f"Rename resource conflicts require unique ordered causes, got {self.causes!r}.")


@dataclass(frozen=True, kw_only=True)
class RenameBindingConflict:
    """A confirmed conflict with a MATLAB variable, import, function declaration or class member."""

    relative_path: str
    binding_kind: RenameBindingKind
    range: NavigationRange
    message: str
    kind: Literal["binding_conflict"] = "binding_conflict"

    def __post_init__(self) -> None:
        if self.kind != "binding_conflict":
            raise ValueError(f"Rename binding conflicts require kind 'binding_conflict', got {self.kind!r}.")
        allowed = get_args(RenameBindingKind)
        if self.binding_kind not in allowed:
            raise ValueError(f"Rename binding conflicts require binding_kind in {allowed!r}, got {self.binding_kind!r}.")
        if not isinstance(self.relative_path, str) or not self.relative_path.strip():
            raise ValueError("Rename binding conflicts require a non-blank relative path.")
        if not isinstance(self.message, str) or not self.message.strip():
            raise ValueError("Rename binding conflicts require a non-blank message.")
        if not isinstance(self.range, NavigationRange):
            raise ValueError("Rename binding conflicts require a NavigationRange.")


@dataclass(frozen=True, kw_only=True)
class RenameRefusal(MutationRefusal):
    """A refused rename, including collisions known even with incomplete coverage."""

    collisions: tuple[RenameSiteConflict | RenameDestinationConflict | RenameResourceConflict | RenameBindingConflict, ...] = ()
    dropped_collisions: tuple[DroppedLocationReason, ...] = ()


@dataclass(frozen=True, kw_only=True)
class SafeDeleteRefusal(MutationRefusal):
    """A refused deletion, including references that would survive the deletion."""


@dataclass(frozen=True, kw_only=True)
class SealedPlan:
    """A plan whose identity and workspace evidence have been verified."""

    sealed_plan_id: str


@dataclass(frozen=True, kw_only=True)
class _MutationFailure:
    """Only admitted locations may be included in an explanation."""

    reason: str
    affected_paths: tuple[str, ...] = ()
    hidden: int = 0

    def describe(self) -> str:
        paths = f" Affected files: {', '.join(self.affected_paths)}" if self.affected_paths else ""
        hidden = f" hidden={self.hidden}" if self.hidden else ""
        return self.reason + paths + hidden


@dataclass(frozen=True, kw_only=True)
class StalePlan(_MutationFailure):
    """A failed freshness check that prevents a transaction from starting."""


@dataclass(frozen=True, kw_only=True)
class MutationSynced:
    """The index and path epochs after successful synchronization."""

    workspace_epoch: int
    path_epoch: int


@dataclass(frozen=True, kw_only=True)
class MutationSyncFailure(_MutationFailure):
    """A synchronization failure with admitted retry locations."""

    failed_uris: tuple[str, ...] = ()


@dataclasses.dataclass(frozen=True, kw_only=True)
class LSPFileBufferState:
    """
    Point-in-time state of an :class:`LSPFileBuffer` captured without triggering a disk refresh.
    """

    contents: str | None
    version: int
    read_file_stat: tuple[int, int] | None
    encoding: str


class LSPFileBuffer:
    """
    This class is used to store the contents of an open LSP file in memory.
    """

    def __init__(
        self,
        abs_path: Path,
        uri: str,
        encoding: str,
        version: int,
        language_id: str,
        ref_count: int,
        language_server: "SolidLanguageServer",
        open_in_ls: bool = True,
        *,
        is_workspace_activation_buffer: bool = False,
    ) -> None:
        self.abs_path = abs_path
        self.language_server = language_server
        self.uri = uri
        self._read_file_stat: tuple[int, int] | None = None
        self._read_file_stat_passed_to_ls: tuple[int, int] | None = None
        self._contents: str | None = None
        self.version = version
        self.language_id = language_id
        self.ref_count = ref_count
        self.encoding = encoding
        self._content_hash: str | None = None
        self._is_open_in_ls = False
        self._is_dirty_in_memory = False
        self._needs_ls_sync = False
        self._is_workspace_activation_buffer = is_workspace_activation_buffer
        if open_in_ls:
            self._open_in_ls()

    def _get_file_stat_signature(self) -> tuple[int, int]:
        """Return an O(1) disk freshness signature ``(st_mtime_ns, st_size)``."""
        stat = self.abs_path.stat()
        return (stat.st_mtime_ns, stat.st_size)

    def _open_in_ls(self) -> None:
        """
        Open the file in the language server if it is not already open.
        If it is already open, make sure the language server has the latest contents of the file.
        """
        if not self.language_server.can_open_in_ls(self):
            return
        if not self._is_open_in_ls:
            current_contents = self.contents
            read_stat = self._read_file_stat
            self.language_server.server.notify.did_open_text_document(
                {  # ty: ignore[invalid-argument-type]  # dict built from LSPConstants keys; shape matches the TypedDict
                    LSPConstants.TEXT_DOCUMENT: {
                        LSPConstants.URI: self.uri,
                        LSPConstants.LANGUAGE_ID: self.language_id,
                        LSPConstants.VERSION: self.version,
                        LSPConstants.TEXT: current_contents,
                    }
                }
            )
            self._is_open_in_ls = True
            self._needs_ls_sync = False
            if not self._is_dirty_in_memory:
                self._read_file_stat_passed_to_ls = read_stat
        else:
            # file already open: check if contents have changed and notify if so
            current_contents = self.contents
            read_stat = self._read_file_stat
            if self._needs_ls_sync or (not self._is_dirty_in_memory and read_stat != self._read_file_stat_passed_to_ls):
                # A VersionedTextDocumentIdentifier's version must increase after each change,
                # like the range-based didChange notifications sent for edits do. Reusing the
                # previous number makes diagnostics/resolve data for the old and the new text
                # indistinguishable to servers that key on it (rust-analyzer, pyright).
                next_version = self.version + 1
                self.language_server.server.notify.did_change_text_document(
                    {  # ty: ignore[invalid-argument-type]  # dict built from LSPConstants keys; shape matches the TypedDict
                        LSPConstants.TEXT_DOCUMENT: {
                            LSPConstants.URI: self.uri,
                            LSPConstants.VERSION: next_version,
                        },
                        LSPConstants.CONTENT_CHANGES: [
                            {
                                LSPConstants.TEXT: current_contents,
                            }
                        ],
                    }
                )
                self.version = next_version
                self._needs_ls_sync = False
                if not self._is_dirty_in_memory:
                    self._read_file_stat_passed_to_ls = read_stat

    def close(self) -> None:
        if self._is_open_in_ls:
            self._is_open_in_ls = False
            self.language_server.server.notify.did_close_text_document(
                {  # ty: ignore[invalid-argument-type]  # dict built from LSPConstants keys; shape matches the TypedDict
                    LSPConstants.TEXT_DOCUMENT: {
                        LSPConstants.URI: self.uri,
                    }
                }
            )

    @property
    def is_open_in_ls(self) -> bool:
        """Whether this buffer is currently opened in the language server."""
        return self._is_open_in_ls

    def ensure_open_in_ls(self) -> None:
        """
        Ensure that the file is opened in the language server (or, if it is already open,
        that the language server is made aware of the file's updated contents in case it
        has changed on disk).
        """
        self._open_in_ls()

    def _invalidate_cached_data(self, file_stat: tuple[int, int] | None = None) -> None:
        """
        Invalidates cached data (file contents, hash) if the file's ``(st_mtime_ns, st_size)``
        signature changed since it was last read (including reverted mtimes and same-mtime size
        changes; equal-mtime, equal-size edits are outside O(1)-stat freshness detection).
        Unsaved in-memory edits are preserved until explicitly saved or reloaded.

        :param file_stat: the current ``(st_mtime_ns, st_size)`` signature if already read
        """
        if self._is_dirty_in_memory:
            return
        if self._read_file_stat is not None:
            if file_stat is None:
                file_stat = self._get_file_stat_signature()
            if file_stat != self._read_file_stat:
                self._contents = None
                self._content_hash = None

    @property
    def contents(self) -> str:
        if self._is_dirty_in_memory and self._contents is not None:
            return self._contents
        file_stat = self._get_file_stat_signature()
        self._invalidate_cached_data(file_stat)
        if self._contents is None:
            self._read_file_stat = file_stat
            self._contents = FileUtils.read_file(str(self.abs_path), self.encoding)
            self._content_hash = None
        return self._contents

    @contents.setter
    def contents(self, new_contents: str) -> None:
        """
        Sets new contents for the file buffer (in-memory change only).
        Persistence of the change to disk must be handled separately.

        :param new_contents: the new contents to set
        """
        self._contents = new_contents
        self._content_hash = None
        self._is_dirty_in_memory = True
        self._needs_ls_sync = True

    def apply_in_memory_change(self, new_contents: str, *, synced_version: int | None = None) -> None:
        """Record an in-memory edit and its optional synchronized LSP document version."""
        self._contents = new_contents
        self._content_hash = None
        self._is_dirty_in_memory = True
        if synced_version is not None:
            self.version = synced_version
            self._needs_ls_sync = False
        else:
            self._needs_ls_sync = True

    def mark_saved_to_disk(self) -> None:
        """Mark the current in-memory buffer contents as persisted to disk and refresh stat tracking."""
        contents_changed = False
        if self._contents is not None and ("\r\n" in self._contents or "\r" in self._contents):
            normalized = self._contents.replace("\r\n", "\n").replace("\r", "\n")
            if normalized != self._contents:
                self._contents = normalized
                self._content_hash = None
                contents_changed = True
        self._is_dirty_in_memory = False
        try:
            saved_stat = self._get_file_stat_signature()
        except OSError:
            saved_stat = None
        self._read_file_stat = saved_stat
        if self._is_open_in_ls:
            if contents_changed:
                self._needs_ls_sync = True
                self._read_file_stat_passed_to_ls = None
                self._open_in_ls()
            elif not self._needs_ls_sync:
                self._read_file_stat_passed_to_ls = saved_stat

    def reload_from_disk(self) -> None:
        """Discard unsaved in-memory edits, reload from disk, and resync the language server if open."""
        self._is_dirty_in_memory = False
        self._contents = None
        self._content_hash = None
        self._read_file_stat = None
        if self._is_open_in_ls:
            self._needs_ls_sync = True
            self._open_in_ls()
        else:
            _ = self.contents

    @property
    def content_hash(self) -> str:
        self._invalidate_cached_data()
        if self._content_hash is None:
            try:
                encoded = self.contents.encode(self.encoding)
            except UnicodeEncodeError:
                encoded = self.contents.encode("utf-8", errors="surrogatepass")
            self._content_hash = hashlib.md5(encoded).hexdigest()
        return self._content_hash

    def split_lines(self) -> list[str]:
        """Splits the contents of the file into lines."""
        return self.contents.split("\n")

    def capture_state(self) -> LSPFileBufferState:
        """
        Captures the buffer's cached contents, version, saved disk-read signature, and encoding
        without refreshing from disk.
        """
        return LSPFileBufferState(
            contents=self._contents,
            version=self.version,
            read_file_stat=self._read_file_stat,
            encoding=self.encoding,
        )


class SymbolBodyFactory:
    """
    A factory for the creation of SymbolBody instances from symbols dictionaries.
    Instances created from the same factory instance are memory-efficient, as they share
    the same lines buffer.
    """

    def __init__(self, file_buffer: LSPFileBuffer):
        self._lines = file_buffer.split_lines()

    def create_symbol_body(self, symbol: UnifiedSymbolInformation) -> SymbolBody:
        existing_body = symbol.get("body", None)
        if existing_body and isinstance(existing_body, SymbolBody):
            return existing_body
        return SymbolBody.from_symbol(self._lines, symbol)


class DocumentSymbols:
    # IMPORTANT: Instances of this class are persisted in the high-level document symbol cache

    def __init__(self, root_symbols: list[ls_types.UnifiedSymbolInformation]):
        self.root_symbols = root_symbols
        self._all_symbols: list[ls_types.UnifiedSymbolInformation] | None = None

    def __getstate__(self) -> dict:
        return getstate(DocumentSymbols, self, transient_properties=["_all_symbols"])

    def iter_symbols(self) -> Iterator[ls_types.UnifiedSymbolInformation]:
        """
        Iterate over all symbols in the document symbol tree.
        Yields symbols in a depth-first manner.
        """
        if self._all_symbols is not None:
            yield from self._all_symbols
            return

        def traverse(s: ls_types.UnifiedSymbolInformation) -> Iterator[ls_types.UnifiedSymbolInformation]:
            yield s
            for child in s.get("children", []):
                yield from traverse(child)

        for root_symbol in self.root_symbols:
            yield from traverse(root_symbol)

    def get_all_symbols_and_roots(self) -> tuple[list[ls_types.UnifiedSymbolInformation], list[ls_types.UnifiedSymbolInformation]]:
        """
        This function returns all symbols in the document as a flat list and the root symbols.
        It exists to facilitate migration from previous versions, where this was the return interface of
        the LS method that obtained document symbols.

        :return: A tuple containing a list of all symbols in the document and a list of root symbols.
        """
        if self._all_symbols is None:
            self._all_symbols = list(self.iter_symbols())
        return self._all_symbols, self.root_symbols


class SolidLanguageServer(ABC):
    """
    High-level abstraction for language server interaction, which wraps the underlying low-level LSP interface
    """

    CACHE_FOLDER_NAME = "cache"
    RAW_DOCUMENT_SYMBOLS_CACHE_VERSION = 2
    """
    global version identifier for raw symbol caches; an LS-specific version is defined separately and combined with this.
    This should be incremented whenever there is a change in the way raw document symbols are stored.
    If the result of a language server changes in a way that affects the raw document symbols,
    the LS-specific version should be incremented instead.
    """
    RAW_DOCUMENT_SYMBOL_CACHE_FILENAME = "raw_document_symbols.pkl"
    DOCUMENT_SYMBOL_CACHE_VERSION = 6
    """
    defines the version of the high-level document symbol format.
    This should be incremented whenever there is a change in the way document symbols are stored.
    For changes that affect the symbols of a particular language server implementation (subclass),
    change :meth:`_document_symbols_cache_fingerprint` instead.
    """
    DOCUMENT_SYMBOL_CACHE_FILENAME = "document_symbols.pkl"

    _REQUIRED_SERVER_CAPABILITIES: ClassVar[tuple[str, ...]] = ()
    """
    names of the capabilities (attributes of the LSP type ServerCapabilities) without which the server cannot be used
    """
    _EXPECTED_SERVER_CAPABILITIES: ClassVar[tuple[str, ...]] = ()
    """
    names of further capabilities whose absence is worth a warning but does not prevent the server from being used
    """

    # Directories that should always be ignored regardless of language:
    # VCS internals, virtual environments, caches, and serena's own data.
    _ALWAYS_IGNORED_DIRS = frozenset(
        {
            ".git",
            ".svn",
            ".hg",
            ".bzr",  # VCS
            ".venv",
            ".env",  # virtual environments
            ".cache",
            ".mypy_cache",
            ".pytest_cache",
            ".ruff_cache",  # caches
            ".tox",
            ".nox",  # test runners
            ".idea",  # IDE internals
            ".serena",  # serena's own data
            ".vscode",  # Doesn't contain symbols
        }
    )
    _IGNORED_DIRNAMES: ClassVar[Collection[str]] = ()
    """
    names of further directories which contain no relevant source files in projects of the respective language,
    e.g. dependencies and build artifacts
    """

    _SYMBOL_CACHE_TYPES = [DocumentSymbols, SymbolBody, SymbolKind]
    """
    data types used in document symbol caches 
    """
    _LS_SPECIFIC_SETTINGS_TYPES = [SingleQuotedScalarString, DoubleQuotedScalarString]
    """
    types that may appear in LS-specific settings read from YAML files and which therefore
    may appear in persisted cache keys.
    """
    _cache_loader = SafePickleLoader(allowed_classes=[*_SYMBOL_CACHE_TYPES, *_LS_SPECIFIC_SETTINGS_TYPES])

    @staticmethod
    def _matches_dirname(dirname: str, names: Collection[str]) -> bool:
        """Match a directory name against ``names``, case-insensitively on Windows."""
        if os.name == "nt":
            lowered = dirname.lower()
            return any(lowered == candidate.lower() for candidate in names)
        return dirname in names

    def is_ignored_dirname(self, dirname: str) -> bool:
        """
        Determines whether directories with the given name are always ignored, regardless of where they are located.

        The default implementation considers the names declared in `_IGNORED_DIRNAMES` in addition to those which are
        irrelevant in every project. Overriding is appropriate only if the names cannot be enumerated or depend on the project.

        :param dirname: the name of the directory (without its path)
        :return: whether to ignore the directory
        """
        return self._matches_dirname(dirname, self._ALWAYS_IGNORED_DIRS) or self._matches_dirname(dirname, self._IGNORED_DIRNAMES)

    @staticmethod
    def _determine_log_level(line: str) -> int:
        """
        Classify a stderr line from the language server to determine appropriate logging level.

        Language servers may emit informational messages to stderr that contain words like "error"
        but are not actual errors. Subclasses can override this method to filter out known
        false-positive patterns specific to their language server.

        :param line: The stderr line to classify
        :return: A logging level (logging.DEBUG, logging.INFO, logging.WARNING, or logging.ERROR)
        """
        line_lower = line.lower()

        # Default classification: treat lines with "error" or "exception" as ERROR level
        if "error" in line_lower or "exception" in line_lower or line.startswith("E["):
            return logging.ERROR
        else:
            return logging.INFO

    @classmethod
    def supports_implementation_request(cls) -> bool:
        """
        Return whether this language server supports ``textDocument/implementation``.
        """
        return False

    @classmethod
    def supports_type_hierarchy_request(cls) -> bool:
        """
        Return whether this language server advertises LSP type hierarchy support.
        """
        return False

    def supports_type_hierarchy_request_for_server(self) -> bool:
        """
        Return whether this running language server instance supports type hierarchy requests.

        Defaults to :meth:`supports_type_hierarchy_request`; language servers that gate
        type hierarchy dynamically on session settings should override this method.
        """
        return self.supports_type_hierarchy_request()

    def _is_type_hierarchy_enabled_for_session(self) -> bool:
        """
        Opt-out gate for ``textDocument/prepareTypeHierarchy`` requests on the running session.

        Defaults to ``True`` so servers whose type-hierarchy support is probed via LSP
        (handling ``MethodNotFound`` gracefully) are not short-circuited; servers with an
        explicit session disable flag (such as MATLAB ``index_workspace=False``) override this.
        """
        return True

    def supports_class_implementation_request(self) -> bool:
        """
        Return whether this server natively answers ``textDocument/implementation`` for
        classes/interfaces so empty results do not need a redundant type-hierarchy fallback.
        """
        return False

    def supports_implementation_request_for_server(self) -> bool:
        """
        Return whether this running language server instance supports implementation requests.

        Defaults to :meth:`supports_implementation_request`; language servers that negotiate
        implementation support dynamically at runtime should override this method.
        """
        return self.supports_implementation_request()

    def get_unsupported_implementation_reason(self) -> str:
        """
        Return a human-readable explanation when :meth:`supports_implementation_request_for_server` is ``False``.
        """
        return f"{type(self).__name__} does not support textDocument/implementation requests."

    def get_unsupported_type_hierarchy_reason(self) -> str:
        """
        Return a human-readable explanation for type hierarchy requests which the running session cannot answer.
        """
        return f"{type(self).__name__} does not support textDocument/prepareTypeHierarchy requests."

    @classmethod
    def ls_resources_dir(cls, solidlsp_settings: SolidLSPSettings, mkdir: bool = True) -> str:
        """
        Returns the directory where the language server resources are downloaded.
        This is used to store language server binaries, configuration files, etc.
        """
        result = os.path.join(solidlsp_settings.ls_resources_dir, cls.__name__)

        # Migration of previously downloaded LS resources that were downloaded to a subdir of solidlsp instead of to the user's home
        pre_migration_ls_resources_dir = os.path.join(os.path.dirname(__file__), "language_servers", "static", cls.__name__)
        if os.path.exists(pre_migration_ls_resources_dir):
            if os.path.exists(result):
                # if the directory already exists, remove the obsolete pre-migration resources
                shutil.rmtree(pre_migration_ls_resources_dir, ignore_errors=True)
            else:
                # move old resources to the new location
                shutil.move(pre_migration_ls_resources_dir, result)
        if mkdir:
            os.makedirs(result, exist_ok=True)
        return result

    @classmethod
    def create(
        cls,
        config: LanguageServerConfig,
        repository_root_path: str,
        timeout: float | None = DEFAULT_LS_REQUEST_TIMEOUT,
        solidlsp_settings: SolidLSPSettings | None = None,
    ) -> "SolidLanguageServer":
        """
        Creates a language specific LanguageServer instance based on the given configuration, and appropriate settings for the programming language.

        If language is Java, then ensure that jdk-17.0.6 or higher is installed, `java` is in PATH, and JAVA_HOME is set to the installation directory.
        If language is JS/TS, then ensure that node (v18.16.0 or higher) is installed and in PATH.

        :param repository_root_path: The root path of the repository.
        :param config: language server configuration.
        :param logger: The logger to use.
        :param timeout: the timeout, in seconds, for requests to the language server; if None, use no timeout
        :param solidlsp_settings: additional settings
        :return LanguageServer: A language specific LanguageServer instance.
        """
        ls: SolidLanguageServer
        if solidlsp_settings is None:
            solidlsp_settings = SolidLSPSettings()

        # Ensure repository_root_path is absolute to avoid issues with file URIs
        repository_root_path = os.path.abspath(repository_root_path)

        ls_class = config.ls_id.get_ls_class()
        # All language server implementations are required to use the same signature of the constructor
        # (which differs from the signature of the base class constructor).
        ls = ls_class(config, repository_root_path, solidlsp_settings)
        ls.set_request_timeout(timeout)
        return ls

    def __init__(
        self,
        config: LanguageServerConfig,
        repository_root_path: str,
        process_launch_info: ProcessLaunchInfo | None,
        language_id: str,
        solidlsp_settings: SolidLSPSettings,
        cache_version_raw_document_symbols: Hashable = 1,
    ):
        """
        Initializes a LanguageServer instance.

        Do not instantiate this class directly. Use `LanguageServer.create` method instead.

        :param config: the language server's configuration.
        :param repository_root_path: the root path of the repository.
        :param process_launch_info: (DEPRECATED: pass None and implement _create_dependency_provider instead)
            the command used to start the actual language server.
            The command must pass appropriate flags to the binary, so that it runs in the stdio mode,
            as opposed to HTTP, TCP modes supported by some language servers.
        :param language_id: The language identifier which will be passed to the language server in the `textDocument/didOpen`
            notification by default.
            If the language server uses multiple language identifiers, it must override the method `get_language_id_for_file`
            to provide the appropriate identifier for each type of file.
        :param solidlsp_settings: the global SolidLSP settings
        :param cache_version_raw_document_symbols: the version, for caching, of the raw document symbols coming
            from this specific language server. This should be incremented by subclasses calling this constructor
            whenever the format of the raw document symbols changes (typically because the language server
            improves/fixes its output).
        """
        self.config = config
        self._solidlsp_settings = solidlsp_settings
        ls_id = config.ls_id
        self._custom_settings = solidlsp_settings.get_ls_specific_settings(ls_id)
        """
        the (user-provided) language server-specific settings
        """
        self._ls_resources_dir = self.ls_resources_dir(solidlsp_settings)
        log.debug(f"Custom config (LS-specific settings) for {ls_id}: {self._custom_settings}")
        self._encoding = config.encoding
        self.repository_root_path: str = repository_root_path
        self._ls_specific_raw_document_symbols_cache_version = cache_version_raw_document_symbols

        log.debug(
            f"Creating language server instance for {repository_root_path=} with {language_id=} and process launch info: {process_launch_info}"
        )

        self.language_id = language_id
        """
        default language identifier to be passed to the language server in `textDocument/didOpen` notifications.
        """
        self.open_file_buffers: dict[str, LSPFileBuffer] = {}
        # Strict lock acquisition order: transaction_lock -> LanguageServerFileChangeNotifier._poll_lock -> buffer_reservation_lock
        self._transaction_lock = threading.RLock()
        self._buffer_reservation_lock = threading.Lock()
        self._reserved_paths: dict[str, set[str]] = {}
        self._reserved_prefixes: dict[str, set[str]] = {}
        self.ls_id = ls_id
        """
        identifies the language server (not to be confused with the language_id passed to the language server)
        """
        # keep an isolated copy of the language's source filename matcher so per-project
        # `file_filter` extensions cannot leak across or reset concurrent projects
        self._source_fn_matcher = self.ls_id.get_source_fn_matcher().copy()
        self._published_diagnostics: dict[str, list[ls_types.Diagnostic]] = {}
        self._raw_published_diagnostics: dict[str, list[dict[str, Any]]] = {}
        self._published_diagnostics_generation_by_uri: dict[str, int] = {}
        self._published_diagnostics_generation = 0
        self._published_diagnostics_condition = threading.Condition()

        # initialise symbol caches (refuse symlinked cache paths in untrusted projects)
        project_data_path = Path(self._solidlsp_settings.project_data_path)
        self.cache_dir = project_data_path / self.CACHE_FOLDER_NAME / self.ls_id.get_key()
        persist_caches = self._is_cache_dir_safe_for_disk(project_data_path, self.cache_dir)
        if persist_caches:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
        else:
            log.warning(
                "Disabling disk persistence for symbol caches at %s because cache path contains a symlink/junction in an untrusted project",
                self.cache_dir,
            )
        self._raw_document_symbols_cache: RelativePathCache[list[DocumentSymbol] | list[SymbolInformation] | None] = RelativePathCache(
            self.cache_dir / self.RAW_DOCUMENT_SYMBOL_CACHE_FILENAME,
            "raw document symbol cache",
            self._raw_document_symbols_cache_version(),
            loader=self._cache_loader,
            root_path=self.repository_root_path,
            persist_to_disk=persist_caches,
        )
        self._document_symbols_cache: RelativePathCache[DocumentSymbols] = RelativePathCache(
            self.cache_dir / self.DOCUMENT_SYMBOL_CACHE_FILENAME,
            "document symbol cache",
            self._document_symbols_cache_version(),
            loader=self._cache_loader,
            root_path=self.repository_root_path,
            persist_to_disk=persist_caches,
        )

        self.server_started = False
        if config.trace_lsp_communication:

            def logging_fn(source: str, target: str, msg: StringDict | str) -> None:
                log.debug(f"LSP: {source} -> {target}: {msg!s}")

        else:
            logging_fn = None

        # create the low-level server interface, potentially installing dependencies and launching a subprocess
        self._process_launch_info: ProcessLaunchInfo | None = process_launch_info
        self._dependency_provider: LanguageServerDependencyProvider | None = None
        self.server = self._create_language_server_interface(logging_fn)
        """
        the low-level language server interface
        """
        self.server.on_any_notification(self._observe_server_notification)
        self._lsp_workspace_folders: Sequence[WorkspaceFolder] | None = None
        """the workspace folders which were passed to the language server"""
        self._progress = WorkDoneProgressTracker(self.server, type(self).__name__)
        """the work, such as indexing, which the language server reports"""
        self._register_default_message_handlers()

        # create a pathspec matcher from the given patterns
        self._ignore_spec = pathspec.PathSpec.from_lines(pathspec.patterns.GitWildMatchPattern, config.ignored_paths)

        self._has_waited_for_cross_file_references = False

        self._abs_workspace_folders_indexed = self.config.get_absolute_workspace_folders(self.repository_root_path)
        self._abs_workspace_folders_additional = self.config.get_absolute_additional_workspace_folders(self.repository_root_path)
        """
        additional workspace folders, which are passed to the language server in the initialization request
        but which are not indexed by SolidLSP, i.e. not traversed for full symbol tree
        """
        self._abs_workspace_folders_all = self._abs_workspace_folders_indexed + self._abs_workspace_folders_additional

    @property
    def custom_settings(self) -> SolidLSPSettings.CustomLSSettings:
        """
        The (user-provided) language server-specific settings.
        """
        return self._custom_settings

    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        """
        Creates the dependency provider for this language server.

        Subclasses should override this method to provide their specific dependency provider.
        This method is only called if process_launch_info is not passed to __init__.
        """
        raise NotImplementedError(
            f"{self.__class__.__name__} must implement _create_dependency_provider() or pass process_launch_info to __init__()"
        )

    def _get_dependency_provider(self) -> LanguageServerDependencyProvider:
        if self._dependency_provider is None:
            self._dependency_provider = self._create_dependency_provider()
        return self._dependency_provider

    def install_dependencies(self) -> None:
        """
        Installs the runtime dependencies whose installation is deferred until the language server is launched.

        The remaining dependencies are installed upon instantiation of the language server.
        Language servers created with a fixed launch command have no dependency provider and thus nothing to install here.
        """
        if self._dependency_provider is not None:
            self._dependency_provider.install_dependencies()

    def _create_process_launch_info(self) -> ProcessLaunchInfo:
        dependency_provider = self._get_dependency_provider()
        cmd = dependency_provider.create_launch_command()
        env = dependency_provider.create_launch_command_env()
        return ProcessLaunchInfo(cmd=cmd, cwd=self.repository_root_path, env=env)

    def _get_process_launch_info(self) -> ProcessLaunchInfo:
        if self._process_launch_info is None:
            self._process_launch_info = self._create_process_launch_info()
        return self._process_launch_info

    def _create_language_server_interface(self, logging_fn: Callable[[str, str, StringDict | str], None] | None) -> LanguageServerInterface:
        """
        Creates the low-level language server interface for LSP communication.

        The interface is created but not started.

        The default implementation creates a StdioLanguageServer, but subclasses can override this method to create a different type
        of interface if needed.

        :param logging_fn: the trace logging function
        :return: the interface
        """
        language_id = self.language_id
        process_launch_info = self._get_process_launch_info()
        log.debug(f"Creating language server instance with {language_id=} and {process_launch_info}")
        return StdioLanguageServer(
            process_launch_info,
            ls_id=self.ls_id,
            determine_log_level=self._determine_log_level,
            logger=logging_fn,
            start_independent_lsp_process=self.config.start_independent_lsp_process,
        )

    # --- diagnostics-related functions ---

    def _observe_server_notification(self, method: str, params: Any) -> None:
        """
        Observe notifications sent by the language server.

        This is used for generic cross-language bookkeeping that must work independently of
        language-specific notification handlers.
        """
        if method == "textDocument/publishDiagnostics":
            self._store_published_diagnostics(params)

    def _store_published_diagnostics(self, params: Any) -> None:
        """
        Store diagnostics received through ``textDocument/publishDiagnostics``.
        """
        if not isinstance(params, dict):
            return

        uri = params.get("uri")
        diagnostics = params.get("diagnostics")
        if not isinstance(uri, str) or not isinstance(diagnostics, list):
            return

        normalized_diagnostics: list[ls_types.Diagnostic] = []
        raw_diagnostics: list[dict[str, Any]] = []
        for diagnostic in diagnostics:
            if not isinstance(diagnostic, dict):
                continue
            if "message" not in diagnostic or "range" not in diagnostic:
                continue
            raw_diagnostics.append(dict(diagnostic))

            normalized_diagnostic: ls_types.Diagnostic = {
                "uri": uri,
                "message": diagnostic["message"],
                "range": diagnostic["range"],
            }
            severity = diagnostic.get("severity")
            if isinstance(severity, int) and not isinstance(severity, bool):
                try:
                    normalized_diagnostic["severity"] = ls_types.DiagnosticSeverity(severity)
                except ValueError:
                    pass

            code = diagnostic.get("code")
            if isinstance(code, int | str) and not isinstance(code, bool):
                normalized_diagnostic["code"] = code

            if "source" in diagnostic:
                normalized_diagnostic["source"] = diagnostic["source"]
            normalized_diagnostics.append(ls_types.Diagnostic(**normalized_diagnostic))

        # canonicalize the key so lookups using URIs produced by pathlib.Path.as_uri() match
        # what servers publish (e.g. file:///c%3A/... or file:///c:/... vs. file:///C:/...)
        key = self._canonicalize_published_diagnostics_uri(uri)

        with self._published_diagnostics_condition:
            self._published_diagnostics_generation += 1
            self._published_diagnostics[key] = normalized_diagnostics
            raw_store = getattr(self, "_raw_published_diagnostics", None)
            if raw_store is None:
                raw_store = {}
                self._raw_published_diagnostics = raw_store
            raw_store[key] = raw_diagnostics
            self._published_diagnostics_generation_by_uri[key] = self._published_diagnostics_generation
            self._published_diagnostics_condition.notify_all()

    @staticmethod
    def _canonicalize_published_diagnostics_uri(uri: str) -> str:
        """
        Canonicalizes a ``file://`` URI so that diagnostics published by language servers
        and lookups based on ``pathlib.Path.as_uri()`` agree on the same key regardless of
        drive-letter casing, Windows path casing, ``localhost`` host spelling, or percent-encoding.
        """
        if not uri.startswith("file://"):
            return uri
        try:
            local_path = PathUtils.uri_to_path(uri)
            norm_path = os.path.normcase(os.path.normpath(local_path))
            if os.name == "nt" and len(norm_path) >= 2 and norm_path[0].isalpha() and norm_path[1] == ":":
                norm_path = norm_path[0].upper() + norm_path[1:]
            return pathlib.Path(norm_path).as_uri()
        except Exception:
            return uri

    def _clear_published_diagnostics_for_uri(self, uri: str) -> None:
        """Invalidate cached published diagnostics for ``uri`` after a document mutation."""
        diag_cond = getattr(self, "_published_diagnostics_condition", None)
        if diag_cond is None:
            return
        key = self._canonicalize_published_diagnostics_uri(uri)
        with diag_cond:
            self._published_diagnostics.pop(key, None)
            raw_store = getattr(self, "_raw_published_diagnostics", None)
            if raw_store is not None:
                raw_store.pop(key, None)
            self._published_diagnostics_generation_by_uri.pop(key, None)

    def _get_published_diagnostics_generation(self, uri: str) -> int:
        key = self._canonicalize_published_diagnostics_uri(uri)
        with self._published_diagnostics_condition:
            return self._published_diagnostics_generation_by_uri.get(key, -1)

    def _wait_for_published_diagnostics_with_generation(
        self,
        uri: str,
        after_generation: int,
        timeout: float,
    ) -> tuple[list[ls_types.Diagnostic], int] | None:
        key = self._canonicalize_published_diagnostics_uri(uri)
        deadline = perf_counter() + timeout
        with self._published_diagnostics_condition:
            while True:
                current_generation = self._published_diagnostics_generation_by_uri.get(key, -1)
                if current_generation > after_generation:
                    return list(self._published_diagnostics.get(key, [])), current_generation

                remaining_timeout = deadline - perf_counter()
                if remaining_timeout <= 0:
                    return None
                self._published_diagnostics_condition.wait(timeout=remaining_timeout)

    def _wait_for_published_diagnostics(
        self,
        uri: str,
        after_generation: int,
        timeout: float,
    ) -> list[ls_types.Diagnostic] | None:
        waited = self._wait_for_published_diagnostics_with_generation(uri, after_generation, timeout)
        return None if waited is None else waited[0]

    def _get_cached_published_diagnostics(self, uri: str) -> list[ls_types.Diagnostic] | None:
        key = self._canonicalize_published_diagnostics_uri(uri)
        with self._published_diagnostics_condition:
            diagnostics = self._published_diagnostics.get(key)
            if diagnostics is None:
                return None
            return list(diagnostics)

    @staticmethod
    def _diagnostic_matches_range(diagnostic: ls_types.Diagnostic, start_line: int, end_line: int) -> bool:
        diagnostic_start_line = diagnostic["range"]["start"]["line"]
        diagnostic_end_line = diagnostic["range"]["end"]["line"]

        # normalize inverted ranges: some servers (e.g. Julia's JuliaSyntax.jl for unterminated
        # expressions) emit diagnostics whose end position lies before the start position.
        # treat such ranges as a single span covering both lines.
        lo = min(diagnostic_start_line, diagnostic_end_line)
        hi = max(diagnostic_start_line, diagnostic_end_line)

        # when end_line < 0 the caller imposes no upper bound; only enforce the lower bound.
        if end_line < 0:
            return hi >= start_line
        return lo <= end_line and hi >= start_line

    @staticmethod
    def _diagnostic_matches_min_severity(diagnostic: ls_types.Diagnostic, min_severity: int) -> bool:
        severity = diagnostic.get("severity")
        if severity is None:
            return True
        return int(severity) <= min_severity

    @classmethod
    def _filter_diagnostics(
        cls,
        diagnostics: list[ls_types.Diagnostic],
        start_line: int,
        end_line: int,
        min_severity: int,
    ) -> list[ls_types.Diagnostic]:
        return [
            diagnostic
            for diagnostic in diagnostics
            if cls._diagnostic_matches_range(diagnostic, start_line, end_line)
            and cls._diagnostic_matches_min_severity(diagnostic, min_severity)
        ]

    def _validate_text_document_diagnostics_request(
        self,
        relative_file_path: str,
        start_line: int,
        end_line: int,
        min_severity: int,
    ) -> str:
        if not self.server_started:
            log.error("request_text_document_diagnostics called before Language Server started")
            raise SolidLSPException("Language Server not started")
        if start_line < 0:
            raise ValueError(f"start_line must be non-negative, got {start_line}")
        if end_line != -1 and end_line < start_line:
            raise ValueError(f"end_line must be -1 or >= start_line, got {end_line} < {start_line}")
        if min_severity not in {1, 2, 3, 4}:
            raise ValueError(f"min_severity must be one of 1, 2, 3, 4, got {min_severity}")
        return self._resolve_file_uri(relative_file_path)

    def get_published_diagnostics_generation(self, relative_file_path: str) -> int:
        """
        Get the generation number for the latest published diagnostics of a file.

        :param relative_file_path: The relative path of the file.
        :return: the generation number, or ``-1`` if none were published yet.
        """
        uri = self._get_published_diagnostics_uri(self._resolve_file_uri(relative_file_path))
        return self._get_published_diagnostics_generation(uri)

    def get_cached_published_text_document_diagnostics(
        self,
        relative_file_path: str,
        start_line: int = 0,
        end_line: int = -1,
        min_severity: int = 4,
    ) -> list[ls_types.Diagnostic] | None:
        """
        Get cached diagnostics received through ``textDocument/publishDiagnostics``.

        :param relative_file_path: The relative path of the file to retrieve diagnostics for.
        :param start_line: the first 0-based line to include in the result.
        :param end_line: the last 0-based line to include in the result. ``-1`` means no upper bound.
        :param min_severity: minimum LSP severity to include, where 1=Error, 2=Warning, 3=Information, 4=Hint.
            Diagnostics with lower-or-equal numeric severity are returned.
        :return: the cached diagnostics, or ``None`` if no diagnostics were published yet.
        """
        uri = self._validate_text_document_diagnostics_request(relative_file_path, start_line, end_line, min_severity)
        published_uri = self._get_published_diagnostics_uri(uri)
        diagnostics = self._get_cached_published_diagnostics(published_uri)
        if diagnostics is None:
            return None
        return self._filter_diagnostics(diagnostics, start_line, end_line, min_severity)

    def request_published_text_document_diagnostics(
        self,
        relative_file_path: str,
        after_generation: int = -1,
        timeout: float = 2.5,
        start_line: int = 0,
        end_line: int = -1,
        min_severity: int = 4,
        allow_cached: bool = True,
    ) -> list[ls_types.Diagnostic] | None:
        """
        Wait for diagnostics received through ``textDocument/publishDiagnostics`` and return them.

        :param relative_file_path: The relative path of the file to retrieve diagnostics for.
        :param after_generation: only return diagnostics published after this generation. ``-1`` accepts the next publication.
        :param timeout: the maximum time to wait for a newer publication.
        :param start_line: the first 0-based line to include in the result.
        :param end_line: the last 0-based line to include in the result. ``-1`` means no upper bound.
        :param min_severity: minimum LSP severity to include, where 1=Error, 2=Warning, 3=Information, 4=Hint.
            Diagnostics with lower-or-equal numeric severity are returned.
        :param allow_cached: whether to fall back to the current cached diagnostics if no newer publication arrives in time.
        :return: the published diagnostics, or ``None`` if no diagnostics are available.
        """
        uri = self._validate_text_document_diagnostics_request(relative_file_path, start_line, end_line, min_severity)
        published_uri = self._get_published_diagnostics_uri(uri)
        diagnostics: list[ls_types.Diagnostic] | None = None

        # keeping the document open
        with self.open_file(relative_file_path):
            diagnostics = self._wait_for_relevant_published_diagnostics(
                uri=published_uri,
                after_generation=after_generation,
                timeout=timeout,
                allow_cached=allow_cached,
            )

        if diagnostics is None:
            return None

        return self._filter_diagnostics(diagnostics, start_line, end_line, min_severity)

    def _get_published_diagnostics_uri(self, request_uri: str) -> str:
        """
        Gets the URI under which published diagnostics should be looked up.
        """
        return request_uri

    def _prepare_open_document_for_diagnostics(self, uri: str) -> None:
        """
        Optional hook run inside an open document session before requesting diagnostics
        (e.g., to trigger ``textDocument/didSave`` on flycheck-driven servers).
        """

    def _supports_pull_diagnostics(self) -> bool:
        """
        Whether the language server handles ``textDocument/diagnostic`` (LSP 3.17 pull
        diagnostics) gracefully. Subclasses should override and return ``False`` when the
        underlying server does not implement pull diagnostics, especially when sending
        the request would terminate the server (e.g. LanguageServer.jl raises an error
        for unknown methods that crashes the process).
        """
        return True

    def _supports_pull_diagnostics_for_server(self) -> bool:
        """
        Whether to issue ``textDocument/diagnostic`` on this running server session,
        combining :meth:`_supports_pull_diagnostics` with negotiated ``diagnosticProvider``.
        """
        if not self._supports_pull_diagnostics():
            return False
        if self._is_pull_diagnostics_authoritative():
            return True
        advertised = self._capability_advertised("diagnosticProvider", "textDocument/diagnostic")
        if advertised is not None:
            return advertised
        return not bool(self.get_server_capabilities())

    def _clear_published_diagnostics_cache(self) -> None:
        """Clear cached published diagnostics and generation state across server restarts."""
        cond = getattr(self, "_published_diagnostics_condition", None)
        if cond is None:
            return
        with cond:
            if hasattr(self, "_published_diagnostics"):
                self._published_diagnostics.clear()
            if hasattr(self, "_raw_published_diagnostics"):
                self._raw_published_diagnostics.clear()
            if hasattr(self, "_published_diagnostics_generation_by_uri"):
                self._published_diagnostics_generation_by_uri.clear()
            self._published_diagnostics_generation = 0

    def is_pull_diagnostics_authoritative(self) -> bool:
        """
        Whether a successful pull-diagnostics response (including an empty report) is authoritative
        on its own without waiting for asynchronous ``publishDiagnostics`` notifications.
        """
        return self._is_pull_diagnostics_authoritative()

    def _is_pull_diagnostics_authoritative(self) -> bool:
        """
        Whether a successful pull-diagnostics response (including an empty report) is
        authoritative on its own, without falling back to waiting for published diagnostics.
        Defaults to ``False`` because some servers (e.g. rust-analyzer) return empty pull
        results while publishing asynchronous diagnostics separately.
        """
        return False

    def supports_reference_diagnostics(self) -> bool:
        """
        Whether this language server's reference lookup is complete enough to back
        reference-aware diagnostics (``check_symbol_references=True``).
        """
        return True

    def include_file_and_section_reference_diagnostics(self) -> bool:
        """
        Whether reference-aware symbol diagnostics (``check_symbol_references=True``)
        should retain ``SymbolKind.File`` and ``SymbolKind.Module`` referencing containers
        (e.g. MATLAB plain scripts and ``%%`` script sections).
        """
        return False

    def _get_published_diagnostics_wait_timeout(self, pull_diagnostics_failed: bool) -> float:
        """
        Gets the timeout for waiting on published diagnostics after a diagnostics request.
        """
        return 2.5

    def _accept_published_diagnostics(self, diagnostics: list[ls_types.Diagnostic]) -> bool:
        """
        Determines whether a published diagnostics payload should satisfy the current wait.
        """
        return bool(diagnostics)

    def _wait_for_relevant_published_diagnostics(
        self,
        uri: str,
        after_generation: int,
        timeout: float,
        allow_cached: bool = True,
    ) -> list[ls_types.Diagnostic] | None:
        """
        Waits for a published diagnostics payload that is relevant for the current request.
        """
        deadline = monotonic() + timeout
        current_after_generation = after_generation

        while True:
            remaining_timeout = deadline - monotonic()
            if remaining_timeout <= 0:
                break

            waited = self._wait_for_published_diagnostics_with_generation(
                uri=uri,
                after_generation=current_after_generation,
                timeout=remaining_timeout,
            )
            if waited is None:
                break
            diagnostics, observed_generation = waited
            if self._accept_published_diagnostics(diagnostics):
                return diagnostics
            current_after_generation = observed_generation

        if allow_cached:
            diagnostics = self._get_cached_published_diagnostics(uri)
            if diagnostics is not None and self._accept_published_diagnostics(diagnostics):
                return diagnostics

        return None

    def request_text_document_diagnostic_report(self, relative_file_path: str) -> list[ls_types.Diagnostic]:
        """Retrieve the current full-document diagnostic report without selecting an owner range."""
        return self.request_text_document_diagnostics(relative_file_path)

    @classmethod
    def filter_diagnostic_report(
        cls,
        diagnostics: list[ls_types.Diagnostic],
        start_line: int,
        end_line: int,
        min_severity: int,
    ) -> list[ls_types.Diagnostic]:
        """Select diagnostics from a retrieved report using the standard range and severity rules."""
        return cls._filter_diagnostics(diagnostics, start_line, end_line, min_severity)

    @classmethod
    def filter_diagnostic_report_for_ranges(
        cls,
        diagnostics: list[ls_types.Diagnostic],
        ranges: Sequence[tuple[int, int] | None],
        min_severity: int,
    ) -> list[list[ls_types.Diagnostic]]:
        """Filter one report into range-aligned results while checking each diagnostic's severity once."""
        selected: list[list[ls_types.Diagnostic]] = [[] for _ in ranges]
        for diagnostic in diagnostics:
            if not cls._diagnostic_matches_min_severity(diagnostic, min_severity):
                continue
            for index, line_numbers in enumerate(ranges):
                if line_numbers is None:
                    continue
                start_line, end_line = line_numbers
                if cls._diagnostic_matches_range(diagnostic, start_line, end_line):
                    selected[index].append(diagnostic)
        return selected

    def request_text_document_diagnostics(
        self,
        relative_file_path: str,
        start_line: int = 0,
        end_line: int = -1,
        min_severity: int = 4,
    ) -> list[ls_types.Diagnostic]:
        """
        Raise a [textDocument/diagnostic](https://microsoft.github.io/language-server-protocol/specifications/lsp/3.17/specification/#textDocument_diagnostic) request to the Language Server
        to find diagnostics for the given file. Wait for the response and return the result.

        :param relative_file_path: The relative path of the file to retrieve diagnostics for
        :param start_line: the first 0-based line to include in the result.
        :param end_line: the last 0-based line to include in the result. `-1` means no upper bound.
        :param min_severity: minimum LSP severity to include, where 1=Error, 2=Warning, 3=Information, 4=Hint.
            Diagnostics with lower-or-equal numeric severity are returned.

        :return: A list of diagnostics for the file
        """
        return self.request_text_document_diagnostics_with_status(relative_file_path, start_line, end_line, min_severity).diagnostics

    def request_text_document_diagnostics_with_status(
        self,
        relative_file_path: str,
        start_line: int = 0,
        end_line: int = -1,
        min_severity: int = 4,
    ) -> DocumentDiagnosticsResult:
        """
        Like :meth:`request_text_document_diagnostics`, but telling a document without diagnostics from one on which
        the language server has not reported.

        :param relative_file_path: The relative path of the file to retrieve diagnostics for
        :param start_line: the first 0-based line to include in the result.
        :param end_line: the last 0-based line to include in the result. `-1` means no upper bound.
        :param min_severity: minimum LSP severity to include, where 1=Error, 2=Warning, 3=Information, 4=Hint.
            Diagnostics with lower-or-equal numeric severity are returned.
        :return: the diagnostics and whether they rest on a report of the language server
        """
        uri = self._validate_text_document_diagnostics_request(relative_file_path, start_line, end_line, min_severity)
        published_uri = self._get_published_diagnostics_uri(uri)
        diagnostics_before_request = self._get_published_diagnostics_generation(published_uri)
        ret: list[ls_types.Diagnostic] | None = None
        pull_diagnostics_failed = False
        pull_diagnostics_authoritative = False

        with self.open_file(relative_file_path) as fb:
            active_uri = self._buffer_uri_or_fallback(fb, uri)
            active_published_uri = self._get_published_diagnostics_uri(active_uri)
            if active_published_uri != published_uri:
                published_uri = active_published_uri
                diagnostics_before_request = self._get_published_diagnostics_generation(published_uri)
            self._prepare_open_document_for_diagnostics(active_uri)
            response: Any = None
            # only send pull diagnostics when the server actually supports it; some servers
            # (e.g. Julia's LanguageServer.jl) hard-error and crash the process on unknown methods
            if self._supports_pull_diagnostics_for_server():
                try:
                    response = self.server.send.text_document_diagnostic(
                        {  # ty: ignore[invalid-argument-type]  # dict built from LSPConstants keys; shape matches the TypedDict
                            LSPConstants.TEXT_DOCUMENT: {
                                LSPConstants.URI: active_uri,
                            }
                        }
                    )
                except SolidLSPException as ex:
                    # Termination must propagate so tools_base can restart the LS and retry.
                    # When pull diagnostics are authoritative, propagate all pull errors
                    # (including MethodNotFound) instead of falling back to published diagnostics,
                    # which would stall and risk turning a broken pull handler into a clean [].
                    if ex.is_language_server_terminated() or self._is_pull_diagnostics_authoritative():
                        raise
                    log.debug("Falling back to published diagnostics for %s due to pull-diagnostics error: %s", relative_file_path, ex)
                    response = None
                    pull_diagnostics_failed = True

            if response is not None:
                assert isinstance(response, dict), (
                    f"Unexpected response from Language Server (expected dict, got {type(response)}): {response}"
                )
                if "items" not in response:
                    raise SolidLSPException(
                        f"Pull diagnostics response for {relative_file_path} did not include diagnostic items: {response}"
                    )
                ret = []
                for item in response["items"]:  # type: ignore
                    new_item: ls_types.Diagnostic = {
                        "uri": uri,
                        "message": item["message"],
                        "range": item["range"],
                    }
                    severity = item.get("severity")
                    if severity is not None:
                        new_item["severity"] = severity
                    code = item.get("code")
                    if isinstance(code, int | str) and not isinstance(code, bool):
                        new_item["code"] = code
                    source = item.get("source")
                    if source is not None:
                        new_item["source"] = source
                    ret.append(ls_types.Diagnostic(**new_item))
                pull_diagnostics_authoritative = self._is_pull_diagnostics_authoritative()

            if not ret and not pull_diagnostics_authoritative:
                published_diagnostics = self._wait_for_relevant_published_diagnostics(
                    uri=published_uri,
                    after_generation=diagnostics_before_request,
                    timeout=self._get_published_diagnostics_wait_timeout(pull_diagnostics_failed),
                    allow_cached=(response is None),
                )
                if published_diagnostics is not None:
                    ret = published_diagnostics

            return self._create_diagnostics_result(
                ret,
                relative_file_path=relative_file_path,
                published_uri=published_uri,
                diagnostics_before_request=diagnostics_before_request,
                start_line=start_line,
                end_line=end_line,
                min_severity=min_severity,
            )

    def _create_diagnostics_result(
        self,
        diagnostics: list[ls_types.Diagnostic] | None,
        *,
        relative_file_path: str,
        published_uri: str,
        diagnostics_before_request: int,
        start_line: int,
        end_line: int,
        min_severity: int,
    ) -> DocumentDiagnosticsResult:
        """
        Creates the result of a diagnostics request.
        This must be called while the request holds the document open, because servers may publish an empty report
        when a document is closed.

        :param diagnostics: the unfiltered diagnostics or None if the server provided none, in which case an empty
            publication for the document tells that there are none
        :param relative_file_path: the relative path of the document
        :param published_uri: the URI under which the server publishes diagnostics for the document
        :param diagnostics_before_request: the generation of the last publication before the request opened the document
        :param start_line: the first 0-based line to include in the result.
        :param end_line: the last 0-based line to include in the result. `-1` means no upper bound.
        :param min_severity: minimum LSP severity to include
        """
        is_reported = diagnostics is not None
        if not is_reported:
            # for a document which was already open, an earlier publication still applies, as servers need not repeat it
            file_buffer = self.find_open_buffer_for_path(str(self._resolve_workspace_relative_path(relative_file_path)))
            was_open_before_request = file_buffer is not None and file_buffer.ref_count > 1
            after_generation = -1 if was_open_before_request else diagnostics_before_request
            is_reported = self._get_published_diagnostics_generation(published_uri) > after_generation

        return DocumentDiagnosticsResult(
            diagnostics=self._filter_diagnostics(diagnostics or [], start_line, end_line, min_severity), is_reported=is_reported
        )

    def _get_wait_time_for_cross_file_referencing(self) -> float:
        """Meant to be overridden by subclasses for LS that don't have a reliable "finished initializing" signal.

        LS may return incomplete results on calls to `request_references` (only references found in the same file),
        if the LS is not fully initialized yet.
        """
        return 2

    def notify_files_created(self, relative_file_paths: Sequence[str]) -> None:
        """
        Called when one or more files were newly created on disk (detected outside of Serena's own file
        tools, e.g. by :class:`serena.ls_manager.LanguageServerFileChangeNotifier`), before those files are
        opened via :meth:`open_file`. The default implementation forwards to any companion servers: a
        `didChangeWatchedFiles` notification followed by an open/close cycle is enough for most backends
        to fold a new file into their index. Override this for a language server whose project system needs
        an explicit reload to become aware of a file that did not exist when the project was first loaded.
        """
        for companion in self._iter_companion_servers():
            companion.notify_files_created(relative_file_paths)

    def notify_watched_files_changed(self, params: lsp_types.DidChangeWatchedFilesParams) -> None:
        """Send ``workspace/didChangeWatchedFiles`` to this server and any running companion servers."""
        if self.server.is_running():
            self.server.notify.did_change_watched_files(params)
        for companion in self._iter_companion_servers():
            companion.notify_watched_files_changed(params)

    # --- Cross-workspace / additional workspace folder support ---

    @staticmethod
    def _path_contains_dots(relative_file_path: str) -> bool:
        """Check if a relative path traverses outside the workspace root via '..' components."""
        return ".." in PurePath(relative_file_path).parts

    @dataclass
    class PathWorkspaceStatus:
        """
        Represents the status of a path with respect to the language server's workspace folders.
        """

        ls: "SolidLanguageServer"
        resolve_abs_path: Path
        is_in_workspace_folder: bool
        workspace_root: str | None = None
        """
        the workspace root the path is within/relative to, if any
        """

        @classmethod
        def from_abs_resolved_path(cls, path: Path, ls: "SolidLanguageServer") -> "SolidLanguageServer.PathWorkspaceStatus":
            """
            :param path: an absolute, resolved Path instance
            :param ls: the language server instance
            """
            workspaces = getattr(ls, "_abs_workspace_folders_all", None)
            if workspaces is None:
                workspaces = [str(Path(ls.repository_root_path).resolve())]
            for workspace in workspaces:
                if path.is_relative_to(workspace):
                    return SolidLanguageServer.PathWorkspaceStatus(
                        ls=ls, is_in_workspace_folder=True, workspace_root=str(workspace), resolve_abs_path=path
                    )
            return SolidLanguageServer.PathWorkspaceStatus(ls=ls, is_in_workspace_folder=False, resolve_abs_path=path)

        @classmethod
        def from_relative_path(cls, relative_path: str, ls: "SolidLanguageServer") -> "SolidLanguageServer.PathWorkspaceStatus":
            """
            :param relative_path: a relative path from the repository root
            :param ls: the language server instance
            """
            return cls.from_abs_resolved_path(pathlib.Path(ls.repository_root_path, relative_path).resolve(), ls)

        def check_within_workspace_or_raise(self):
            if not self.is_in_workspace_folder:
                raise ValueError(
                    f"Path {self.resolve_abs_path} is outside of configured workspaces. "
                    f"Configured workspaces: {self.ls._abs_workspace_folders_all}."
                )

    def _is_cache_dir_safe_for_disk(self, project_data_path: Path, cache_dir: Path) -> bool:
        """Return whether ``cache_dir`` is safe for disk reads/writes under the current trust level."""
        if self.config.is_project_trusted:
            return True
        repo_norm = Path(os.path.normpath(os.path.abspath(self.repository_root_path)))
        data_norm = Path(os.path.normpath(os.path.abspath(str(project_data_path))))
        try:
            rel_data = data_norm.relative_to(repo_norm)
            cur = repo_norm
            for part in (*rel_data.parts, self.CACHE_FOLDER_NAME, self.ls_id.get_key()):
                cur = cur / part
                if is_symlink_or_junction(cur):
                    return False
            repo_real = Path(os.path.realpath(str(repo_norm)))
            if not Path(os.path.realpath(str(cache_dir))).is_relative_to(repo_real):
                return False
            return True
        except ValueError:
            # Custom project_data_path outside repo root: still refuse symlinks on data/cache segments
            for candidate in (data_norm, data_norm / self.CACHE_FOLDER_NAME, cache_dir):
                if is_symlink_or_junction(candidate):
                    return False
            return Path(os.path.realpath(str(cache_dir))).is_relative_to(Path(os.path.realpath(str(data_norm))))

    def _is_abs_path_in_configured_workspaces(self, abs_path: str) -> bool:
        """Return whether ``abs_path`` resolves inside any configured workspace folder (safe against symlink loops/OSError)."""
        try:
            resolved_target = pathlib.Path(abs_path).resolve()
        except (OSError, RuntimeError):
            return False
        folders = getattr(self, "_abs_workspace_folders_all", None)
        if not folders:
            repo_root = getattr(self, "repository_root_path", None)
            if not isinstance(repo_root, str):
                return True
            folders = [repo_root]
        for folder in folders:
            if not isinstance(folder, str):
                continue
            try:
                if resolved_target.is_relative_to(pathlib.Path(folder).resolve()):
                    return True
            except (OSError, RuntimeError):
                continue
        return False

    def _resolve_workspace_relative_path(self, relative_file_path: str) -> pathlib.Path:
        """Resolve a caller-supplied path against ``repository_root_path``, enforcing workspace confinement."""
        p = pathlib.Path(os.path.join(self.repository_root_path, relative_file_path))
        has_dots = self._path_contains_dots(relative_file_path)
        is_abs = os.path.isabs(relative_file_path)
        is_trusted = bool(getattr(getattr(self, "config", None), "is_project_trusted", True))
        has_workspaces = bool(getattr(self, "_abs_workspace_folders_all", None))
        if has_dots or is_abs or (not is_trusted and has_workspaces):
            resolved = p.resolve()
            if has_workspaces:
                self.PathWorkspaceStatus.from_abs_resolved_path(resolved, self).check_within_workspace_or_raise()
            if has_dots or is_abs:
                return resolved
        return p

    def _resolve_file_uri(self, relative_file_path: str) -> str:
        """Construct a canonical file URI from a relative path.

        Validates containment against configured workspaces for absolute paths, ``..`` segments,
        and symlinks in untrusted projects.
        """
        return self._resolve_workspace_relative_path(relative_file_path).as_uri()

    def _activate_additional_workspaces(self) -> None:
        """Open a representative file from each additional workspace folder to
        trigger project loading in the language server.

        Many language servers only load projects on-demand when files are opened.
        This method finds a source file in each additional workspace folder via
        :meth:`_find_representative_source_file` and opens it, keeping it open
        for the lifetime of this language server instance.

        Subclasses must override :meth:`_find_representative_source_file` to
        enable this feature; the default implementation raises ``NotImplementedError``.
        """
        opened_count = 0
        for additional_workspace in self._abs_workspace_folders_additional:
            source_file = self._find_representative_source_file(additional_workspace)
            if source_file is None:
                log.warning("No source file found in additional workspace folder: %s", additional_workspace)
                continue

            rel_path = PathUtils.get_relative_path(source_file, self.repository_root_path) or source_file
            log.info("Opening %s to trigger project loading for %s", rel_path, os.path.basename(additional_workspace))

            abs_path = pathlib.Path(source_file).resolve()
            uri = abs_path.as_uri()
            language_id = self._get_language_id_for_file(rel_path)

            self._signal_expect_indexing()
            _tx_lock, res_lock, _reserved_paths, _reserved_prefixes = self._ensure_reservation_state()
            with res_lock:
                if uri in self.open_file_buffers:
                    fb = self.open_file_buffers[uri]
                    fb.ref_count += 1
                    fb._is_workspace_activation_buffer = True
                    fb.ensure_open_in_ls()
                else:
                    fb = LSPFileBuffer(
                        abs_path=abs_path,
                        uri=uri,
                        encoding=self._encoding,
                        version=0,
                        language_id=language_id,
                        ref_count=1,
                        language_server=self,
                        open_in_ls=True,
                        is_workspace_activation_buffer=True,
                    )
                    self.open_file_buffers[uri] = fb
            opened_count += 1

        if opened_count > 0:
            log.info("Waiting for %d additional workspace(s) to index...", opened_count)
            self._wait_for_additional_workspace_indexing()

    def _find_representative_source_file(self, directory: str) -> str | None:
        """Find a source file suitable for triggering project loading in the given directory.

        Must be overridden by subclasses that support ``additional_workspace_folders``.
        Return ``None`` if no suitable file is found.

        :param directory: Absolute path to the workspace folder.
        :return: Absolute path to a source file, or None.
        """
        raise NotImplementedError(
            f"{type(self).__name__} does not yet support additional_workspace_folders. "
            f"Override _find_representative_source_file() to enable this feature."
        )

    def _signal_expect_indexing(self) -> None:
        """Signal that new files are about to be opened and async indexing should be awaited.

        Override in subclasses that track indexing progress (e.g. via $/progress).
        Default implementation is a no-op.
        """

    def _wait_for_additional_workspace_indexing(self) -> None:
        """Wait for additional workspace indexing to complete.

        Override in subclasses that track indexing progress.
        Default implementation is a no-op.
        """

    def _iter_companion_servers(self) -> tuple["SolidLanguageServer", ...]:
        """Return active companion language servers managed by this composite adapter."""
        return ()

    @contextmanager
    def _synced_companion_context(
        self,
        companion: "SolidLanguageServer",
        relative_file_path: str | None = None,
        *,
        extra_dirty_buffer: tuple[str, LSPFileBuffer | None] | None = None,
    ) -> Iterator[LSPFileBuffer | None]:
        """Open ``relative_file_path`` (if provided) on ``companion`` and mirror any dirty in-memory
        buffers from ``self`` into ``companion`` for the duration of a delegated request, restoring
        previous companion buffer state on exit.
        """
        dirty_entries: list[tuple[str, str]] = []
        seen_paths: set[str] = set()
        own_buffers = getattr(self, "open_file_buffers", None)
        if own_buffers:
            _tx_lock, res_lock, _reserved_paths, _reserved_prefixes = self._ensure_reservation_state()
            with res_lock:
                for fb in own_buffers.values():
                    if fb.ref_count > 0 and fb._is_dirty_in_memory:
                        rel = PathUtils.get_relative_path(str(fb.abs_path), companion.repository_root_path) or str(fb.abs_path)
                        norm = os.path.normcase(os.path.normpath(rel))
                        if norm not in seen_paths:
                            seen_paths.add(norm)
                            dirty_entries.append((rel, fb.contents))
        if extra_dirty_buffer is not None:
            extra_rel, extra_fb = extra_dirty_buffer
            if extra_fb is not None and extra_fb._is_dirty_in_memory:
                norm = os.path.normcase(os.path.normpath(extra_rel))
                if norm not in seen_paths:
                    seen_paths.add(norm)
                    dirty_entries.append((extra_rel, extra_fb.contents))

        restorations: list[tuple[str, bool, str]] = []
        with ExitStack() as stack:
            target_fb: LSPFileBuffer | None = None
            target_norm = os.path.normcase(os.path.normpath(relative_file_path)) if relative_file_path is not None else None
            if relative_file_path is not None:
                target_fb = stack.enter_context(companion.open_file(relative_file_path))
            for rel, dirty_contents in dirty_entries:
                rel_norm = os.path.normcase(os.path.normpath(rel))
                if target_fb is not None and rel_norm == target_norm:
                    comp_fb = target_fb
                else:
                    try:
                        comp_fb = stack.enter_context(companion.open_file(rel))
                    except Exception:
                        log.debug("Skipping dirty buffer sync for %s on companion %s", rel, companion.ls_id, exc_info=True)
                        continue
                if comp_fb.contents != dirty_contents:
                    was_dirty = comp_fb._is_dirty_in_memory
                    prev_contents = comp_fb.contents
                    companion.set_file_buffer_contents(rel, dirty_contents)
                    restorations.append((rel, was_dirty, prev_contents))
            try:
                yield target_fb
            finally:
                for rel, was_dirty, prev_contents in reversed(restorations):
                    try:
                        if was_dirty:
                            companion.set_file_buffer_contents(rel, prev_contents)
                        else:
                            companion.reload_file_buffer_from_disk(rel)
                    except Exception:
                        log.debug("Failed to restore companion buffer for %s", rel, exc_info=True)

    def set_request_timeout(self, timeout: float | None) -> None:
        """
        :param timeout: the timeout, in seconds, for requests to the language server.
        """
        self.server.set_request_timeout(timeout)
        for companion in self._iter_companion_servers():
            companion.set_request_timeout(timeout)

    def get_ignore_spec(self) -> pathspec.PathSpec:
        """
        Returns the pathspec matcher for the paths that were configured to be ignored through
        the language server configuration.

        This is a subset of the full language-specific ignore spec that determines
        which files are relevant for the language server.

        This matcher is useful for operations outside of the language server,
        such as when searching for relevant non-language files in the project.
        """
        return self._ignore_spec

    def get_source_fn_matcher(self) -> FilenameMatcher:
        """
        :return: the source filename matcher for this language server, which must positively match all files that
          are understood by this language server or are discovered as containing sources indirectly, e.g. via references
        """
        matcher = getattr(self, "_source_fn_matcher", None)
        if matcher is not None:
            return matcher
        ls_id = getattr(self, "ls_id", None)
        if ls_id is None:
            cfg = getattr(self, "config", None)
            ls_id = getattr(cfg, "ls_id", None) if cfg is not None else None
        if ls_id is None:
            return FilenameMatcher("*")
        return ls_id.get_source_fn_matcher()

    class ProjectEntry(ABC):
        @abstractmethod
        def get_abs_path(self) -> str:
            pass

        @abstractmethod
        def is_file(self) -> bool:
            pass

        @abstractmethod
        def is_dir(self) -> bool:
            pass

        @abstractmethod
        def get_rel_path(self) -> str:
            pass

        @abstractmethod
        def get_rel_path_obj(self) -> Path:
            pass

    class ProjectEntryFromRelPath(ProjectEntry):
        def __init__(self, rel_path: str, repository_root: str):
            self.rel_path = rel_path
            self.repository_root = repository_root
            self._abs_path: str | None = None
            self._is_file: bool | None = None
            self._rel_path_obj: Path | None = None

        def get_abs_path(self) -> str:
            if self._abs_path is None:
                self._abs_path = os.path.join(self.repository_root, self.rel_path)
            return self._abs_path

        def get_rel_path_obj(self) -> Path:
            if self._rel_path_obj is None:
                self._rel_path_obj = Path(self.rel_path)
            return self._rel_path_obj

        def is_file(self) -> bool:
            if self._is_file is None:
                abs_path = self.get_abs_path()
                exists = os.path.exists(abs_path)
                if exists:
                    self._is_file = os.path.isfile(abs_path)
                else:
                    # assume it is a file if it has a suffix/extension
                    rel_path_obj = self.get_rel_path_obj()
                    self._is_file = bool(rel_path_obj.suffix)
            return self._is_file

        def is_dir(self) -> bool:
            return os.path.isdir(self.get_abs_path())

        def get_rel_path(self) -> str:
            return self.rel_path

    class ProjectEntryFromDirEntry(ProjectEntry):
        def __init__(self, dir_entry: os.DirEntry, rel_path: str):
            self._dir_entry = dir_entry
            self._rel_path = rel_path
            self._rel_path_obj: Path | None = None

        def get_abs_path(self) -> str:
            return self._dir_entry.path

        def is_file(self) -> bool:
            return self._dir_entry.is_file()

        def is_dir(self) -> bool:
            return self._dir_entry.is_dir()

        def get_rel_path(self) -> str:
            return self._rel_path

        def get_rel_path_obj(self) -> Path:
            if self._rel_path_obj is None:
                self._rel_path_obj = Path(self._rel_path)
            return self._rel_path_obj

    def is_ignored_path(
        self,
        relative_path: str,
        ignore_unsupported_files: bool = True,
        dir_entry: os.DirEntry | None = None,
        check_path_for_ignored_dirnames: bool = True,
        *,
        root_path: str | None = None,
    ) -> bool:
        """
        Determine if a path should be ignored based on file type
        and ignore patterns.

        Missing paths are classified without raising, since language servers may report
        locations of generated files that are not present on disk (e.g. compiled classes
        under build output). A missing path is treated as a file if its name has a suffix
        and as a directory otherwise; directory-only ignore patterns (e.g. ``build/``)
        match only existing directories.

        :param relative_path: Relative path to check
        :param ignore_unsupported_files: whether files that are not supported source files should be ignored
        :param dir_entry: optional os.DirEntry for the path, if available
        :param check_path_for_ignored_dirnames: whether to check each directory component of the path against the always-ignored
            directory names (expensive, so disable this if it is known that the containing directories are not subject to
            the ignored directories rule)
        :param root_path: optional workspace root path to evaluate relative_path against (defaults to repository_root_path)

        :return: True if the path should be ignored, False otherwise
        """
        effective_root = root_path if root_path is not None else self.repository_root_path
        if dir_entry is None:
            project_entry = self.ProjectEntryFromRelPath(relative_path, effective_root)
        else:
            project_entry = self.ProjectEntryFromDirEntry(dir_entry, relative_path)

        # determine whether the path is a file
        is_file = project_entry.is_file()

        # check each directory component against always-ignored dirnames
        if check_path_for_ignored_dirnames:
            rel_path_obj = project_entry.get_rel_path_obj()
            dir_parts = rel_path_obj.parts
            if project_entry.is_file():
                dir_parts = dir_parts[:-1]
            for part in dir_parts:
                if not part:  # Skip empty parts (e.g., from leading '/')
                    continue
                if self.is_ignored_dirname(part) or (os.name == "nt" and self.is_ignored_dirname(part.lower())):
                    return True

        # apply the unsupported-extension rule to files
        if is_file and ignore_unsupported_files:
            fn_matcher = self.get_source_fn_matcher()
            if not fn_matcher.is_relevant_file(project_entry.get_abs_path()):
                return True

        return match_path(relative_path, self.get_ignore_spec(), root_path=effective_root, is_dir=project_entry.is_dir())

    @contextmanager
    def start_server_context(self) -> Iterator["SolidLanguageServer"]:
        self.start()
        try:
            yield self
        finally:
            self.stop()

    def _start_server(self) -> None:
        """
        Starts the low-level language server interface (i.e. self.server) and performs the LSP initialization handshake.
        When this method returns, the language server is fully operational.

        Subclasses adapt the start-up by declaring `_REQUIRED_SERVER_CAPABILITIES` and `_EXPECTED_SERVER_CAPABILITIES`
        and by overriding `_prepare_launch`, `_process_initialize_response` and `_complete_startup`.
        Overriding this method is appropriate only if the start-up deviates from the sequence as such,
        e.g. because steps share state or failures require additional cleanup.
        """
        self._prepare_launch()
        self.server.start()

        log.info("Sending initialize request to %s", type(self).__name__)
        init_response = self.server.send.initialize(self._create_initialize_params())
        self._process_initialize_response(init_response)
        self.server.notify.initialized({})

        self._complete_startup()
        log.info("%s is ready", type(self).__name__)

    def _prepare_launch(self) -> None:
        """
        Performs server-specific steps before the server process is launched, particularly the registration of
        handlers for messages from the server and the reset of any state which reflects the server's readiness.

        Handlers registered here take precedence over the default handlers (see `_register_default_message_handlers`).
        """

    def _process_initialize_response(self, init_response: InitializeResult) -> None:
        """
        Processes the server's response to the initialize request before the server is notified of the completed initialization.

        The default implementation checks the declared capabilities.
        Overriding methods should call it before they perform server-specific checks.

        :param init_response: the server's response
        :raises SolidLSPException: if the server is unsuitable
        """
        name = type(self).__name__
        if not isinstance(init_response, dict) or "capabilities" not in init_response:
            raise SolidLSPException(f"{name}: invalid response to the initialize request: {init_response}")
        capabilities = init_response["capabilities"]
        log.info("%s advertises the capabilities %s", name, sorted(capabilities))

        # explicit exceptions, since assertions are not evaluated if Python runs in optimised mode
        missing_required = [c for c in self._REQUIRED_SERVER_CAPABILITIES if c not in capabilities]
        if missing_required:
            raise SolidLSPException(f"{name}: the server lacks required capabilities: {', '.join(missing_required)}")
        missing_expected = [c for c in self._EXPECTED_SERVER_CAPABILITIES if c not in capabilities]
        if missing_expected:
            log.warning("%s does not advertise %s", name, ", ".join(missing_expected))

    def _complete_startup(self) -> None:
        """
        Performs server-specific steps after the initialization handshake, such as sending settings
        and waiting until the server has loaded the project.
        """

    def _create_workspace_configuration(self) -> WorkspaceConfiguration:
        """
        Defines the settings which the server requests at runtime (`workspace/configuration`) or of which it must be notified
        (see `_send_workspace_configuration`).

        :return: the settings; by default, there are none, such that the server applies its own defaults
        """
        return WorkspaceConfiguration()

    def _send_workspace_configuration(self) -> None:
        """
        Notifies the server of its settings (`workspace/didChangeConfiguration`).
        """
        self.server.notify.workspace_did_change_configuration({"settings": self._create_workspace_configuration().get_all()})

    def _get_effective_initialization_options(self) -> dict[str, Any]:
        """
        :return: the initialization options which are passed to the server, including the ones which the user configured
        """
        return cast(dict[str, Any], self._create_initialize_params().get("initializationOptions") or {})

    def _wait_for_signal(self, signal: threading.Event, timeout: float) -> bool:
        """
        Waits for a signal which is set when the server sends a particular message, unless the server stops running.

        :param signal: the signal
        :param timeout: the maximum time to wait, in seconds
        :return: whether the signal is set
        """
        server_check_interval = 0.25
        deadline = monotonic() + timeout
        while not signal.wait(timeout=max(0.0, min(server_check_interval, deadline - monotonic()))):
            if monotonic() >= deadline or not self.server_started or not self.server.is_running():
                return signal.is_set()
        return True

    def _register_default_message_handlers(self) -> None:
        """
        Registers handlers for the messages which servers commonly send and which require no server-specific treatment.
        """

        def log_message(params: dict) -> None:
            log.info("LSP: window/logMessage: %s", params)

        def do_nothing(params: Any) -> None:
            return

        self.server.on_notification("window/logMessage", log_message)
        # published diagnostics are processed by the notification observer
        self.server.on_notification("textDocument/publishDiagnostics", do_nothing)
        self.server.on_request("workspace/workspaceFolders", lambda _: self._lsp_workspace_folders)
        self.server.on_request("workspace/configuration", lambda params: self._create_workspace_configuration().get_requested(params))
        # edits are applied only if they are the result of a request by SolidLSP
        self.server.on_request("workspace/applyEdit", lambda _: {"applied": False})
        # there is nothing to refresh, since the respective information is requested whenever it is needed,
        # but servers may shut down if the request is rejected (e.g. the Kotlin language server)
        for feature in ("codeLens", "diagnostic", "inlayHint", "inlineValue", "semanticTokens"):
            self.server.on_request(f"workspace/{feature}/refresh", do_nothing)

    def _get_language_id_for_file(self, relative_file_path: str) -> str:
        """
        Determines the language identifier to pass to the language server for the given file,
        particularly `textDocument/didOpen` requests.

        Override this method in subclasses to return file-specific language identifiers.
        The default implementation returns the main identifier passed at construction (self.language_id).
        """
        return self.language_id

    def strips_utf8_bom_in_document_positions(self) -> bool:
        """
        Returns True if the underlying language server strips a leading UTF-8 BOM before
        computing character positions in custom authoritative/mutation plans (even when the
        project encoding is plain ``utf-8``). Standard LSP requests such as
        ``textDocument/codeAction`` and ``textDocument/formatting`` operate on the open
        ``TextDocument`` coordinates sent via ``didOpen`` (BOM-inclusive under plain ``utf-8``).
        """
        return False

    @staticmethod
    def _normalize_reservation_path(abs_path: Path | str) -> str:
        return os.path.normcase(os.path.realpath(str(abs_path)))

    @staticmethod
    def _normalize_reservation_prefix(dir_path: Path | str) -> str:
        norm = os.path.normcase(os.path.realpath(str(dir_path))).rstrip(os.sep)
        return norm + os.sep

    @staticmethod
    def _reservation_path_identities(abs_path: Path | str) -> set[str]:
        """Returns both lexical abspath and canonical realpath identities so symlink descendants never bypass reservations."""
        raw = str(abs_path)
        return {
            os.path.normcase(os.path.abspath(raw)),
            os.path.normcase(os.path.realpath(raw)),
        }

    @classmethod
    def _reservation_prefix_identities(cls, dir_path: Path | str) -> set[str]:
        return {p.rstrip(os.sep) + os.sep for p in cls._reservation_path_identities(dir_path)}

    def _ensure_reservation_state(self) -> tuple[threading.RLock, threading.Lock, dict[str, set[str]], dict[str, set[str]]]:
        """Lazily initializes transaction/reservation locks for test doubles created via ``object.__new__``."""
        d = self.__dict__
        tx_lock = d.get("_transaction_lock")
        if tx_lock is None:
            tx_lock = d.setdefault("_transaction_lock", threading.RLock())
        res_lock = d.get("_buffer_reservation_lock")
        if res_lock is None:
            res_lock = d.setdefault("_buffer_reservation_lock", threading.Lock())
        reserved_paths = d.get("_reserved_paths")
        if reserved_paths is None:
            reserved_paths = d.setdefault("_reserved_paths", {})
        reserved_prefixes = d.get("_reserved_prefixes")
        if reserved_prefixes is None:
            reserved_prefixes = d.setdefault("_reserved_prefixes", {})
        return tx_lock, res_lock, reserved_paths, reserved_prefixes

    def _is_path_reserved_locked(
        self,
        norm: str,
        reserved_paths: dict[str, set[str]],
        reserved_prefixes: dict[str, set[str]],
        effective_token: str | None,
        *,
        ignore_owner: bool = False,
    ) -> bool:
        norm_as_dir = norm.rstrip(os.sep) + os.sep
        exact_owners = reserved_paths.get(norm)
        if exact_owners and (ignore_owner or effective_token is None or any(t != effective_token for t in exact_owners)):
            return True
        for prefix, owners in reserved_prefixes.items():
            if not owners:
                continue
            if not ignore_owner and effective_token is not None and all(t == effective_token for t in owners):
                continue
            if norm_as_dir == prefix or norm.startswith(prefix):
                return True
        return False

    def is_path_reserved(
        self,
        abs_path: Path | str,
        transaction_token: str | None = None,
        *,
        ignore_owner: bool = False,
    ) -> bool:
        """
        Returns True if ``abs_path`` (via either its lexical abspath or canonical realpath
        identity, or any ancestor directory prefix) is currently reserved by a workspace edit
        transaction.

        When ``ignore_owner=True`` (used by :class:`LanguageServerFileChangeNotifier`), returns
        True if ANY transaction holds a reservation even on the same thread.

        Acquires only ``_buffer_reservation_lock`` so callers holding ``_poll_lock`` obey
        the strict lock order ``transaction_lock -> _poll_lock -> buffer_reservation_lock``.
        """
        _tx_lock, res_lock, reserved_paths, reserved_prefixes = self._ensure_reservation_state()
        effective_token = transaction_token if transaction_token is not None else _ACTIVE_TRANSACTION_TOKEN.get()
        identities = self._reservation_path_identities(abs_path)
        with res_lock:
            reserved_here = any(
                self._is_path_reserved_locked(
                    norm,
                    reserved_paths,
                    reserved_prefixes,
                    effective_token,
                    ignore_owner=ignore_owner,
                )
                for norm in identities
            )
        if reserved_here:
            return True
        return any(
            companion.is_path_reserved(abs_path, transaction_token=transaction_token, ignore_owner=ignore_owner)
            for companion in self._iter_companion_servers()
        )

    def _get_open_buffers_affecting_locked(
        self,
        norm_exact: set[str],
        norm_prefixes: set[str],
    ) -> list[LSPFileBuffer]:
        if not self.open_file_buffers:
            return []
        matched: list[LSPFileBuffer] = []
        for fb in self.open_file_buffers.values():
            if fb.ref_count <= 0:
                continue
            identities = self._reservation_path_identities(fb.abs_path)
            if any(
                ident in norm_exact or any((ident.rstrip(os.sep) + os.sep) == pfx or ident.startswith(pfx) for pfx in norm_prefixes)
                for ident in identities
            ):
                matched.append(fb)
        return matched

    def add_reserved_prefix(self, transaction_token: str, dir_path: Path | str) -> tuple[str, ...]:
        """Dynamically reserves lexical + realpath directory prefixes (e.g. a rollback staging dir) under ``transaction_token``."""
        _tx_lock, res_lock, _reserved_paths, reserved_prefixes = self._ensure_reservation_state()
        prefixes = tuple(sorted(self._reservation_prefix_identities(dir_path)))
        with res_lock:
            for prefix in prefixes:
                reserved_prefixes.setdefault(prefix, set()).add(transaction_token)
        for companion in self._iter_companion_servers():
            companion.add_reserved_prefix(transaction_token, dir_path)
        return prefixes

    def add_persistent_excluded_prefix(self, dir_path: Path | str) -> tuple[str, ...]:
        """
        Permanently excludes a surviving staging/backup directory prefix from polling and
        external buffer opens (e.g. when a rollback backup must be preserved on disk after
        a failed restore or cleanup).
        """
        return self.add_reserved_prefix("__persistent_excluded__", dir_path)

    def remove_reserved_prefix(self, transaction_token: str, normalized_prefix: str | tuple[str, ...]) -> None:
        """Releases dynamically reserved prefix(es) previously added via :meth:`add_reserved_prefix`."""
        _tx_lock, res_lock, _reserved_paths, reserved_prefixes = self._ensure_reservation_state()
        prefixes = (normalized_prefix,) if isinstance(normalized_prefix, str) else normalized_prefix
        with res_lock:
            for pfx in prefixes:
                owners = reserved_prefixes.get(pfx)
                if owners is not None:
                    owners.discard(transaction_token)
                    if not owners:
                        reserved_prefixes.pop(pfx, None)
        for companion in self._iter_companion_servers():
            companion.remove_reserved_prefix(transaction_token, normalized_prefix)

    @contextmanager
    def reserve_paths(
        self,
        exact_paths: Iterable[Path | str],
        dir_prefixes: Iterable[Path | str] = (),
        *,
        require_no_open_buffers: bool = False,
        _transaction_token: str | None = None,
    ) -> Iterator[str]:
        """
        Atomically reserves exact file paths and directory descendant prefixes (both lexical
        abspath and canonical realpath identities) under ``_buffer_reservation_lock``.
        When ``require_no_open_buffers=True``, atomically verifies under the same lock that
        zero matching ``open_file_buffers`` have ``ref_count > 0`` before installing the
        reservation (preventing check-then-register races).
        """
        _tx_lock, res_lock, reserved_paths, reserved_prefixes = self._ensure_reservation_state()
        exact_list = list(exact_paths)
        prefix_list = list(dir_prefixes)
        token = _transaction_token if _transaction_token is not None else uuid.uuid4().hex
        norm_exact: set[str] = set()
        for p in exact_list:
            norm_exact.update(self._reservation_path_identities(p))
        norm_prefixes: set[str] = set()
        for d in prefix_list:
            norm_prefixes.update(self._reservation_prefix_identities(d))

        with ExitStack() as stack:
            with res_lock:
                if require_no_open_buffers:
                    open_buffers = self._get_open_buffers_affecting_locked(norm_exact, norm_prefixes)
                    blocking_buffers = [fb for fb in open_buffers if not (fb._is_workspace_activation_buffer and fb.ref_count == 1)]
                    if blocking_buffers:
                        open_paths = ", ".join(str(fb.abs_path) for fb in blocking_buffers)
                        raise ValueError(
                            f"Cannot apply workspace edit while affected file buffer(s) are still open (ref_count > 0): {open_paths}"
                        )
                    for fb in open_buffers:
                        fb.ref_count = 0
                        try:
                            fb.close()
                        finally:
                            if self.open_file_buffers.get(fb.uri) is fb:
                                del self.open_file_buffers[fb.uri]
                for p in norm_exact:
                    reserved_paths.setdefault(p, set()).add(token)
                for prefix in norm_prefixes:
                    reserved_prefixes.setdefault(prefix, set()).add(token)

            def _release_local() -> None:
                with res_lock:
                    for p in norm_exact:
                        owners = reserved_paths.get(p)
                        if owners is not None:
                            owners.discard(token)
                            if not owners:
                                reserved_paths.pop(p, None)
                    for prefix in norm_prefixes:
                        owners = reserved_prefixes.get(prefix)
                        if owners is not None:
                            owners.discard(token)
                            if not owners:
                                reserved_prefixes.pop(prefix, None)

            stack.callback(_release_local)
            for companion in self._iter_companion_servers():
                stack.enter_context(
                    companion.reserve_paths(
                        exact_list,
                        prefix_list,
                        require_no_open_buffers=require_no_open_buffers,
                        _transaction_token=token,
                    )
                )

            ctx_token = _ACTIVE_TRANSACTION_TOKEN.set(token) if _transaction_token is None else None
            try:
                yield token
            finally:
                if ctx_token is not None:
                    _ACTIVE_TRANSACTION_TOKEN.reset(ctx_token)

    def get_open_buffers_affecting_paths(
        self,
        exact_paths: Iterable[Path | str],
        dir_prefixes: Iterable[Path | str] = (),
    ) -> list[LSPFileBuffer]:
        """
        Returns all currently open :class:`LSPFileBuffer` instances whose backing path
        matches any path in ``exact_paths`` or resides inside any directory in ``dir_prefixes``.
        """
        _tx_lock, res_lock, _reserved_paths, _reserved_prefixes = self._ensure_reservation_state()
        exact_list = list(exact_paths)
        prefix_list = list(dir_prefixes)
        norm_exact: set[str] = set()
        for p in exact_list:
            norm_exact.update(self._reservation_path_identities(p))
        norm_prefixes: set[str] = set()
        for d in prefix_list:
            norm_prefixes.update(self._reservation_prefix_identities(d))
        with res_lock:
            matched = self._get_open_buffers_affecting_locked(norm_exact, norm_prefixes)
        for companion in self._iter_companion_servers():
            matched.extend(companion.get_open_buffers_affecting_paths(exact_list, prefix_list))
        return matched

    def invalidate_caches_for_paths(
        self,
        abs_paths: Iterable[Path | str],
        dir_prefixes: Iterable[Path | str] = (),
    ) -> None:
        """
        Purges raw/high-level document symbol caches and published diagnostics for every
        exact path in ``abs_paths`` and every cached descendant under ``dir_prefixes``
        (matching both lexical abspath and canonical realpath identities).
        """
        norm_exact: set[str] = set()
        for p in abs_paths:
            norm_exact.update(self._reservation_path_identities(p))
        norm_prefixes: set[str] = set()
        for d in dir_prefixes:
            norm_prefixes.update(self._reservation_prefix_identities(d))

        def _matches_path(candidate: Path) -> bool:
            return any(
                ident in norm_exact or any((ident.rstrip(os.sep) + os.sep) == pfx or ident.startswith(pfx) for pfx in norm_prefixes)
                for ident in self._reservation_path_identities(candidate)
            )

        raw_cache = getattr(self, "_raw_document_symbols_cache", None)
        if raw_cache is not None:
            raw_cache.remove_matching(lambda cache_key: _matches_path(Path(self.repository_root_path, cache_key)))
        doc_cache = getattr(self, "_document_symbols_cache", None)
        if doc_cache is not None:
            doc_cache.remove_matching(lambda cache_key: _matches_path(Path(self.repository_root_path, cache_key)))

        diag_cond = getattr(self, "_published_diagnostics_condition", None)
        if diag_cond is not None:
            with diag_cond:
                for diag_uri in list(self._published_diagnostics.keys()):
                    try:
                        diag_path = Path(PathUtils.uri_to_path(diag_uri))
                    except Exception:
                        continue
                    if _matches_path(diag_path):
                        self._published_diagnostics.pop(diag_uri, None)
                        self._raw_published_diagnostics.pop(diag_uri, None)
                        self._published_diagnostics_generation_by_uri.pop(diag_uri, None)
                self._published_diagnostics_generation += 1
                diag_cond.notify_all()

        for companion in self._iter_companion_servers():
            companion.invalidate_caches_for_paths(abs_paths, dir_prefixes)

    @contextmanager
    def open_file(
        self,
        relative_file_path: str,
        open_in_ls: bool = True,
        transaction_token: str | None = None,
    ) -> Iterator[LSPFileBuffer]:
        """
        Opens a file.

        Note: Opening a file in the language server is typically a precondition for further requests
        pertaining to the respective file.

        :param relative_file_path: The relative path of the file to open.
        :param open_in_ls: whether to open the file in the language server, sending the didOpen notification.
            If the file is already open but file contents has changed since the original notification,
            an update notification is sent instead.
            Set this to False to read the local file buffer without notifying the LS; the file can
            be opened in the LS later by calling the `ensure_open_in_ls` method on the returned LSPFileBuffer.
        :param transaction_token: optional reentrant token authorizing access to a path reserved
            by the caller's active workspace edit transaction.
        """
        if not self.server_started:
            log.error("open_file called before Language Server started")
            raise SolidLSPException("Language Server not started")

        absolute_file_path = self._resolve_workspace_relative_path(relative_file_path)
        uri = absolute_file_path.as_uri()
        _tx_lock, res_lock, reserved_paths, reserved_prefixes = self._ensure_reservation_state()
        effective_token = transaction_token if transaction_token is not None else _ACTIVE_TRANSACTION_TOKEN.get()
        abs_identities = self._reservation_path_identities(absolute_file_path)

        # Atomically check reservations (both lexical and realpath identities), register/increment
        # the buffer, AND send didOpen/didChange under `_buffer_reservation_lock` so final didClose,
        # reopen didOpen, and resync didChange notifications can never be reordered across threads.
        with res_lock:
            if any(self._is_path_reserved_locked(ident, reserved_paths, reserved_prefixes, effective_token) for ident in abs_identities):
                raise PathReservedError(f"Path '{absolute_file_path}' is reserved by an active workspace edit transaction.")

            if uri in self.open_file_buffers:
                fb = self.open_file_buffers[uri]
                assert fb.uri == uri
                assert fb.ref_count >= 1
                fb.ref_count += 1
                buffer_uri = uri
            else:
                existing_fb = self._find_lexical_alias_buffer_locked(absolute_file_path)
                if existing_fb is not None:
                    fb = existing_fb
                    assert fb.ref_count >= 1
                    fb.ref_count += 1
                    buffer_uri = fb.uri
                else:
                    version = 0
                    language_id = self._get_language_id_for_file(relative_file_path)
                    fb = LSPFileBuffer(
                        abs_path=absolute_file_path,
                        uri=uri,
                        encoding=self._encoding,
                        version=version,
                        language_id=language_id,
                        ref_count=1,
                        language_server=self,
                        open_in_ls=False,
                    )
                    self.open_file_buffers[uri] = fb
                    buffer_uri = uri

            try:
                if open_in_ls:
                    fb.ensure_open_in_ls()
            except BaseException:
                fb.ref_count -= 1
                if fb.ref_count == 0:
                    if self.open_file_buffers.get(buffer_uri) is fb:
                        del self.open_file_buffers[buffer_uri]
                    fb.close()
                raise

        try:
            yield fb
        finally:
            with res_lock:
                fb.ref_count -= 1
                if fb.ref_count == 0:
                    try:
                        fb.close()
                    finally:
                        if self.open_file_buffers.get(buffer_uri) is fb:
                            del self.open_file_buffers[buffer_uri]

    def find_open_buffer_for_path(self, abs_path: str) -> LSPFileBuffer | None:
        """
        Finds an active open file buffer whose path matches ``abs_path`` across platform
        lexical and realpath identities under ``_buffer_reservation_lock``.
        """
        _tx_lock, res_lock, _reserved_paths, _reserved_prefixes = self._ensure_reservation_state()
        target_identities = self._reservation_path_identities(abs_path)
        with res_lock:
            for fb in self.open_file_buffers.values():
                if self._reservation_path_identities(fb.abs_path) & target_identities:
                    return fb
        return None

    def resync_open_buffer_for_path(self, abs_path: Path, *, force: bool = False) -> bool:
        """
        If ``abs_path`` currently matches one or more open buffers in this language server
        (across canonical realpath and lexical symlink/alias identities), re-check each
        buffer's on-disk stat signature and send ``textDocument/didChange`` if changed
        (or unconditionally reload from disk when ``force=True``).

        This is required for servers (such as MATLAB LS and pyright) that treat open client buffers
        as authoritative over ``workspace/didChangeWatchedFiles`` notifications.

        :return: ``True`` if at least one matching open buffer was found and synced, ``False`` otherwise.
        """
        _tx_lock, res_lock, _reserved_paths, _reserved_prefixes = self._ensure_reservation_state()
        target_identities = self._reservation_path_identities(abs_path)
        synced_any = False
        with res_lock:
            matched_buffers: list[LSPFileBuffer] = []
            for candidate in self.open_file_buffers.values():
                if candidate.ref_count <= 0:
                    continue
                if not candidate._is_open_in_ls and self.can_open_in_ls(candidate):
                    continue
                if self._reservation_path_identities(candidate.abs_path) & target_identities:
                    matched_buffers.append(candidate)

            for fb in matched_buffers:
                if force or not self.can_open_in_ls(fb):
                    fb.reload_from_disk()
                else:
                    fb.ensure_open_in_ls()
                synced_any = True

        for companion in self._iter_companion_servers():
            if companion.resync_open_buffer_for_path(abs_path, force=force):
                synced_any = True
        return synced_any

    def close_workspace_activation_buffer_for_path(self, abs_path: Path) -> bool:
        """Close any workspace-activation-only buffer matching ``abs_path`` (e.g. after external deletion)."""
        _tx_lock, res_lock, _reserved_paths, _reserved_prefixes = self._ensure_reservation_state()
        target_identities = self._reservation_path_identities(abs_path)
        closed = False
        with res_lock:
            for fb in list(self.open_file_buffers.values()):
                if not (fb._is_workspace_activation_buffer and fb.ref_count == 1):
                    continue
                if self._reservation_path_identities(fb.abs_path) & target_identities:
                    fb.ref_count = 0
                    try:
                        fb.close()
                    finally:
                        if self.open_file_buffers.get(fb.uri) is fb:
                            del self.open_file_buffers[fb.uri]
                    closed = True

        for companion in self._iter_companion_servers():
            if companion.close_workspace_activation_buffer_for_path(abs_path):
                closed = True
        return closed

    def ensure_buffer_open_in_ls(self, file_buffer: LSPFileBuffer) -> None:
        """Ensure ``file_buffer`` is open and synced in the LS while holding ``_buffer_reservation_lock``."""
        _tx_lock, res_lock, _reserved_paths, _reserved_prefixes = self._ensure_reservation_state()
        with res_lock:
            file_buffer.ensure_open_in_ls()

    def _supports_incremental_text_document_sync(self) -> bool:
        """Return whether the server advertises incremental textDocument/didChange support."""
        capabilities = self.get_server_capabilities()
        if not capabilities:
            return True
        sync = capabilities.get("textDocumentSync")
        if sync is None:
            return True
        if isinstance(sync, int):
            return sync == 2
        if isinstance(sync, dict):
            change = sync.get("change")
            return change == 2
        return True

    def _find_lexical_alias_buffer_locked(self, abs_path: Path | str) -> LSPFileBuffer | None:
        """Return an open buffer whose lexical normalized path matches ``abs_path`` (e.g. case alias); caller holds ``res_lock``."""
        target_lex = os.path.normcase(os.path.normpath(os.path.abspath(str(abs_path))))
        for fb in self.open_file_buffers.values():
            if fb.ref_count > 0 and os.path.normcase(os.path.normpath(os.path.abspath(fb.abs_path))) == target_lex:
                return fb
        return None

    def _find_open_buffers_for_path_locked(self, abs_path: Path | str) -> list[LSPFileBuffer]:
        """Return all open buffers matching ``abs_path`` across case/symlink identities; caller holds ``res_lock``."""
        target_identities = self._reservation_path_identities(abs_path)
        return [
            fb
            for fb in self.open_file_buffers.values()
            if fb.ref_count > 0 and (self._reservation_path_identities(fb.abs_path) & target_identities)
        ]

    def _apply_set_contents_to_buffer_locked(self, file_buffer: LSPFileBuffer, new_contents: str) -> None:
        next_version = file_buffer.version + 1
        if file_buffer.is_open_in_ls:
            self.server.notify.did_change_text_document(
                {  # ty: ignore[invalid-argument-type]  # dict built from LSPConstants keys; shape matches the TypedDict
                    LSPConstants.TEXT_DOCUMENT: {
                        LSPConstants.VERSION: next_version,
                        LSPConstants.URI: file_buffer.uri,
                    },
                    LSPConstants.CONTENT_CHANGES: [
                        {
                            LSPConstants.TEXT: new_contents,
                        }
                    ],
                }
            )
            file_buffer.apply_in_memory_change(new_contents, synced_version=next_version)
        else:
            file_buffer.apply_in_memory_change(new_contents)

    def _apply_insert_to_buffer_locked(
        self, file_buffer: LSPFileBuffer, line: int, column: int, text_to_be_inserted: str
    ) -> tuple[int, int]:
        if file_buffer.is_open_in_ls:
            file_buffer.ensure_open_in_ls()
        old_contents = file_buffer.contents
        abs_idx, _eff_line, _eff_cp, lsp_line, lsp_col, needs_leading_newline = TextUtils.canonicalize_codepoint_position(
            old_contents, line, column, allow_past_eof_append=True
        )
        effective_text = ("\n" + text_to_be_inserted) if needs_leading_newline else text_to_be_inserted
        new_contents = old_contents[:abs_idx] + effective_text + old_contents[abs_idx:]
        new_l, new_c = TextUtils.get_line_col_from_index(new_contents, abs_idx + len(effective_text))

        next_version = file_buffer.version + 1
        if file_buffer.is_open_in_ls:
            if self._supports_incremental_text_document_sync():
                content_changes: list[dict[str, Any]] = [
                    {
                        LSPConstants.RANGE: {
                            "start": {"line": lsp_line, "character": lsp_col},
                            "end": {"line": lsp_line, "character": lsp_col},
                        },
                        "text": effective_text,
                    }
                ]
            else:
                content_changes = [{LSPConstants.TEXT: new_contents}]
            self.server.notify.did_change_text_document(
                {  # ty: ignore[invalid-argument-type]  # dict built from LSPConstants keys; shape matches the TypedDict
                    LSPConstants.TEXT_DOCUMENT: {
                        LSPConstants.VERSION: next_version,
                        LSPConstants.URI: file_buffer.uri,
                    },
                    LSPConstants.CONTENT_CHANGES: content_changes,
                }
            )
            file_buffer.apply_in_memory_change(new_contents, synced_version=next_version)
        else:
            file_buffer.apply_in_memory_change(new_contents)
        return new_l, new_c

    def _apply_delete_to_buffer_locked(self, file_buffer: LSPFileBuffer, start: ls_types.Position, end: ls_types.Position) -> str:
        if file_buffer.is_open_in_ls:
            file_buffer.ensure_open_in_ls()
        old_contents = file_buffer.contents
        start_idx, start_line, start_cp, lsp_start_line, lsp_start_col, _ = TextUtils.canonicalize_codepoint_position(
            old_contents, start["line"], start["character"]
        )
        end_idx, end_line, end_cp, lsp_end_line, lsp_end_col, _ = TextUtils.canonicalize_codepoint_position(
            old_contents, end["line"], end["character"]
        )
        if start_idx > end_idx:
            raise ValueError(f"Start position ({start_line=}, {start_cp=}) is after end position ({end_line=}, {end_cp=})")

        deleted_text = old_contents[start_idx:end_idx]
        new_contents = old_contents[:start_idx] + old_contents[end_idx:]

        next_version = file_buffer.version + 1
        if file_buffer.is_open_in_ls:
            if self._supports_incremental_text_document_sync():
                content_changes: list[dict[str, Any]] = [
                    {
                        LSPConstants.RANGE: {
                            "start": {"line": lsp_start_line, "character": lsp_start_col},
                            "end": {"line": lsp_end_line, "character": lsp_end_col},
                        },
                        "text": "",
                    }
                ]
            else:
                content_changes = [{LSPConstants.TEXT: new_contents}]
            self.server.notify.did_change_text_document(
                {  # ty: ignore[invalid-argument-type]  # dict built from LSPConstants keys; shape matches the TypedDict
                    LSPConstants.TEXT_DOCUMENT: {
                        LSPConstants.VERSION: next_version,
                        LSPConstants.URI: file_buffer.uri,
                    },
                    LSPConstants.CONTENT_CHANGES: content_changes,
                }
            )
            file_buffer.apply_in_memory_change(new_contents, synced_version=next_version)
        else:
            file_buffer.apply_in_memory_change(new_contents)
        return deleted_text

    def _apply_text_edits_to_buffer_locked(self, file_buffer: LSPFileBuffer, edits: list[ls_types.TextEdit]) -> None:
        if file_buffer.is_open_in_ls:
            file_buffer.ensure_open_in_ls()
        new_contents = TextUtils.apply_lsp_text_edits(file_buffer.contents, [cast(dict, e) for e in edits])
        self._apply_set_contents_to_buffer_locked(file_buffer, new_contents)

    def _sync_open_buffers_set_contents(self, abs_path: Path, new_contents: str) -> None:
        if not self.server_started:
            return
        _tx_lock, res_lock, _reserved_paths, _reserved_prefixes = self._ensure_reservation_state()
        cleared_uris: list[str] = []
        with res_lock:
            for fb in self._find_open_buffers_for_path_locked(abs_path):
                self._apply_set_contents_to_buffer_locked(fb, new_contents)
                cleared_uris.append(fb.uri)
        for uri in cleared_uris:
            self._clear_published_diagnostics_for_uri(uri)
        for companion in self._iter_companion_servers():
            companion._sync_open_buffers_set_contents(abs_path, new_contents)

    def _sync_open_buffers_insert(self, abs_path: Path, line: int, column: int, text_to_be_inserted: str) -> None:
        if not self.server_started:
            return
        _tx_lock, res_lock, _reserved_paths, _reserved_prefixes = self._ensure_reservation_state()
        cleared_uris: list[str] = []
        with res_lock:
            for fb in self._find_open_buffers_for_path_locked(abs_path):
                self._apply_insert_to_buffer_locked(fb, line, column, text_to_be_inserted)
                cleared_uris.append(fb.uri)
        for uri in cleared_uris:
            self._clear_published_diagnostics_for_uri(uri)
        for companion in self._iter_companion_servers():
            companion._sync_open_buffers_insert(abs_path, line, column, text_to_be_inserted)

    def _sync_open_buffers_delete(self, abs_path: Path, start: ls_types.Position, end: ls_types.Position) -> None:
        if not self.server_started:
            return
        _tx_lock, res_lock, _reserved_paths, _reserved_prefixes = self._ensure_reservation_state()
        cleared_uris: list[str] = []
        with res_lock:
            for fb in self._find_open_buffers_for_path_locked(abs_path):
                self._apply_delete_to_buffer_locked(fb, start, end)
                cleared_uris.append(fb.uri)
        for uri in cleared_uris:
            self._clear_published_diagnostics_for_uri(uri)
        for companion in self._iter_companion_servers():
            companion._sync_open_buffers_delete(abs_path, start, end)

    def _sync_open_buffers_text_edits(self, abs_path: Path, edits: list[ls_types.TextEdit]) -> None:
        if not self.server_started:
            return
        _tx_lock, res_lock, _reserved_paths, _reserved_prefixes = self._ensure_reservation_state()
        cleared_uris: list[str] = []
        with res_lock:
            for fb in self._find_open_buffers_for_path_locked(abs_path):
                self._apply_text_edits_to_buffer_locked(fb, edits)
                cleared_uris.append(fb.uri)
        for uri in cleared_uris:
            self._clear_published_diagnostics_for_uri(uri)
        for companion in self._iter_companion_servers():
            companion._sync_open_buffers_text_edits(abs_path, edits)

    def _sync_open_buffers_mark_saved(self, abs_path: Path) -> None:
        _tx_lock, res_lock, _reserved_paths, _reserved_prefixes = self._ensure_reservation_state()
        with res_lock:
            for fb in self._find_open_buffers_for_path_locked(abs_path):
                fb.mark_saved_to_disk()
        for companion in self._iter_companion_servers():
            companion._sync_open_buffers_mark_saved(abs_path)

    def _sync_open_buffers_reload(self, abs_path: Path) -> None:
        _tx_lock, res_lock, _reserved_paths, _reserved_prefixes = self._ensure_reservation_state()
        cleared_uris: list[str] = []
        with res_lock:
            for fb in self._find_open_buffers_for_path_locked(abs_path):
                fb.reload_from_disk()
                cleared_uris.append(fb.uri)
        for uri in cleared_uris:
            self._clear_published_diagnostics_for_uri(uri)
        for companion in self._iter_companion_servers():
            companion._sync_open_buffers_reload(abs_path)

    def set_file_buffer_contents(self, relative_file_path: str, new_contents: str) -> None:
        """Replace an open buffer's contents and notify the language server via full-document ``didChange``."""
        if not self.server_started:
            log.error("set_file_buffer_contents called before Language Server started")
            raise SolidLSPException("Language Server not started")

        abs_path = self._resolve_workspace_relative_path(relative_file_path)
        uri = abs_path.as_uri()
        _tx_lock, res_lock, _reserved_paths, _reserved_prefixes = self._ensure_reservation_state()
        cleared_uris: list[str] = []
        with res_lock:
            matched = self._find_open_buffers_for_path_locked(abs_path)
            exact_buf = self.open_file_buffers.get(uri)
            if exact_buf is not None and exact_buf not in matched:
                matched = [exact_buf, *matched]
            assert matched, f"File buffer not open for {uri}"
            for file_buffer in matched:
                self._apply_set_contents_to_buffer_locked(file_buffer, new_contents)
                cleared_uris.append(file_buffer.uri)
        for buffer_uri in cleared_uris:
            self._clear_published_diagnostics_for_uri(buffer_uri)
        for companion in self._iter_companion_servers():
            companion._sync_open_buffers_set_contents(abs_path, new_contents)

    def mark_file_buffer_saved(self, relative_file_path: str) -> None:
        """Mark open buffer(s) matching ``relative_file_path`` clean after persisting edits to disk."""
        abs_path = self._resolve_workspace_relative_path(relative_file_path)
        self._sync_open_buffers_mark_saved(abs_path)

    def reload_file_buffer_from_disk(self, relative_file_path: str) -> None:
        """Discard unsaved in-memory edits on open buffer(s) matching ``relative_file_path`` and resync from disk."""
        abs_path = self._resolve_workspace_relative_path(relative_file_path)
        uri = abs_path.as_uri()
        self._sync_open_buffers_reload(abs_path)
        self._clear_published_diagnostics_for_uri(uri)

    @contextmanager
    def _open_file_context(
        self, relative_file_path: str, file_buffer: LSPFileBuffer | None = None, open_in_ls: bool = True
    ) -> Iterator[LSPFileBuffer]:
        """
        Internal context manager to open a file, optionally reusing an existing file buffer.

        :param relative_file_path: the relative path of the file to open.
        :param file_buffer: an optional existing file buffer to reuse.
        :param open_in_ls: whether to open the file in the language server, sending the didOpen notification.
            Set this to False to read the local file buffer without notifying the LS; the file can
            be opened in the LS later by calling the `ensure_open_in_ls` method on the returned LSPFileBuffer.
        """
        if file_buffer is not None:
            expected_path = self._resolve_workspace_relative_path(relative_file_path)
            expected_uri = expected_path.as_uri()
            if file_buffer.uri != expected_uri:
                same_path = bool(self._reservation_path_identities(file_buffer.abs_path) & self._reservation_path_identities(expected_path))
                assert same_path, f"Inconsistency between provided {file_buffer.uri=} and {expected_uri=}"
            if open_in_ls:
                self.ensure_buffer_open_in_ls(file_buffer)
            yield file_buffer
        else:
            with self.open_file(relative_file_path, open_in_ls=open_in_ls) as fb:
                yield fb

    def can_open_in_ls(self, buffer: LSPFileBuffer) -> bool:
        """Return whether this server can receive document notifications for the buffer.

        Override this to keep unsupported files available for local reads even when a caller
        explicitly requests that the buffer be opened in the language server.
        """
        return True

    def insert_text_at_position(self, relative_file_path: str, line: int, column: int, text_to_be_inserted: str) -> ls_types.Position:
        """
        Insert text at the given line and column in the given file and return
        the updated cursor position after inserting the text.

        :param relative_file_path: The relative path of the file to open.
        :param line: The line number at which text should be inserted.
        :param column: The column number at which text should be inserted.
        :param text_to_be_inserted: The text to insert.
        """
        if not self.server_started:
            log.error("insert_text_at_position called before Language Server started")
            raise SolidLSPException("Language Server not started")

        abs_path = self._resolve_workspace_relative_path(relative_file_path)
        uri = abs_path.as_uri()
        _tx_lock, res_lock, _reserved_paths, _reserved_prefixes = self._ensure_reservation_state()

        cleared_uris: list[str] = []
        with res_lock:
            # Ensure the file is open and update all aliased buffers sharing this physical file
            matched = self._find_open_buffers_for_path_locked(abs_path)
            exact_buf = self.open_file_buffers.get(uri)
            if exact_buf is not None:
                matched = [exact_buf] + [b for b in matched if b is not exact_buf]
            assert matched, f"File buffer not open for {uri}"
            new_l, new_c = self._apply_insert_to_buffer_locked(matched[0], line, column, text_to_be_inserted)
            cleared_uris.append(matched[0].uri)
            for alias_buf in matched[1:]:
                self._apply_insert_to_buffer_locked(alias_buf, line, column, text_to_be_inserted)
                cleared_uris.append(alias_buf.uri)
        for buffer_uri in cleared_uris:
            self._clear_published_diagnostics_for_uri(buffer_uri)
        for companion in self._iter_companion_servers():
            companion._sync_open_buffers_insert(abs_path, line, column, text_to_be_inserted)
        return ls_types.Position(line=new_l, character=new_c)

    def delete_text_between_positions(
        self,
        relative_file_path: str,
        start: ls_types.Position,
        end: ls_types.Position,
    ) -> str:
        """
        Delete text between the given start and end positions in the given file and return the deleted text.
        """
        if not self.server_started:
            log.error("delete_text_between_positions called before Language Server started")
            raise SolidLSPException("Language Server not started")

        abs_path = self._resolve_workspace_relative_path(relative_file_path)
        uri = abs_path.as_uri()
        _tx_lock, res_lock, _reserved_paths, _reserved_prefixes = self._ensure_reservation_state()

        cleared_uris: list[str] = []
        with res_lock:
            # Ensure the file is open and update all aliased buffers sharing this physical file
            matched = self._find_open_buffers_for_path_locked(abs_path)
            exact_buf = self.open_file_buffers.get(uri)
            if exact_buf is not None:
                matched = [exact_buf] + [b for b in matched if b is not exact_buf]
            assert matched, f"File buffer not open for {uri}"
            deleted_text = self._apply_delete_to_buffer_locked(matched[0], start, end)
            cleared_uris.append(matched[0].uri)
            for alias_buf in matched[1:]:
                self._apply_delete_to_buffer_locked(alias_buf, start, end)
                cleared_uris.append(alias_buf.uri)
        for buffer_uri in cleared_uris:
            self._clear_published_diagnostics_for_uri(buffer_uri)
        for companion in self._iter_companion_servers():
            companion._sync_open_buffers_delete(abs_path, start, end)
        return deleted_text

    def _send_definition_request(self, definition_params: DefinitionParams) -> Definition | list[LocationLink] | None:
        return self.server.send.definition(definition_params)

    class SymbolLocationRequest(ABC):
        def __init__(
            self,
            language_server: "SolidLanguageServer",
            relative_file_path: str,
            line: int,
            column: int,
            *,
            request_name: str,
        ) -> None:
            self.language_server = language_server
            self.relative_file_path = relative_file_path
            self.line = line
            self.column = column
            self.request_name = request_name
            self.skip_ignored_paths = True
            self.enforce_workspace_containment = False
            self.dropped_locations: list[DroppedReferenceLocation] = []
            self._active_uri: str | None = None

        def execute(self) -> list[ls_types.Location]:
            self._ensure_server_started()

            t0 = perf_counter() if _debug_enabled else None
            # arm indexing tracking before didOpen so that the subsequent wait can
            # observe the indexing progress triggered by opening the file
            self.language_server._pre_open_for_cross_file_references()
            with self.language_server.open_file(self.relative_file_path) as fb:
                fb_uri = getattr(fb, "uri", None)
                self._active_uri = fb_uri if isinstance(fb_uri, str) and fb_uri else None
                try:
                    self.language_server._wait_for_cross_file_references_if_needed()
                    try:
                        response = self.send_request()
                    except Exception as e:
                        mapped_exception = self.map_exception(e)
                        if mapped_exception is not None:
                            raise mapped_exception from e
                        raise
                finally:
                    self._active_uri = None

            result = self.normalize_response(response)
            if t0 is not None:
                self.log_perf_result(t0, result)
            return result

        def _ensure_server_started(self) -> None:
            if not self.language_server.server_started:
                log.error("%s called before language server started", self.request_name)
                raise SolidLSPException("Language Server not started")

        @abstractmethod
        def send_request(self) -> object | None:
            pass

        def map_exception(self, error: Exception) -> Exception | None:
            if isinstance(error, LSPError) and getattr(error, "code", None) == -32603:
                return RuntimeError(
                    f"LSP internal error (-32603) when requesting {self.request_name} for "
                    f"{self.relative_file_path}:{self.line}:{self.column}. "
                    "This often occurs when requesting a symbol in a way the language server cannot resolve."
                )
            return None

        @abstractmethod
        def normalize_response(self, response: object | None) -> list[ls_types.Location]:
            pass

        def convert_location_item(self, item: dict[str, object], *, allow_location_links: bool = False) -> ls_types.Location | None:
            if LSPConstants.URI in item and LSPConstants.RANGE in item:
                uri = cast(str, item[LSPConstants.URI])
                range_d = cast(ls_types.Range, item[LSPConstants.RANGE])
            elif (
                allow_location_links
                and LSPConstants.TARGET_URI in item
                and LSPConstants.TARGET_RANGE in item
                and LSPConstants.TARGET_SELECTION_RANGE in item
            ):
                uri = cast(str, item[LSPConstants.TARGET_URI])
                range_d = cast(ls_types.Range, item[LSPConstants.TARGET_SELECTION_RANGE])
            else:
                raise AssertionError(f"Unexpected response from Language Server: {item}")

            if not isinstance(uri, str) or urlparse(uri).scheme.lower() != "file":
                log.warning("%s received non-file URI: %r. Skipping location.", self.request_name, uri)
                self.dropped_locations.append(DroppedReferenceLocation(uri=str(uri), reason="invalid_item"))
                return None

            parsed_uri = urlparse(uri)
            uri_netloc = parsed_uri.netloc
            if (
                parsed_uri.scheme.lower() == "file"
                and uri_netloc
                and uri_netloc.lower() != "localhost"
                and uri_netloc.lower() not in self.language_server._get_configured_unc_authorities()
            ):
                log.warning(
                    "Found a %s in an unconfigured remote URI authority %r. Skipping location.",
                    self.request_name,
                    uri_netloc,
                )
                self.dropped_locations.append(DroppedReferenceLocation(uri=uri, reason="outside_repository"))
                return None

            try:
                abs_path = PathUtils.uri_to_path(uri)
            except (ValueError, OSError) as exc:
                log.warning("%s failed to convert URI %r to path: %s. Skipping location.", self.request_name, uri, exc)
                self.dropped_locations.append(DroppedReferenceLocation(uri=uri, reason="invalid_item"))
                return None

            rel_path_str = PathUtils.get_relative_path(abs_path, self.language_server.repository_root_path)
            cross_drive_workspace_root: str | None = None

            if rel_path_str is None or PathUtils.has_parent_segment(rel_path_str):
                abs_resolved = pathlib.Path(abs_path).resolve()
                workspace_folders = getattr(self.language_server, "_abs_workspace_folders_all", None)
                if workspace_folders is not None:
                    ws_status = self.language_server.PathWorkspaceStatus.from_abs_resolved_path(abs_resolved, self.language_server)
                    if ws_status.is_in_workspace_folder and ws_status.workspace_root is not None:
                        cross_drive_workspace_root = ws_status.workspace_root
                        if rel_path_str is None:
                            rel_path_str = str(abs_resolved)
                if rel_path_str is None:
                    log.warning(
                        "Found a %s in a path outside the repository, probably the LS is parsing things in installed packages or in the standardlib! "
                        "Path: %s. This is a bug but we currently simply skip these locations.",
                        self.request_name,
                        abs_path,
                    )
                    self.dropped_locations.append(DroppedReferenceLocation(uri=uri, reason="outside_repository", path=abs_path))
                    return None

            if cross_drive_workspace_root is None and self.enforce_workspace_containment:
                abs_resolved = pathlib.Path(abs_path).resolve()
                workspace_folders = getattr(self.language_server, "_abs_workspace_folders_all", None)
                if workspace_folders is not None:
                    is_in_workspace = any(abs_resolved.is_relative_to(pathlib.Path(ws).resolve()) for ws in workspace_folders)
                else:
                    is_in_workspace = abs_resolved.is_relative_to(pathlib.Path(self.language_server.repository_root_path).resolve())
                if not is_in_workspace:
                    log.warning(
                        "Found a %s in a path outside the configured workspace folders: %s. Skipping location.",
                        self.request_name,
                        abs_path,
                    )
                    self.dropped_locations.append(DroppedReferenceLocation(uri=uri, reason="outside_repository", path=abs_path))
                    return None

            # skip locations of generated files that are not present on disk
            # (language servers may report e.g. compiled classes under build output)
            if not os.path.exists(abs_path):
                log.info("%s found symbol at non-existent path: %s", self.request_name, abs_path)
                self.dropped_locations.append(DroppedReferenceLocation(uri=uri, reason="nonexistent_path", path=abs_path))
                return None

            if self.skip_ignored_paths:
                if cross_drive_workspace_root is not None:
                    ws_rel_path = str(pathlib.Path(abs_path).resolve().relative_to(cross_drive_workspace_root))
                    if "is_ignored_path" in self.language_server.__dict__:
                        is_ignored = self.language_server.is_ignored_path(ws_rel_path)
                    else:
                        is_ignored = self.language_server.is_ignored_path(ws_rel_path, root_path=str(cross_drive_workspace_root))
                    if is_ignored:
                        log.info("%s found symbol in ignored path: %s", self.request_name, rel_path_str)
                        self.dropped_locations.append(DroppedReferenceLocation(uri=uri, reason="ignored_path", path=rel_path_str))
                        return None
                elif PathUtils.has_parent_segment(rel_path_str):
                    matched_folder, matched_abs = self.language_server._match_workspace_folder(abs_path)
                    if matched_folder is not None:
                        try:
                            ws_rel_path = os.path.relpath(matched_abs, matched_folder)
                        except ValueError:
                            ws_rel_path = ""
                        if ws_rel_path and ws_rel_path != "." and not PathUtils.has_parent_segment(ws_rel_path):
                            if "is_ignored_path" in self.language_server.__dict__:
                                is_ignored = self.language_server.is_ignored_path(ws_rel_path)
                            else:
                                is_ignored = self.language_server.is_ignored_path(ws_rel_path, root_path=matched_folder)
                            if is_ignored:
                                log.info("%s found symbol in ignored path: %s", self.request_name, rel_path_str)
                                self.dropped_locations.append(DroppedReferenceLocation(uri=uri, reason="ignored_path", path=rel_path_str))
                                return None
                elif self.language_server.is_ignored_path(rel_path_str):
                    log.info("%s found symbol in ignored path: %s", self.request_name, rel_path_str)
                    self.dropped_locations.append(DroppedReferenceLocation(uri=uri, reason="ignored_path", path=rel_path_str))
                    return None

            return ls_types.Location(uri=uri, range=range_d, absolutePath=str(abs_path), relativePath=rel_path_str)

        def log_perf_result(self, t0: float, result: list[ls_types.Location]) -> None:
            return

    class DefinitionLocationRequest(SymbolLocationRequest):
        def __init__(
            self,
            language_server: "SolidLanguageServer",
            relative_file_path: str,
            line: int,
            column: int,
            *,
            request_name: str = "request_definition",
        ) -> None:
            super().__init__(
                language_server,
                relative_file_path,
                line,
                column,
                request_name=request_name,
            )

        def send_request(self) -> object | None:
            return self.language_server._send_definition_request(
                self.language_server._create_text_document_position_params(
                    self.relative_file_path, self.line, self.column, uri=self._active_uri
                )
            )

        def normalize_response(self, response: object | None) -> list[ls_types.Location]:
            if response is None:
                log.warning(
                    "Language server returned None for %s request at %s:%s:%s",
                    self.request_name,
                    self.relative_file_path,
                    self.line,
                    self.column,
                )
                return []

            ret: list[ls_types.Location] = []
            if isinstance(response, list):
                for item in response:
                    assert isinstance(item, dict), f"Unexpected response from Language Server (expected dict, got {type(item)}): {item}"
                    if location := self.convert_location_item(cast(dict[str, object], item), allow_location_links=True):
                        ret.append(location)
                return ret

            if isinstance(response, dict):
                if location := self.convert_location_item(cast(dict[str, object], response), allow_location_links=True):
                    ret.append(location)
                return ret

            assert False, f"Unexpected response from Language Server: {response}"

    def request_definition(self, relative_file_path: str, line: int, column: int) -> list[ls_types.Location]:
        """
        Raise a [textDocument/definition](https://microsoft.github.io/language-server-protocol/specifications/lsp/3.17/specification/#textDocument_definition) request to the Language Server
        for the symbol at the given line and column in the given file. Wait for the response and return the result.

        :param relative_file_path: The relative path of the file that has the symbol for which definition should be looked up
        :param line: The line number of the symbol
        :param column: The column number of the symbol

        :return: the list of locations where the symbol is defined
        """
        request = self.DefinitionLocationRequest(self, relative_file_path, line, column)
        return request.execute()

    def request_definition_with_status(self, relative_file_path: str, line: int, column: int) -> DefinitionLocationsResult:
        """
        Like :meth:`request_definition`, but returns a :class:`DefinitionLocationsResult`
        preserving structured resolution status (`resolved`, `external`, `ambiguous`, `unsupported`,
        `not_found`) and dropped-location accounting.
        """
        if "request_definition" in self.__dict__ or (
            type(self).request_definition is not SolidLanguageServer.request_definition
            and type(self).request_definition_with_status is SolidLanguageServer.request_definition_with_status
        ):
            locations = self.request_definition(relative_file_path, line, column)
            return DefinitionLocationsResult(
                locations=locations,
                status="resolved" if locations else "not_found",
            )

        request = self.DefinitionLocationRequest(self, relative_file_path, line, column)
        locations = request.execute()
        dropped = list(request.dropped_locations)
        if locations:
            return DefinitionLocationsResult(
                locations=locations,
                status="resolved",
                dropped_locations=dropped,
            )

        outside_drop = next((d for d in dropped if d.reason == "outside_repository"), None)
        if outside_drop is not None:
            ext_path = outside_drop.path
            ext_label = os.path.basename(ext_path) if ext_path else outside_drop.uri
            return DefinitionLocationsResult(
                locations=[],
                status="external",
                reason=f"Symbol is declared outside the repository ({ext_path or outside_drop.uri}).",
                external_target=ExternalDefinitionTarget(
                    qualified_name=ext_label,
                    uri=outside_drop.uri,
                    fs_path=ext_path,
                ),
                dropped_locations=dropped,
            )

        return DefinitionLocationsResult(
            locations=[],
            status="not_found",
            dropped_locations=dropped,
        )

    def _send_implementation_request(self, implementation_params: ImplementationParams) -> Definition | list[LocationLink] | None:
        return self.server.send.implementation(implementation_params)

    @staticmethod
    def _buffer_uri_or_fallback(fb: object, fallback_uri: str) -> str:
        fb_uri = getattr(fb, "uri", None)
        return fb_uri if isinstance(fb_uri, str) and fb_uri else fallback_uri

    def _get_open_buffer_uri_or_resolve(self, relative_file_path: str) -> str:
        """Return the URI of an already-open matching buffer (handling Windows case/symlink aliases) or resolve fresh."""
        abs_path = self._resolve_workspace_relative_path(relative_file_path)
        _tx_lock, res_lock, _reserved_paths, _reserved_prefixes = self._ensure_reservation_state()
        with res_lock:
            matched = self._find_open_buffers_for_path_locked(abs_path)
            if matched:
                return matched[0].uri
        return abs_path.as_uri()

    def _create_text_document_position_params(
        self, relative_file_path: str, line: int, column: int, *, uri: str | None = None
    ) -> DefinitionParams:
        return cast(
            DefinitionParams,
            {
                LSPConstants.TEXT_DOCUMENT: {LSPConstants.URI: uri or self._get_open_buffer_uri_or_resolve(relative_file_path)},
                LSPConstants.POSITION: {
                    LSPConstants.LINE: line,
                    LSPConstants.CHARACTER: column,
                },
            },
        )

    def _pre_open_for_cross_file_references(self) -> None:
        """Called just before open_file() for requests that may need cross-file indexing.

        Override to pre-arm async indexing tracking before sending didOpen (e.g. clear
        a threading.Event so a subsequent wait for indexing blocks correctly).
        The base implementation is a no-op.
        """

    def _wait_for_cross_file_references_if_needed(self) -> None:
        if not self._has_waited_for_cross_file_references:
            # Some LS require waiting for a while before they can return accurate cross-file results.
            # The waiting has to happen after at least one file was opened in the LS.
            sleep(self._get_wait_time_for_cross_file_referencing())
            self._has_waited_for_cross_file_references = True

    class ImplementationLocationRequest(DefinitionLocationRequest):
        def __init__(self, language_server: "SolidLanguageServer", relative_file_path: str, line: int, column: int) -> None:
            super().__init__(
                language_server,
                relative_file_path,
                line,
                column,
                request_name="request_implementation",
            )

        def send_request(self) -> object | None:
            return self.language_server._send_implementation_request(
                self.language_server._create_text_document_position_params(
                    self.relative_file_path, self.line, self.column, uri=self._active_uri
                ),
            )

    def request_implementation(self, relative_file_path: str, line: int, column: int) -> list[ls_types.Location]:
        """
        Raise a [textDocument/implementation](https://microsoft.github.io/language-server-protocol/specifications/lsp/3.17/specification/#textDocument_implementation)
        request to the Language Server for the symbol at the given line and column in the given file.

        :param relative_file_path: The relative path of the file that has the symbol for which implementations should be looked up
        :param line: The line number of the symbol
        :param column: The column number of the symbol
        :return: the list of locations where the symbol is implemented
        """
        return self.request_implementation_with_status(relative_file_path, line, column).locations

    def request_implementation_with_status(self, relative_file_path: str, line: int, column: int) -> ImplementationLocationsResult:
        """Request implementations and retain evidence of any excluded locations."""
        request = self.ImplementationLocationRequest(self, relative_file_path, line, column)
        locations = request.execute()
        dropped = tuple(request.dropped_locations)
        return ImplementationLocationsResult(
            locations=locations,
            coverage=ImplementationCoverage(
                partial_reason=self._summarize_dropped_locations(dropped, kind_label="implementation"),
                dropped_locations=dropped,
            ),
        )

    # Some LS cause problems with this, so the call is isolated from the rest to allow overriding in subclasses
    def _send_references_request(self, relative_file_path: str, line: int, column: int) -> list[lsp_types.Location] | None:
        return self.server.send.references(
            {
                "textDocument": {"uri": self._get_open_buffer_uri_or_resolve(relative_file_path)},
                "position": {"line": line, "character": column},
                "context": {"includeDeclaration": False},
            }
        )

    class ReferencesLocationRequest(SymbolLocationRequest):
        def __init__(self, language_server: "SolidLanguageServer", relative_file_path: str, line: int, column: int) -> None:
            super().__init__(
                language_server,
                relative_file_path,
                line,
                column,
                request_name="request_references",
            )
            self.enforce_workspace_containment = True

        def send_request(self) -> object | None:
            return self.language_server._send_references_request(self.relative_file_path, line=self.line, column=self.column)

        def normalize_response(self, response: object | None) -> list[ls_types.Location]:
            if response is None:
                return []

            assert isinstance(response, list), f"Unexpected response from Language Server (expected list, got {type(response)}): {response}"
            ret: list[ls_types.Location] = []
            for item in response:
                assert isinstance(item, dict), f"Unexpected response from Language Server (expected dict, got {type(item)}): {item}"
                if location := self.convert_location_item(cast(dict[str, object], item)):
                    ret.append(location)
            return ret

        def log_perf_result(self, t0: float, result: list[ls_types.Location]) -> None:
            elapsed_ms = (perf_counter() - t0) * 1000
            if not result:
                log.debug("perf: request_references path=%s elapsed_ms=%.2f count=0", self.relative_file_path, elapsed_ms)
                return

            unique_files = len({r["relativePath"] for r in result})
            log.debug(
                "perf: request_references path=%s elapsed_ms=%.2f count=%d unique_files=%d",
                self.relative_file_path,
                elapsed_ms,
                len(result),
                unique_files,
            )

    _REASON_FILE_URI_RE = re.compile(r"file://[^\s\"'<>()\[\]{}]+", re.IGNORECASE)
    _REASON_OPAQUE_FILE_URI_RE = re.compile(r"\bfile:(?!//)[^\s\"'<>()\[\]{}]+", re.IGNORECASE)
    _REASON_QUOTED_ABS_PATH_RE = re.compile(r"""(["'])((?:[A-Za-z]:[\\/]|\\\\|/(?=[^/\s"']+/)[^"']+)[^"']*)\1""")

    @classmethod
    def _is_path_within_folder(cls, abs_path: str, folder_abs: str) -> bool:
        try:
            norm_path = os.path.normcase(os.path.normpath(abs_path.replace("\\", os.sep).replace("/", os.sep)))
            norm_folder = os.path.normcase(os.path.normpath(folder_abs.replace("\\", os.sep).replace("/", os.sep)))
            return os.path.commonpath([norm_path, norm_folder]) == norm_folder
        except ValueError:
            return False

    @staticmethod
    def _extract_unc_authority(path: str) -> str | None:
        norm = path.replace("/", "\\")
        if norm.lower().startswith("\\\\?\\unc\\"):
            rest = norm[8:]
            parts = rest.split("\\", 1)
            return parts[0].lower() if parts and parts[0] else None
        if norm.startswith("\\\\") and not norm.startswith("\\\\?\\"):
            parts = norm.lstrip("\\").split("\\", 1)
            return parts[0].lower() if parts and parts[0] else None
        return None

    def _is_symlink_or_junction(self, path: str | Path) -> bool:
        """Hookable symlink/junction check so language-server subclasses can share containment logic."""
        return is_symlink_or_junction(path)

    def _has_symlink_or_junction_on_path(self, root_abs: str, target_abs: str, *, include_root: bool) -> bool:
        """Reject paths outside the root and check the selected components for links."""
        try:
            relative = os.path.relpath(target_abs, root_abs)
        except ValueError:
            return True
        if PathUtils.has_parent_segment(relative):
            return True

        # inspect each component without following links
        current = root_abs
        if include_root and self._is_symlink_or_junction(current):
            return True
        for part in PurePath(relative).parts:
            current = os.path.join(current, part)
            if self._is_symlink_or_junction(current):
                return True
        return False

    def _get_configured_workspace_folders(self) -> list[str]:
        folders = list(getattr(self, "_abs_workspace_folders_all", None) or [self.repository_root_path])
        if self.repository_root_path and self.repository_root_path not in folders:
            folders.insert(0, self.repository_root_path)
        return folders

    def _get_configured_unc_authorities(self) -> set[str]:
        authorities: set[str] = set()
        for folder in self._get_configured_workspace_folders():
            if authority := self._extract_unc_authority(folder):
                authorities.add(authority)
        return authorities

    def _match_workspace_folder(self, abs_path: str) -> tuple[str | None, str]:
        """
        Match ``abs_path`` against configured workspace folders, accounting for Windows 8.3 short paths
        or OS-level symlinked root ancestors (e.g., ``/var`` vs ``/private/var``) without resolving symlinks
        below the matched workspace root.
        """
        folders = self._get_configured_workspace_folders()
        norm_abs = os.path.normpath(abs_path)
        for folder in folders:
            if self._is_path_within_folder(norm_abs, folder):
                return folder, norm_abs

        abs_parts = Path(norm_abs).parts
        for folder in folders:
            try:
                resolved_folder = str(Path(folder).resolve())
            except OSError:
                continue
            if self._is_path_within_folder(norm_abs, resolved_folder):
                return resolved_folder, norm_abs
            folder_parts = Path(os.path.normpath(folder)).parts
            resolved_parts = Path(resolved_folder).parts
            for ref_parts in (folder_parts, resolved_parts):
                if len(abs_parts) >= len(ref_parts):
                    candidate_prefix = str(Path(*abs_parts[: len(ref_parts)]))
                    try:
                        resolved_prefix = str(Path(candidate_prefix).resolve())
                    except OSError:
                        continue
                    if os.path.normcase(os.path.normpath(resolved_prefix)) == os.path.normcase(os.path.normpath(resolved_folder)):
                        tail = abs_parts[len(ref_parts) :]
                        rebased = os.path.join(resolved_folder, *tail) if tail else resolved_folder
                        return resolved_folder, os.path.normpath(rebased)
        return None, norm_abs

    def _is_ignored_in_workspace_folder(self, abs_path: str, matched_folder: str, *, ignore_unsupported_files: bool = True) -> bool:
        effective_root = matched_folder
        repo_root = self.repository_root_path
        if self._is_path_within_folder(abs_path, repo_root):
            effective_root = repo_root
        else:
            try:
                resolved_repo_root = str(Path(repo_root).resolve())
                if self._is_path_within_folder(abs_path, resolved_repo_root):
                    effective_root = resolved_repo_root
            except OSError:
                pass
        try:
            ws_rel_path = os.path.relpath(abs_path, effective_root)
        except ValueError:
            return True
        if ws_rel_path == ".":
            return False
        if "is_ignored_path" in self.__dict__:
            return bool(self.is_ignored_path(ws_rel_path))
        return bool(self.is_ignored_path(ws_rel_path, root_path=effective_root, ignore_unsupported_files=ignore_unsupported_files))

    def _normalize_workspace_abs_path(
        self,
        abs_path: str,
        *,
        require_exists: bool,
        skip_ignored: bool = True,
        ignore_unsupported_files: bool = True,
    ) -> tuple[str | None, str | None, DroppedLocationReason | None]:
        """
        Validate an absolute filesystem path against configured workspace folders, project trust
        (untrusted symlink/junction containment before existence/ignore probes), optional existence,
        and root-relative ignore rules.
        """
        unc_authority = self._extract_unc_authority(abs_path)
        if unc_authority is not None and unc_authority not in self._get_configured_unc_authorities():
            return None, None, "outside_repository"

        matched_folder, matched_abs = self._match_workspace_folder(abs_path)
        if matched_folder is None:
            return None, None, "outside_repository"

        config = getattr(self, "config", None)
        is_trusted = bool(getattr(config, "is_project_trusted", False)) if config is not None else False
        if not is_trusted:
            if self._has_symlink_or_junction_on_path(matched_folder, matched_abs, include_root=False):
                return None, None, "outside_repository"
            try:
                resolved_abs = str(Path(matched_abs).resolve())
                resolved_folder = str(Path(matched_folder).resolve())
                if not self._is_path_within_folder(resolved_abs, resolved_folder):
                    return None, None, "outside_repository"
            except OSError:
                return None, None, "outside_repository"
        else:
            # Even in trusted projects, enforce workspace containment on the resolved target
            try:
                resolved_abs = str(Path(matched_abs).resolve())
            except OSError:
                return None, None, "nonexistent_path" if require_exists else "outside_repository"
            folders = self._get_configured_workspace_folders()
            in_any_workspace = False
            for folder in folders:
                try:
                    resolved_ws = str(Path(folder).resolve())
                except OSError:
                    continue
                if self._is_path_within_folder(resolved_abs, resolved_ws):
                    in_any_workspace = True
                    break
            if not in_any_workspace:
                return None, None, "outside_repository"

        if require_exists and not os.path.exists(matched_abs):
            return None, None, "nonexistent_path"

        if skip_ignored and self._is_ignored_in_workspace_folder(
            matched_abs, matched_folder, ignore_unsupported_files=ignore_unsupported_files
        ):
            return None, None, "ignored_path"

        rel_path = PathUtils.get_relative_path(matched_abs, self.repository_root_path)
        if rel_path is None or PathUtils.has_parent_segment(rel_path):
            try:
                resolved_repo_root = str(Path(self.repository_root_path).resolve())
            except OSError:
                resolved_repo_root = self.repository_root_path
            if self._is_path_within_folder(matched_abs, resolved_repo_root):
                resolved_rel = PathUtils.get_relative_path(matched_abs, resolved_repo_root)
                if resolved_rel is not None and not PathUtils.has_parent_segment(resolved_rel):
                    rel_path = resolved_rel
        if rel_path is None:
            try:
                rel_path = str(Path(matched_abs).resolve())
            except OSError:
                rel_path = matched_abs
        return matched_abs, rel_path, None

    def _normalize_workspace_file_uri(
        self,
        raw_uri: str,
        *,
        require_exists: bool,
        skip_ignored: bool = True,
        ignore_unsupported_files: bool = True,
    ) -> tuple[str | None, str | None, DroppedLocationReason | None]:
        """
        Validate and normalize a ``file://`` URI against configured workspace folders, project trust,
        optional existence, and ignore rules without probing non-local SMB/UNC hosts.
        """
        if not isinstance(raw_uri, str) or not raw_uri.lower().startswith("file://"):
            return None, None, "invalid_item"

        parsed = urlparse(raw_uri)
        if parsed.scheme.lower() != "file":
            return None, None, "invalid_item"

        netloc = parsed.netloc
        if netloc and netloc.lower() != "localhost" and netloc.lower() not in self._get_configured_unc_authorities():
            return None, None, "outside_repository"

        try:
            abs_path = PathUtils.uri_to_path(raw_uri)
        except (ValueError, OSError):
            return None, None, "invalid_item"

        if not abs_path:
            return None, None, "invalid_item"

        return self._normalize_workspace_abs_path(
            abs_path,
            require_exists=require_exists,
            skip_ignored=skip_ignored,
            ignore_unsupported_files=ignore_unsupported_files,
        )

    def _normalize_diagnostic_file_entry(self, entry: str) -> tuple[str | None, DroppedLocationReason | None]:
        """
        Idempotently normalize a ``failed_files`` / ``skipped_files`` entry (either a ``file://`` URI
        or an already-normalized workspace-relative / cross-drive workspace path).
        """
        if not isinstance(entry, str) or not entry:
            return None, "invalid_item"
        lowered = entry.lower()
        if lowered.startswith("file://"):
            _abs, rel_path, drop_reason = self._normalize_workspace_file_uri(entry, require_exists=False)
            return rel_path, drop_reason
        if lowered.startswith("file:"):
            return None, "invalid_item"
        parsed = urlparse(entry)
        # Reject non-file URI schemes (len > 1 avoids misclassifying Windows drive letters like "C:\...")
        if parsed.scheme and len(parsed.scheme) > 1:
            return None, "invalid_item"

        if os.path.isabs(entry) or self._extract_unc_authority(entry) is not None:
            abs_candidate = entry
        else:
            abs_candidate = os.path.normpath(os.path.join(self.repository_root_path, entry))
        _abs, rel_path, drop_reason = self._normalize_workspace_abs_path(abs_candidate, require_exists=False)
        return rel_path, drop_reason

    def _sanitize_reference_reason_text(self, text: str) -> str:
        """
        Rewrite allowed in-workspace ``file://`` URIs and quoted absolute paths embedded inside
        reference reasons to repository-relative paths, and redact disallowed paths/URIs.
        """
        if not text:
            return text

        def _replace_file_uri(match: re.Match[str]) -> str:
            raw = match.group(0)
            trimmed = raw.rstrip(".,;:")
            suffix = raw[len(trimmed) :]
            _abs, rel_path, drop_reason = self._normalize_workspace_file_uri(trimmed, require_exists=False)
            replacement = rel_path if drop_reason is None and rel_path is not None else "<redacted_path>"
            return f"{replacement}{suffix}"

        def _replace_opaque_file_uri(match: re.Match[str]) -> str:
            raw = match.group(0)
            trimmed = raw.rstrip(".,;:")
            suffix = raw[len(trimmed) :]
            return f"<redacted_path>{suffix}"

        def _replace_quoted_abs_path(match: re.Match[str]) -> str:
            quote = match.group(1)
            raw_path = match.group(2)
            _abs, rel_path, drop_reason = self._normalize_workspace_abs_path(raw_path, require_exists=False)
            replacement = rel_path if drop_reason is None and rel_path is not None else "<redacted_path>"
            return f"{quote}{replacement}{quote}"

        sanitized = self._REASON_FILE_URI_RE.sub(_replace_file_uri, text)
        sanitized = self._REASON_OPAQUE_FILE_URI_RE.sub(_replace_opaque_file_uri, sanitized)
        sanitized = self._REASON_QUOTED_ABS_PATH_RE.sub(_replace_quoted_abs_path, sanitized)
        return sanitized

    @classmethod
    def _reconstruct_partial_reference_reason(cls, coverage: ReferenceCoverage) -> str:
        """Summarize admitted diagnostics and drop counts without disclosing rejected details."""
        parts: list[str] = []
        if summary := cls._summarize_dropped_locations(coverage.dropped_locations):
            parts.append(summary)
        if coverage.dropped_diagnostics:
            parts.append(f"Dropped {len(coverage.dropped_diagnostics)} reference diagnostic(s) during SolidLSP normalization.")
        if coverage.failed_files:
            parts.append(f"{len(coverage.failed_files)} file(s) failed to index.")
        if coverage.skipped_files:
            parts.append(f"{len(coverage.skipped_files)} file(s) skipped due to size limits.")
        if coverage.unresolved_candidates:
            parts.append(f"{len(coverage.unresolved_candidates)} candidate reference(s) unresolved or ambiguous.")
        return " ".join(parts) if parts else "Reference search is partial."

    def _normalize_reference_locations_result_metadata(
        self,
        ref_result: ReferenceLocationsResult,
    ) -> ReferenceLocationsResult:
        """
        Central, idempotent containment and reason sanitization for ``unresolved_candidates``,
        ``failed_files``, and ``skipped_files`` across all language servers.
        """
        coverage = ref_result.coverage
        reason = self._sanitize_reference_reason_text(coverage.reason) if coverage.reason else coverage.reason
        if not coverage.unresolved_candidates and not coverage.failed_files and not coverage.skipped_files:
            if reason != coverage.reason:
                return dataclasses.replace(ref_result, coverage=dataclasses.replace(coverage, reason=reason))
            return ref_result

        new_drops: list[DroppedNavigationDiagnostic] = []
        retained_candidates: list[NavigationUnresolvedCandidate] = []
        for cand in coverage.unresolved_candidates:
            if cand.relative_path is not None:
                rel_path, drop_reason = self._normalize_diagnostic_file_entry(cand.relative_path)
                if drop_reason is None and rel_path is not None:
                    # Also enforce existence when verifying already-relativized candidates
                    abs_check = rel_path if os.path.isabs(rel_path) else os.path.normpath(os.path.join(self.repository_root_path, rel_path))
                    _abs, rel_path, drop_reason = self._normalize_workspace_abs_path(abs_check, require_exists=True)
            else:
                _abs, rel_path, drop_reason = self._normalize_workspace_file_uri(cand.uri, require_exists=True)
            if drop_reason is not None or rel_path is None:
                new_drops.append(DroppedNavigationDiagnostic(kind="unresolved_candidates", reason=drop_reason or "invalid_item"))
                continue
            retained_candidates.append(
                dataclasses.replace(cand, relative_path=rel_path, reason=self._sanitize_reference_reason_text(cand.reason))
            )

        retained_failed: list[str] = []
        seen_failed: set[str] = set()
        for entry in coverage.failed_files:
            rel_path, drop_reason = self._normalize_diagnostic_file_entry(entry)
            if drop_reason is not None or rel_path is None:
                new_drops.append(DroppedNavigationDiagnostic(kind="failed_files", reason=drop_reason or "invalid_item"))
                continue
            key = os.path.normcase(rel_path)
            if key not in seen_failed:
                seen_failed.add(key)
                retained_failed.append(rel_path)

        retained_skipped: list[str] = []
        seen_skipped: set[str] = set()
        for entry in coverage.skipped_files:
            rel_path, drop_reason = self._normalize_diagnostic_file_entry(entry)
            if drop_reason is not None or rel_path is None:
                new_drops.append(DroppedNavigationDiagnostic(kind="skipped_files", reason=drop_reason or "invalid_item"))
                continue
            key = os.path.normcase(rel_path)
            if key not in seen_skipped:
                seen_skipped.add(key)
                retained_skipped.append(rel_path)

        # preserve analysis causes independently of local admission
        normalized = dataclasses.replace(
            coverage,
            reason=reason,
            failed_files=tuple(retained_failed),
            skipped_files=tuple(retained_skipped),
            unresolved_candidates=tuple(retained_candidates),
            dropped_diagnostics=(*coverage.dropped_diagnostics, *new_drops),
        )
        if normalized.status == "partial" and not normalized.coverage_causes and (new_drops or reason is None):
            normalized = dataclasses.replace(normalized, reason=self._reconstruct_partial_reference_reason(normalized))
        return ref_result if normalized == coverage else dataclasses.replace(ref_result, coverage=normalized)

    @staticmethod
    def _summarize_dropped_locations(dropped_locations: Sequence[DroppedReferenceLocation], *, kind_label: str = "reference") -> str | None:
        """Summarize excluded locations without disclosing their paths."""
        if not dropped_locations:
            return None

        counts_by_reason: dict[str, int] = defaultdict(int)
        for dropped in dropped_locations:
            counts_by_reason[dropped.reason] += 1
        breakdown = ", ".join(f"{drop_reason}={count}" for drop_reason, count in sorted(counts_by_reason.items()))
        return f"Dropped {len(dropped_locations)} {kind_label} location(s) during SolidLSP normalization ({breakdown})."

    @classmethod
    def _merge_reference_results(
        cls,
        results: Sequence[ReferenceLocationsResult],
        merged_locations: list[ls_types.Location],
        *,
        extra_dropped: Sequence[DroppedReferenceLocation] = (),
        extra_partial_reasons: Sequence[str] = (),
        symbol_scope: ReferenceSymbolScope = "workspace",
    ) -> ReferenceLocationsResult:
        """Merge multiple :class:`ReferenceLocationsResult` payloads while preserving worst status and diagnostics."""
        coverages = [result.coverage for result in results]
        status_rank: dict[ReferenceCompletenessStatus, int] = {"complete": 0, "partial": 1, "unsupported": 2}
        worst_status = max((coverage.status for coverage in coverages), key=status_rank.__getitem__, default="complete")
        if extra_partial_reasons and worst_status == "complete":
            worst_status = "partial"

        reasons = [coverage.reason for coverage in coverages if coverage.reason]
        reasons.extend(reason for reason in extra_partial_reasons if reason)
        if worst_status != "unsupported" and (summary := cls._summarize_dropped_locations(extra_dropped)):
            reasons.append(summary)

        return ReferenceLocationsResult(
            locations=merged_locations,
            coverage=ReferenceCoverage(
                status=worst_status,
                reason="; ".join(reasons) or None,
                symbol_scope=symbol_scope,
                failed_files=tuple(dict.fromkeys(path for coverage in coverages for path in coverage.failed_files)),
                skipped_files=tuple(dict.fromkeys(path for coverage in coverages for path in coverage.skipped_files)),
                unresolved_candidates=tuple(candidate for coverage in coverages for candidate in coverage.unresolved_candidates),
                unresolved_owners=tuple(owner for coverage in coverages for owner in coverage.unresolved_owners),
                coverage_causes=tuple(dict.fromkeys(cause for coverage in coverages for cause in coverage.coverage_causes)),
                dropped_diagnostics=tuple(d for coverage in coverages for d in coverage.dropped_diagnostics),
                dropped_locations=tuple(d for coverage in coverages for d in coverage.dropped_locations) + tuple(extra_dropped),
            ),
        )

    def request_references(self, relative_file_path: str, line: int, column: int) -> list[ls_types.Location]:
        """
        Raise a [textDocument/references](https://microsoft.github.io/language-server-protocol/specifications/lsp/3.17/specification/#textDocument_references) request to the Language Server
        to find references to the symbol at the given line and column in the given file. Wait for the response and return the result.
        Filters out references located in ignored directories.

        :param relative_file_path: The relative path of the file that has the symbol for which references should be looked up
        :param line: The line number of the symbol
        :param column: The column number of the symbol

        :return: A list of locations where the symbol is referenced (excluding ignored directories)
        """
        request = self.ReferencesLocationRequest(self, relative_file_path, line, column)
        return request.execute()

    @classmethod
    def _normalized_reference_locations(
        cls, locations: list[ls_types.Location], dropped: Sequence[DroppedReferenceLocation]
    ) -> ReferenceLocationsResult:
        """Collect retained locations and the evidence of local filtering."""
        return ReferenceLocationsResult(
            locations=locations,
            coverage=ReferenceCoverage(reason=cls._summarize_dropped_locations(dropped), dropped_locations=tuple(dropped)),
        )

    def _execute_references_request_with_status(self, relative_file_path: str, line: int, column: int) -> ReferenceLocationsResult:
        request = self.ReferencesLocationRequest(self, relative_file_path, line, column)
        locations = request.execute()
        return self._normalized_reference_locations(locations, request.dropped_locations)

    def request_references_with_status(self, relative_file_path: str, line: int, column: int) -> ReferenceLocationsResult:
        """
        Like :meth:`request_references`, but returns a :class:`ReferenceLocationsResult` carrying
        tri-state completeness status and dropped-location accounting.
        """
        if "request_references" in self.__dict__:
            locations = self.request_references(relative_file_path, line, column)
            return ReferenceLocationsResult(locations=locations)

        if (
            type(self).request_references is SolidLanguageServer.request_references
            or type(self).request_references_with_status is not SolidLanguageServer.request_references_with_status
        ):
            return self._execute_references_request_with_status(relative_file_path, line, column)

        locations = self.request_references(relative_file_path, line, column)
        return ReferenceLocationsResult(
            locations=locations,
            coverage=ReferenceCoverage(
                status="partial",
                reason=(
                    f"{type(self).__name__} overrides request_references() without implementing "
                    "request_references_with_status(); reference completeness cannot be verified."
                ),
            ),
        )

    def retrieve_full_file_content(self, file_path: str) -> str:
        """
        Retrieve the full content of the given file.
        """
        if os.path.isabs(file_path):
            file_path = os.path.relpath(file_path, self.repository_root_path)
        with self.open_file(file_path) as file_data:
            return file_data.contents

    def retrieve_content_around_line(
        self, relative_file_path: str, line: int, context_lines_before: int = 0, context_lines_after: int = 0
    ) -> MatchedConsecutiveLines:
        """
        Retrieve the content of the given file around the given line.

        :param relative_file_path: The relative path of the file to retrieve the content from
        :param line: The line number to retrieve the content around
        :param context_lines_before: The number of lines to retrieve before the given line
        :param context_lines_after: The number of lines to retrieve after the given line

        :return MatchedConsecutiveLines: A container with the desired lines.
        """
        with self.open_file(relative_file_path) as file_data:
            file_contents = file_data.contents
        return MatchedConsecutiveLines.from_file_contents(
            file_contents,
            line=line,
            context_lines_before=context_lines_before,
            context_lines_after=context_lines_after,
            source_file_path=relative_file_path,
        )

    def request_completions(
        self, relative_file_path: str, line: int, column: int, allow_incomplete: bool = False
    ) -> list[ls_types.CompletionItem]:
        """
        Raise a [textDocument/completion](https://microsoft.github.io/language-server-protocol/specifications/lsp/3.17/specification/#textDocument_completion) request to the Language Server
        to find completions at the given line and column in the given file. Wait for the response and return the result.

        :param relative_file_path: The relative path of the file that has the symbol for which completions should be looked up
        :param line: The line number of the symbol
        :param column: The column number of the symbol

        :return: A list of completions
        """
        with self.open_file(relative_file_path) as open_file_buffer:
            completion_params: LSPTypes.CompletionParams = {
                "position": {"line": line, "character": column},
                "textDocument": {"uri": self._buffer_uri_or_fallback(open_file_buffer, self._resolve_file_uri(relative_file_path))},
                "context": {"triggerKind": LSPTypes.CompletionTriggerKind.Invoked},
            }
            response: list[LSPTypes.CompletionItem] | LSPTypes.CompletionList | None = None

            for _ in range(30):
                response = self.server.send.completion(completion_params)
                if isinstance(response, list):
                    response = {"items": response, "isIncomplete": False}
                if response is None or not response["isIncomplete"]:
                    break

            # TODO: Understand how to appropriately handle `isIncomplete`
            if response is None or (response["isIncomplete"] and not allow_incomplete):
                return []

            if "items" in response:
                response = response["items"]

            response = cast(list[LSPTypes.CompletionItem], response)

            # TODO: Handle the case when the completion is a keyword
            items = [item for item in response if item["kind"] != LSPTypes.CompletionItemKind.Keyword]

            completions_list: list[ls_types.CompletionItem] = []

            for item in items:
                assert "insertText" in item or "textEdit" in item
                assert "kind" in item
                completion_item = {}
                if "detail" in item:
                    completion_item["detail"] = item["detail"]

                if "label" in item:
                    completion_item["completionText"] = item["label"]
                    completion_item["kind"] = item["kind"]
                elif "insertText" in item:
                    completion_item["completionText"] = item["insertText"]
                    completion_item["kind"] = item["kind"]
                elif "textEdit" in item and "newText" in item["textEdit"]:
                    completion_item["completionText"] = item["textEdit"]["newText"]
                    completion_item["kind"] = item["kind"]
                elif "textEdit" in item and "range" in item["textEdit"]:
                    new_dot_lineno, new_dot_colno = (
                        completion_params["position"]["line"],
                        completion_params["position"]["character"],
                    )
                    assert all(
                        (
                            item["textEdit"]["range"]["start"]["line"] == new_dot_lineno,
                            item["textEdit"]["range"]["start"]["character"] == new_dot_colno,
                            item["textEdit"]["range"]["start"]["line"] == item["textEdit"]["range"]["end"]["line"],
                            item["textEdit"]["range"]["start"]["character"] == item["textEdit"]["range"]["end"]["character"],
                        )
                    )

                    completion_item["completionText"] = item["textEdit"]["newText"]
                    completion_item["kind"] = item["kind"]
                elif "textEdit" in item and "insert" in item["textEdit"]:
                    assert False
                else:
                    assert False

                completion_item = ls_types.CompletionItem(**completion_item)  # type: ignore
                completions_list.append(completion_item)

            return [json.loads(json_repr) for json_repr in set(json.dumps(item, sort_keys=True) for item in completions_list)]

    @staticmethod
    def _document_symbols_cache_key(relative_file_path: str) -> str:
        """Return a platform-independent cache key for a relative source path."""
        return RelativePathCache.normalise_relative_path(relative_file_path)

    def _get_raw_document_symbols(
        self, relative_file_path: str, file_data: LSPFileBuffer | None
    ) -> list[SymbolInformation] | list[DocumentSymbol] | None:
        """
        Gets the raw document symbols for the given file, either from the cache or by querying the language server.

        :param relative_file_path: the relative path of the file for which to retrieve the raw document symbols.
        :param file_data: the file data buffer, if already opened. If None, the file will be opened in this method.
        :return: the list of root symbols in the file
        """
        relative_file_path = self._document_symbols_cache_key(relative_file_path)
        with self._open_file_context(relative_file_path, file_buffer=file_data, open_in_ls=False) as fd:
            # check for cached result
            content_hash = fd.content_hash
            response = self._raw_document_symbols_cache.get_value(relative_file_path, content_hash)
            if response is not None:
                return response

            # no cached result, sync buffer before querying so hash and LS text match
            self.ensure_buffer_open_in_ls(fd)
            synced_hash = fd.content_hash
            cached_after_sync = self._raw_document_symbols_cache.get_value(relative_file_path, synced_hash)
            if cached_after_sync is not None:
                return cached_after_sync

            response = self._request_raw_document_symbols(relative_file_path, file_data=fd)

            # Only cache non-empty results whose buffer stayed unchanged across the request.
            if response and fd.content_hash == synced_hash and not (isinstance(fd, LSPFileBuffer) and fd._needs_ls_sync):
                self._raw_document_symbols_cache.put(relative_file_path, synced_hash, response)

            return response

    def _request_raw_document_symbols(
        self, relative_file_path: str, file_data: LSPFileBuffer | None
    ) -> list[SymbolInformation] | list[DocumentSymbol] | None:
        """
        Sends a [documentSymbol](https://microsoft.github.io/language-server-protocol/specifications/lsp/3.17/specification/#textDocument_documentSymbol)
        request to the language server to find symbols in the given file.
        The returned symbols are considered "raw document symbols" (in contrast to processed symbols returned by `request_document_symbols`).

        NOTE: This method can be overridden in subclasses to post-process the raw results.
              When doing so after the initial implementation, be sure to update the init parameter `cache_version_raw_document_symbols`
              to a different version (add 1) to ensure that all caches are invalidated appropriately.
              IMPORTANT: Since rebuilding the raw document symbol cache from the language server results
              is potentially expensive, prefer overriding the `_build_document_symbols_from_raw_symbols` method
              if the post-processing can also be done on the processed/high-level symbols.
              For symbol name normalization, override `_normalize_symbol_name` instead.

        :param relative_file_path: the relative path of the file that has the symbols.
        :param file_data: the file data buffer, if already opened. If None, the file will be opened in this method.
        :return: the list of root symbols in the file.
        """
        with self._open_file_context(relative_file_path, file_buffer=file_data) as fb:
            log.debug(f"Requesting document symbols for {relative_file_path} from the Language Server")
            response = self.server.send.document_symbol(
                {"textDocument": {"uri": self._buffer_uri_or_fallback(fb, self._resolve_file_uri(relative_file_path))}}
            )
            return response

    def _normalize_symbol_name(self, symbol: RawDocumentSymbol, relative_file_path: str) -> str:
        """
        Normalizes the name of the given symbol, e.g. by removing parameter lists from method symbols.

        Override this method in subclasses to implement language-specific normalization logic.
        NOTE: When changing the override of this method after the initial LS implementation,
              be sure to also override `_document_symbols_cache_fingerprint` in order to ensure that
              the caches are invalidated appropriately.
        NOTE: The returned name must not contain '/', which separates the components of a name path
              (see :class:`serena.symbol.NamePathMatcher`). A symbol whose name contains it cannot be
              addressed by any tool taking an exact name path, not even via the name path that is
              reported for the symbol itself. Language servers that identify symbols in such a way
              (e.g. Erlang language servers, which may report functions as `name/arity`) must substitute another
              character here.

        :param symbol: the symbol
        :param relative_file_path: the relative path of the file the symbol is located in
        :return: the normalized name of the symbol
        """
        # the default implementation does not change the name
        return symbol["name"]

    def request_document_symbols(self, relative_file_path: str, file_buffer: LSPFileBuffer | None = None) -> DocumentSymbols:
        """
        Retrieves the collection of symbols in the given file.

        :param relative_file_path: The relative path of the file that has the symbols
        :param file_buffer: an optional file buffer if the file is already opened.
        :return: the collection of symbols in the file.
            All contained symbols will have a location, children, and a parent attribute,
            where the parent attribute is None for root symbols.
            Note that this is slightly different from the call to request_full_symbol_tree,
            where the parent attribute will be the file symbol which in turn may have a package symbol as parent.
            If you need a symbol tree that contains file symbols as well, you should use `request_full_symbol_tree` instead.
        """
        relative_file_path = self._document_symbols_cache_key(relative_file_path)
        with self._open_file_context(relative_file_path, file_buffer, open_in_ls=False) as file_data:
            # check if the desired result is cached
            content_hash = file_data.content_hash
            document_symbols = self._document_symbols_cache.get_value(relative_file_path, content_hash)
            if document_symbols is not None:
                return document_symbols

            # no cached result: sync buffer before querying so hash matches returned symbols
            self.ensure_buffer_open_in_ls(file_data)
            synced_hash = file_data.content_hash
            cached_after_sync = self._document_symbols_cache.get_value(relative_file_path, synced_hash)
            if cached_after_sync is not None:
                return cached_after_sync

            document_symbols = self._build_document_symbols_from_raw_symbols(relative_file_path, file_buffer=file_data)

            # update cache only when non-empty and buffer content did not drift during the request
            if (
                document_symbols.root_symbols
                and file_data.content_hash == synced_hash
                and not (isinstance(file_data, LSPFileBuffer) and file_data._needs_ls_sync)
            ):
                self._document_symbols_cache.put(relative_file_path, synced_hash, document_symbols)

            return document_symbols

    def _build_document_symbols_from_raw_symbols(self, relative_file_path: str, file_buffer: LSPFileBuffer) -> DocumentSymbols:
        """
        Requests the raw symbols from the language server and builds the collection of (high-level) symbols from them.

        NOTE: This method can be overridden in subclasses to post-process the results.
              When doing so after the initial LS implementation, be sure to also override `_document_symbols_cache_fingerprint`
              to ensure that the caches are invalidated appropriately.
              DO NOT override this method to modify symbol names; override `_normalize_symbol_name` instead.

        :param relative_file_path: the relative path of the file
        :param file_buffer: file buffer of the file
        :return: the collection of symbols in the file.
        """
        root_symbols = self._get_raw_document_symbols(relative_file_path, file_data=file_buffer)

        if root_symbols is None:
            log.warning(
                f"Received None response from the Language Server for document symbols in {relative_file_path}. "
                f"This means the language server can't understand this file (possibly due to syntax errors). It may also be due to a bug or misconfiguration of the LS. "
                f"Returning empty list",
            )
            return DocumentSymbols([])

        assert isinstance(root_symbols, list), f"Unexpected response from Language Server: {root_symbols}"
        log.debug("Received %d root symbols for %s from the language server", len(root_symbols), relative_file_path)

        body_factory = SymbolBodyFactory(file_buffer)

        def convert_to_unified_symbol(original_symbol_dict: RawDocumentSymbol, normalized_name: str) -> ls_types.UnifiedSymbolInformation:
            """
            Converts the given symbol dictionary to the unified representation, ensuring
            that all required fields are present (except 'children' which is handled separately)
            without mutating cached raw symbol dictionaries in place.

            :param original_symbol_dict: the item to augment
            :param normalized_name: the normalized symbol name to assign on the new dict
            :return: the augmented item (new object)
            """
            # noinspection PyInvalidCast
            item = cast(ls_types.UnifiedSymbolInformation, dict(original_symbol_dict))
            item["name"] = normalized_name
            absolute_path = os.path.join(self.repository_root_path, relative_file_path)

            # handle missing location and path entries without mutating cached raw dicts
            if "location" not in item:
                uri = pathlib.Path(absolute_path).as_uri()
                assert "range" in item
                tree_location = ls_types.Location(
                    uri=uri,
                    range=item["range"],
                    absolutePath=absolute_path,
                    relativePath=relative_file_path,
                )
                item["location"] = tree_location
            else:
                location = cast(ls_types.Location, dict(item["location"]))
                if "absolutePath" not in location:
                    location["absolutePath"] = absolute_path
                if "relativePath" not in location:
                    location["relativePath"] = relative_file_path
                item["location"] = location

            item["body"] = self.create_symbol_body(item, factory=body_factory)

            # handle missing selectionRange
            if "selectionRange" not in item:
                if "range" in item:
                    item["selectionRange"] = item["range"]
                else:
                    item["selectionRange"] = item["location"]["range"]

            return item

        def convert_symbols_with_common_parent(
            symbols: list[DocumentSymbol] | list[SymbolInformation],
            parent: ls_types.UnifiedSymbolInformation | None,
        ) -> list[ls_types.UnifiedSymbolInformation]:
            """
            Converts the given symbols into UnifiedSymbolInformation with proper parent-child relationships,
            adding overload indices for symbols with the same name under the same parent.
            """
            # apply name normalization and count occurrences of each symbol name without mutating raw cache entries
            total_name_counts: dict[str, int] = defaultdict(lambda: 0)
            normalized_names: list[str] = []
            for symbol in symbols:
                name = self._normalize_symbol_name(symbol, relative_file_path=relative_file_path)
                normalized_names.append(name)
                total_name_counts[name] += 1

            # convert symbols to the unified representation and
            #  * add overload indices where necessary
            #  * ensure that the "parent" field is set correctly
            name_counts: dict[str, int] = defaultdict(lambda: 0)
            unified_symbols = []
            for symbol, normalized_name in zip(symbols, normalized_names, strict=True):
                usymbol = convert_to_unified_symbol(symbol, normalized_name)
                if total_name_counts[usymbol["name"]] > 1:
                    usymbol["overload_idx"] = name_counts[usymbol["name"]]
                name_counts[usymbol["name"]] += 1
                usymbol["parent"] = parent
                if "children" in usymbol:
                    usymbol["children"] = convert_symbols_with_common_parent(usymbol["children"], usymbol)  # type: ignore
                else:
                    usymbol["children"] = []
                unified_symbols.append(usymbol)
            return unified_symbols

        unified_root_symbols = convert_symbols_with_common_parent(root_symbols, None)
        document_symbols = DocumentSymbols(unified_root_symbols)

        return document_symbols

    def request_full_symbol_tree(self, within_relative_path: str | None = None) -> list[ls_types.UnifiedSymbolInformation]:
        """
        Will go through all files in the project or within a relative path and build a tree of symbols.
        Note: this may be slow the first time it is called, especially if `within_relative_path` is not used to restrict the search.

        For each file, a symbol of kind File (2) will be created. For directories, a symbol of kind Package (4) will be created.
        All symbols will have a children attribute, thereby representing the tree structure of all symbols in the project
        that are within the repository.
        All symbols except the root packages will have a parent attribute.
        Will ignore directories starting with '.', language-specific defaults
        and user-configured directories (e.g. from .gitignore).
        Ignore rules apply to unresolved paths. Discovered symbolic links are followed only in trusted projects.

        :param within_relative_path: pass a relative path to only consider symbols within this path.
            If a file is passed, only the symbols within this file will be considered.
            If a directory is passed, all files within this directory will be considered.
        :return: A list of root symbols representing the top-level packages/modules in the project.
        """
        all_relative_file_paths: set[str] | None = None
        visited_real_dirs: set[str] = set()
        resolved_repo_root = os.path.realpath(self.repository_root_path)

        def _rel_to_repo_root(abs_target: str) -> str | None:
            for root in (self.repository_root_path, resolved_repo_root):
                try:
                    rel = os.path.relpath(abs_target, root)
                except ValueError:
                    continue
                if not PathUtils.has_parent_segment(rel):
                    return rel
            return None

        # Helper function to recursively process directories
        def process_directory(abs_dir_path: str) -> list[ls_types.UnifiedSymbolInformation]:
            real_dir = os.path.normcase(os.path.realpath(abs_dir_path))
            if real_dir in visited_real_dirs:
                return []
            visited_real_dirs.add(real_dir)

            rel_dir_path = _rel_to_repo_root(abs_dir_path)
            if rel_dir_path and rel_dir_path != "." and self.is_ignored_path(rel_dir_path):
                log.debug("Skipping directory: %s (because it should be ignored)", rel_dir_path)
                return []

            result = []
            try:
                with os.scandir(abs_dir_path) as entries_iter:
                    contained_dir_or_file_entries = list(entries_iter)
            except OSError:
                return []

            # Create package symbol for directory
            package_symbol = ls_types.UnifiedSymbolInformation(
                name=os.path.basename(abs_dir_path),
                kind=ls_types.SymbolKind.Package,
                location=ls_types.Location(
                    uri=str(pathlib.Path(abs_dir_path).as_uri()),
                    range={"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 0}},
                    absolutePath=str(abs_dir_path),
                    relativePath=rel_dir_path if rel_dir_path is not None else os.path.relpath(abs_dir_path, self.repository_root_path),
                ),
                children=[],
            )
            result.append(package_symbol)

            for contained_dir_or_file_entry in contained_dir_or_file_entries:
                # skip symbolic links and Windows NTFS junctions during discovery in untrusted projects
                if not self.config.is_project_trusted and is_symlink_or_junction(contained_dir_or_file_entry):
                    continue

                contained_dir_or_file_name = contained_dir_or_file_entry.name
                contained_dir_or_file_abs_path = contained_dir_or_file_entry.path

                # obtain relative path (falling back to resolved repo root when root itself contains OS symlinks)
                contained_dir_or_file_rel_path = _rel_to_repo_root(contained_dir_or_file_abs_path)
                if contained_dir_or_file_rel_path is None:
                    log.warning(
                        "Skipping path %s; likely outside of the repository root %s",
                        contained_dir_or_file_abs_path,
                        self.repository_root_path,
                    )
                    continue

                is_dir = contained_dir_or_file_entry.is_dir()
                if self.is_ignored_path(
                    contained_dir_or_file_rel_path, dir_entry=contained_dir_or_file_entry, check_path_for_ignored_dirnames=is_dir
                ):
                    log.debug("Skipping item: %s (because it should be ignored)", contained_dir_or_file_rel_path)
                    continue

                if is_dir:
                    child_symbols = process_directory(contained_dir_or_file_abs_path)
                    package_symbol["children"].extend(child_symbols)
                    for child in child_symbols:
                        child["parent"] = package_symbol

                elif contained_dir_or_file_entry.is_file():
                    if all_relative_file_paths is not None:
                        all_relative_file_paths.add(contained_dir_or_file_rel_path)

                    with self._open_file_context(contained_dir_or_file_rel_path, open_in_ls=False) as file_data:
                        document_symbols = self.request_document_symbols(contained_dir_or_file_rel_path, file_data)

                        # clone the document symbol tree and relink descendant parent pointers so linking
                        # root symbols to file_symbol never mutates cached symbols or breaks iter_ancestors()
                        def _clone_symbol_tree(
                            sym: ls_types.UnifiedSymbolInformation,
                            parent: ls_types.UnifiedSymbolInformation,
                        ) -> ls_types.UnifiedSymbolInformation:
                            cloned = sym.copy()
                            cloned["parent"] = parent
                            cloned["children"] = [_clone_symbol_tree(c, cloned) for c in sym.get("children", [])]
                            return cloned

                        # Create file symbol, link with children
                        file_range = self._get_range_from_file_content(file_data.contents)
                        file_symbol = ls_types.UnifiedSymbolInformation(
                            name=os.path.splitext(contained_dir_or_file_name)[0],
                            kind=ls_types.SymbolKind.File,
                            range=file_range,
                            selectionRange=file_range,
                            location=ls_types.Location(
                                uri=str(pathlib.Path(contained_dir_or_file_abs_path).as_uri()),
                                range=file_range,
                                absolutePath=str(contained_dir_or_file_abs_path),
                                relativePath=contained_dir_or_file_rel_path,
                            ),
                            children=[],
                            parent=package_symbol,
                        )
                        file_symbol["children"] = [_clone_symbol_tree(r, file_symbol) for r in document_symbols.root_symbols]

                    # Link file symbol with package
                    package_symbol["children"].append(file_symbol)

            return result

        if within_relative_path:
            within_abs_path = str(self._resolve_workspace_relative_path(within_relative_path))
            if not os.path.exists(within_abs_path):
                raise FileNotFoundError(f"File or directory not found: {within_abs_path}")
            if self.is_ignored_path(within_relative_path):
                raise ValueError(f"Explicitly requested symbols in '{within_relative_path}' while the path is ignored")
            if os.path.isfile(within_abs_path):
                root_nodes = self.request_document_symbols(within_relative_path).root_symbols
                return root_nodes
            else:
                self.PathWorkspaceStatus.from_abs_resolved_path(Path(within_abs_path).resolve(), self).check_within_workspace_or_raise()
                return process_directory(within_abs_path)
        else:
            all_relative_file_paths = set()
            full_result = []
            for root in self.config.get_absolute_workspace_folders(self.repository_root_path):
                full_result.extend(process_directory(root))

            # prune cache entries based on the files that were actually discovered during the traversal
            self._document_symbols_cache.prune_stale_entries(all_relative_file_paths)
            self._raw_document_symbols_cache.prune_stale_entries(all_relative_file_paths)

            return full_result

    @staticmethod
    def _get_range_from_file_content(file_content: str) -> ls_types.Range:
        """
        Get the LSP UTF-16 range for the given file.
        """
        lines = file_content.split("\n")
        end_line = len(lines) - 1
        end_column = TextUtils.codepoint_col_to_utf16_col(lines[-1], len(lines[-1]))
        return ls_types.Range(start=ls_types.Position(line=0, character=0), end=ls_types.Position(line=end_line, character=end_column))

    def request_dir_overview(self, relative_dir_path: str) -> dict[str, list[UnifiedSymbolInformation]]:
        """
        :return: A mapping of all relative paths analyzed to lists of top-level symbols in the corresponding file.
        """
        symbol_tree = self.request_full_symbol_tree(relative_dir_path)
        # Initialize result dictionary
        result: dict[str, list[UnifiedSymbolInformation]] = defaultdict(list)

        # Helper function to process a symbol and its children
        def process_symbol(symbol: ls_types.UnifiedSymbolInformation) -> None:
            if symbol["kind"] == ls_types.SymbolKind.File:
                # For file symbols, process their children (top-level symbols)
                for child in symbol["children"]:
                    # Handle cross-platform path resolution (fixes Docker/macOS path issues)
                    absolute_path = Path(child["location"]["absolutePath"]).resolve()
                    repository_root = Path(self.repository_root_path).resolve()

                    # Try pathlib first, fallback to alternative approach if paths are incompatible
                    try:
                        path = absolute_path.relative_to(repository_root)
                    except ValueError:
                        # If paths are from different roots (e.g., /workspaces vs /Users),
                        # use the relativePath from location if available, or extract from absolutePath
                        if "relativePath" in child["location"] and child["location"]["relativePath"]:
                            path = Path(child["location"]["relativePath"])
                        else:
                            # Extract relative path by finding common structure
                            # Example: /workspaces/.../test_repo/file.py -> test_repo/file.py
                            path_parts = absolute_path.parts

                            # Find the last common part or use a fallback
                            if "test_repo" in path_parts:
                                test_repo_idx = path_parts.index("test_repo")
                                path = Path(*path_parts[test_repo_idx:])
                            else:
                                # Last resort: use filename only
                                path = Path(absolute_path.name)
                    result[str(path)].append(child)
            # For package/directory symbols, process their children
            for child in symbol["children"]:
                process_symbol(child)

        # Process each root symbol
        for root in symbol_tree:
            process_symbol(root)
        return result

    def request_document_overview(self, relative_file_path: str) -> list[UnifiedSymbolInformation]:
        """
        :return: the top-level symbols in the given file.
        """
        return self.request_document_symbols(relative_file_path).root_symbols

    def request_overview(self, within_relative_path: str) -> dict[str, list[UnifiedSymbolInformation]]:
        """
        An overview of all symbols in the given file or directory.
        Raises a ValueError if a path to an ignored file is passed.

        :param within_relative_path: the relative path to the file or directory to get the overview of.
        :return: A mapping of all relative paths analyzed to lists of top-level symbols in the corresponding file.
        """
        abs_path = self._resolve_workspace_relative_path(within_relative_path)
        if not abs_path.exists():
            raise FileNotFoundError(f"File or directory not found: {abs_path}")

        if abs_path.is_file():
            if self.is_ignored_path(within_relative_path):
                raise ValueError(f"The explicitly passed file {within_relative_path} is ignored, not returning overview.")
            symbols_overview = self.request_document_overview(within_relative_path)
            return {within_relative_path: symbols_overview}
        else:
            return self.request_dir_overview(within_relative_path)

    def request_hover(
        self, relative_file_path: str, line: int, column: int, file_buffer: LSPFileBuffer | None = None
    ) -> ls_types.Hover | None:
        """
        Raise a [textDocument/hover](https://microsoft.github.io/language-server-protocol/specifications/lsp/3.17/specification/#textDocument_hover) request to the Language Server
        to find the hover information at the given line and column in the given file. Wait for the response and return the result.

        :param relative_file_path: The relative path of the file that has the hover information
        :param line: The line number of the symbol
        :param column: The column number of the symbol
        :param file_buffer: The file buffer to use for the request. If not provided, the file will be read from disk.
            Can be used for optimizing number of file reads in downstream code
        """
        with self._open_file_context(relative_file_path, file_buffer=file_buffer) as fb:
            return self._request_hover(fb, line, column)

    def request_hover_for_open_buffer(self, file_buffer: LSPFileBuffer, line: int, column: int) -> ls_types.Hover | None:
        """
        Sends a ``textDocument/hover`` request directly against an already-open
        :class:`LSPFileBuffer` without refreshing cached contents from disk or sending
        ``didOpen`` / ``didChange``.
        """
        if not self.server_started:
            log.error("request_hover_for_open_buffer called before Language Server started")
            raise SolidLSPException("Language Server not started")
        if not file_buffer.is_open_in_ls:
            return None
        return self._request_hover(file_buffer, line, column)

    def _request_hover(self, file_buffer: LSPFileBuffer, line: int, column: int) -> ls_types.Hover | None:
        """
        Performs the actual hover request.
        """
        response = self.server.send.hover(
            {
                "textDocument": {"uri": file_buffer.uri},
                "position": {
                    "line": line,
                    "character": column,
                },
            }
        )

        if response is None:
            return None

        assert isinstance(response, dict)
        contents = response.get("contents")
        if not contents:
            return None
        if isinstance(contents, dict) and not contents.get("value"):
            return None
        return ls_types.Hover(**response)  # type: ignore

    def request_signature_help(self, relative_file_path: str, line: int, column: int) -> ls_types.SignatureHelp | None:
        """
        Raise a [textDocument/signatureHelp](https://microsoft.github.io/language-server-protocol/specifications/lsp/3.17/specification/#textDocument_signatureHelp)
        request to the Language Server to find the signature help at the given line and column in the given file.
        Note: contrary to `hover`, this only returns something on the position of a *call* and not on a symbol definition.
        This means for Serena's purposes, this method is not particularly useful. The result is also fairly verbose (but well structured).

        :param relative_file_path: The relative path of the file that has the signature help
        :param line: The line number of the symbol
        :param column: The column number of the symbol

        :return None
        """
        with self.open_file(relative_file_path) as fb:
            response = self.server.send.signature_help(
                {
                    "textDocument": {"uri": self._buffer_uri_or_fallback(fb, self._resolve_file_uri(relative_file_path))},
                    "position": {
                        "line": line,
                        "character": column,
                    },
                }
            )

        if response is None:
            return None

        assert isinstance(response, dict)

        return ls_types.SignatureHelp(**response)  # type: ignore

    def create_symbol_body(
        self,
        symbol: ls_types.UnifiedSymbolInformation,
        factory: SymbolBodyFactory | None = None,
    ) -> SymbolBody:
        if factory is None:
            assert "relativePath" in symbol["location"]
            with self._open_file_context(symbol["location"]["relativePath"]) as f:  # type: ignore
                factory = SymbolBodyFactory(f)

        return factory.create_symbol_body(symbol)

    def request_referencing_symbols(
        self,
        relative_file_path: str,
        line: int,
        column: int,
        include_imports: bool = True,
        include_self: bool = False,
        include_body: bool = False,
        include_file_symbols: bool = False,
    ) -> list[ReferenceInSymbol]:
        """
        Finds all symbols that reference the symbol at the given location.
        This is similar to request_references but filters to only include symbols
        (functions, methods, classes, etc.) that reference the target symbol.

        :param relative_file_path: The relative path to the file.
        :param line: The 0-indexed line number.
        :param column: The 0-indexed column number.
        :param include_imports: whether to also include imports as references.
            Unfortunately, the LSP does not have an import type, so the references corresponding to imports
            will not be easily distinguishable from definitions.
        :param include_self: whether to include the references that is the "input symbol" itself.
            Only has an effect if the relative_file_path, line and column point to a symbol, for example a definition.
        :param include_body: whether to include the body of the symbols in the result.
        :param include_file_symbols: whether to include references that are file symbols. This
            is often a fallback mechanism for when the reference cannot be resolved to a symbol.
        :return: List of objects containing the symbol and the location of the reference.
        """
        return self.request_referencing_symbols_with_status(
            relative_file_path=relative_file_path,
            line=line,
            column=column,
            include_imports=include_imports,
            include_self=include_self,
            include_body=include_body,
            include_file_symbols=include_file_symbols,
        ).references

    def _project_authoritative_references_result(
        self,
        auth_result: AuthoritativeReferencesResult,
        *,
        include_file_symbols: bool,
    ) -> ReferencingSymbolsResult:
        """
        Projects an :class:`AuthoritativeReferencesResult` into a :class:`ReferencingSymbolsResult`
        using server-selected physical owners directly without client-side reconstruction.
        """
        references: list[ReferenceInSymbol] = []
        for occ in auth_result.occurrences:
            if occ.owner is None:
                continue
            if not include_file_symbols and occ.owner.entity_kind == "file":
                continue
            references.append(
                ReferenceInSymbol(
                    symbol=occ.owner.to_unified_symbol(),
                    line=occ.range.start.line,
                    character=occ.range.start.character,
                    source_snapshot=occ.source_snapshot,
                )
            )
        return ReferencingSymbolsResult(references=references, coverage=auth_result.coverage)

    def request_referencing_symbols_with_status(
        self,
        relative_file_path: str,
        line: int,
        column: int,
        include_imports: bool = True,
        include_self: bool = False,
        include_body: bool = False,
        include_file_symbols: bool = False,
    ) -> ReferencingSymbolsResult:
        """
        Like :meth:`request_referencing_symbols`, but preserves tri-state reference completeness
        metadata (including when ``locations`` is empty).
        """
        if not self.server_started:
            log.error("request_referencing_symbols called before Language Server started")
            raise SolidLSPException("Language Server not started")

        nav = self.get_authoritative_navigation()
        if isinstance(nav, AuthoritativeNavigation):
            snapshot, _view = nav.capture_source_view(relative_file_path)
            auth_result = nav.resolve_references(
                BoundPositionTarget(source=snapshot, position=NavigationPosition(line=line, character=column)),
                include_declaration=include_self,
                include_imports=include_imports,
                include_body=include_body,
            )
            return self._project_authoritative_references_result(
                auth_result,
                include_file_symbols=include_file_symbols,
            )

        # First, get all references and completeness metadata for the symbol
        ref_result = self._normalize_reference_locations_result_metadata(
            self.request_references_with_status(relative_file_path, line, column)
        )
        references = ref_result.locations

        incoming_symbol: ls_types.UnifiedSymbolInformation | None = None
        if not include_imports or include_self:
            try:
                incoming_symbol = self._request_symbol_at_location(relative_file_path, line, column, include_body=include_body)
            except Exception:
                incoming_symbol = None

        if not references:
            if include_self and incoming_symbol is not None:
                return ReferencingSymbolsResult(
                    references=[ReferenceInSymbol(symbol=incoming_symbol, line=line, character=column)],
                    coverage=ref_result.coverage,
                )
            return ReferencingSymbolsResult(references=[], coverage=ref_result.coverage)

        debug_enabled = log.isEnabledFor(logging.DEBUG)
        t0_loop = perf_counter() if debug_enabled else 0.0
        # For each reference, find the containing symbol
        result = []
        emitted_self = False
        for ref in references:
            ref_path = ref["relativePath"]
            assert ref_path is not None
            ref_line = ref["range"]["start"]["line"]
            ref_col = ref["range"]["start"]["character"]

            with self.open_file(ref_path) as file_data:
                body_factory = SymbolBodyFactory(file_data)

                # Get the containing symbol for this reference
                containing_symbol = self.request_containing_symbol(
                    ref_path, ref_line, ref_col, include_body=include_body, body_factory=body_factory
                )
                if containing_symbol is None:
                    # TODO: HORRIBLE HACK! I don't know how to do it better for now...
                    # THIS IS BOUND TO BREAK IN MANY CASES! IT IS ALSO SPECIFIC TO PYTHON!
                    # Background:
                    # When a variable is used to change something, like
                    #
                    # instance = MyClass()
                    # instance.status = "new status"
                    #
                    # we can't find the containing symbol for the reference to `status`
                    # since there is no container on the line of the reference
                    # The hack is to try to find a variable symbol in the containing module
                    # by using the text of the reference to find the variable name (In a very heuristic way)
                    # and then look for a symbol with that name and kind Variable
                    ref_text = file_data.contents.split("\n")[ref_line]
                    if "." in ref_text:
                        containing_symbol_name = ref_text.split(".")[0]
                        document_symbols = self.request_document_symbols(ref_path)
                        for symbol in document_symbols.iter_symbols():
                            if symbol["name"] == containing_symbol_name and symbol["kind"] == ls_types.SymbolKind.Variable:
                                containing_symbol = copy(symbol)
                                containing_symbol["location"] = ref
                                containing_symbol["range"] = ref["range"]
                                break

                # We failed retrieving the symbol, falling back to creating a file symbol
                if containing_symbol is None and include_file_symbols:
                    log.warning(f"Could not find containing symbol for {ref_path}:{ref_line}:{ref_col}. Returning file symbol instead")
                    fileRange = self._get_range_from_file_content(file_data.contents)
                    ref_abs_path = os.path.join(self.repository_root_path, ref_path)
                    if self._path_contains_dots(ref_path):
                        ref_abs_path = str(pathlib.Path(ref_abs_path).resolve())
                    location = ls_types.Location(
                        uri=self._resolve_file_uri(ref_path),
                        range=fileRange,
                        absolutePath=ref_abs_path,
                        relativePath=ref_path,
                    )
                    name = os.path.splitext(os.path.basename(ref_path))[0]

                    containing_symbol = ls_types.UnifiedSymbolInformation(
                        kind=ls_types.SymbolKind.File,
                        range=fileRange,
                        selectionRange=fileRange,
                        location=location,
                        name=name,
                        children=[],
                    )

                    if include_body:
                        containing_symbol["body"] = self.create_symbol_body(containing_symbol, factory=body_factory)

                if containing_symbol is None or (not include_file_symbols and containing_symbol["kind"] == ls_types.SymbolKind.File):
                    continue

                assert "location" in containing_symbol
                assert "selectionRange" in containing_symbol

                # Checking for self-reference
                containing_rel_path = containing_symbol["location"]["relativePath"]
                if (
                    containing_rel_path is not None
                    and Path(containing_rel_path) == Path(relative_file_path)
                    and containing_symbol["selectionRange"]["start"]["line"] == ref_line
                    and containing_symbol["selectionRange"]["start"]["character"] == ref_col
                ):
                    incoming_symbol = containing_symbol
                    if include_self:
                        emitted_self = True
                        result.append(ReferenceInSymbol(symbol=containing_symbol, line=ref_line, character=ref_col))
                        continue
                    log.debug(f"Found self-reference for {incoming_symbol['name']}, skipping it since {include_self=}")
                    continue

                # checking whether reference is an import
                # This is neither really safe nor elegant, but if we don't do it,
                # there is no way to distinguish between definitions and imports as import is not a symbol-type
                # and we get the type referenced symbol resulting from imports...
                # An import symbol is located at the reference itself, whereas a same-named symbol whose body
                # merely contains the reference (e.g. a caller) is not an import.
                selection_start = containing_symbol["selectionRange"]["start"]
                selection_end = containing_symbol["selectionRange"]["end"]
                if (
                    not include_imports
                    and incoming_symbol is not None
                    and containing_symbol["name"] == incoming_symbol["name"]
                    and containing_symbol["kind"] == incoming_symbol["kind"]
                    and (selection_start["line"], selection_start["character"])
                    <= (ref_line, ref_col)
                    <= (selection_end["line"], selection_end["character"])
                ):
                    log.debug(
                        f"Found import of referenced symbol {incoming_symbol['name']}"
                        f"in {containing_symbol['location']['relativePath']}, skipping"
                    )
                    continue

                result.append(ReferenceInSymbol(symbol=containing_symbol, line=ref_line, character=ref_col))

        if include_self and not emitted_self and incoming_symbol is not None:
            result.insert(0, ReferenceInSymbol(symbol=incoming_symbol, line=line, character=column))

        if debug_enabled:
            loop_elapsed_ms = (perf_counter() - t0_loop) * 1000
            unique_files = len({r.symbol["location"]["relativePath"] for r in result})
            log.debug(
                "perf: request_referencing_symbols path=%s loop_elapsed_ms=%.2f ref_count=%d result_count=%d unique_files=%d",
                relative_file_path,
                loop_elapsed_ms,
                len(references),
                len(result),
                unique_files,
            )

        return ReferencingSymbolsResult(references=result, coverage=ref_result.coverage)

    def request_containing_symbol(
        self,
        relative_file_path: str,
        line: int,
        column: int | None = None,
        strict: bool = False,
        include_body: bool = False,
        body_factory: SymbolBodyFactory | None = None,
    ) -> ls_types.UnifiedSymbolInformation | None:
        """
        Finds the first symbol containing the position for the given file.
        Container symbols are those with kinds corresponding to functions, methods, classes, structs
        and interfaces, as well as variables and constants (which may be one-liners, e.g. members
        of a Go ``const`` group).

        The method operates as follows:
          - Request the document symbols for the file.
          - Filter symbols to those that start at or before the given line.
          - From these, first look for symbols whose range contains the (line, column).
          - If one or more symbols contain the position, return the one with the greatest starting position
            (i.e. the innermost container).
          - If none (strictly) contain the position, return the symbol with the greatest starting position
            among those above the given line.
          - If no container candidates are found, return None.

        :param relative_file_path: The relative path to the file.
        :param line: The 0-indexed line number.
        :param column: The 0-indexed column (also called character). If not passed, the lookup will be based
            only on the line.
        :param strict: If True, the position must be strictly within the range of the symbol.
            Setting to True is useful for example for finding the parent of a symbol, as with strict=False,
            and the line pointing to a symbol itself, the containing symbol will be the symbol itself
            (and not the parent).
        :param include_body: Whether to include the body of the symbol in the result.
        :return: The container symbol (if found) or None.
        """
        with self.open_file(relative_file_path) as fb:
            absolute_file_path = str(fb.abs_path)
            lines = fb.split_lines()
            if line < 0 or line >= len(lines):
                return None
            if lines[line].strip() == "":
                log.error(f"Passing empty lines to request_container_symbol is currently not supported, {relative_file_path=}, {line=}")
                return None

        document_symbols = self.request_document_symbols(relative_file_path)
        file_uri = self._resolve_file_uri(relative_file_path)

        # normalize symbol locations on copies so shared cached DocumentSymbols are never mutated in place
        normalized_symbols: list[ls_types.UnifiedSymbolInformation] = []
        for symbol in document_symbols.iter_symbols():
            sym_copy = cast(ls_types.UnifiedSymbolInformation, dict(symbol))
            if "location" not in symbol:
                sym_range = symbol["range"]
                sym_copy["location"] = ls_types.Location(
                    uri=file_uri,
                    range=sym_range,
                    absolutePath=absolute_file_path,
                    relativePath=relative_file_path,
                )
            else:
                location = symbol["location"]
                assert "range" in location
                loc_copy = cast(ls_types.Location, dict(location))
                loc_copy["absolutePath"] = absolute_file_path
                loc_copy["relativePath"] = relative_file_path
                loc_copy["uri"] = file_uri
                sym_copy["location"] = loc_copy
            normalized_symbols.append(sym_copy)

        def is_position_in_range(line: int, range_d: ls_types.Range) -> bool:
            start = range_d["start"]
            end = range_d["end"]

            if strict:
                if column is None:
                    return end["line"] >= line > start["line"]
                if not (end["line"] >= line >= start["line"]):
                    return False
                if line == start["line"] and column <= start["character"]:
                    return False
                if line == end["line"] and column >= end["character"]:
                    return False
                return True

            if not (end["line"] >= line >= start["line"]):
                return False
            if column is not None:
                if line == start["line"] and column < start["character"]:
                    return False
                if line == end["line"] and column > end["character"]:
                    return False
            return True

        def is_multiline_container(s):
            return SymbolKind.is_container(s["kind"]) and s["location"]["range"]["start"]["line"] != s["location"]["range"]["end"]["line"]

        def is_variable_or_constant(s):
            return s["kind"] in {ls_types.SymbolKind.Variable, ls_types.SymbolKind.Constant}

        # Only consider containers that are not one-liners (otherwise we may get imports)
        # variables and constants are admitted even as one-liners (e.g. members of a Go const group)
        candidate_containers = [s for s in normalized_symbols if is_multiline_container(s) or is_variable_or_constant(s)]

        if not candidate_containers:
            return None

        # From the candidates, find those whose range contains the given position.
        containing_symbols = []
        for symbol in candidate_containers:
            s_range = symbol["location"]["range"]
            if not is_position_in_range(line, s_range):
                continue
            containing_symbols.append(symbol)

        if containing_symbols:
            # Return the innermost container (greatest start position, then smallest end position).
            containing_symbol = max(
                containing_symbols,
                key=lambda s: (
                    s["location"]["range"]["start"]["line"],
                    s["location"]["range"]["start"]["character"],
                    -s["location"]["range"]["end"]["line"],
                    -s["location"]["range"]["end"]["character"],
                ),
            )
            if include_body:
                containing_symbol["body"] = self.create_symbol_body(containing_symbol, factory=body_factory)
            return containing_symbol
        else:
            return None

    def request_container_of_symbol(
        self, symbol: ls_types.UnifiedSymbolInformation, include_body: bool = False
    ) -> ls_types.UnifiedSymbolInformation | None:
        """
        Finds the container of the given symbol if there is one. If the parent attribute is present, the parent is returned
        without further searching.

        :param symbol: The symbol to find the container of.
        :param include_body: whether to include the body of the symbol in the result.
        :return: The container of the given symbol or None if no container is found.
        """
        if "parent" in symbol:
            return symbol["parent"]
        assert "location" in symbol, f"Symbol {symbol} has no location and no parent attribute"
        return self.request_containing_symbol(
            symbol["location"]["relativePath"],  # type: ignore
            symbol["location"]["range"]["start"]["line"],
            symbol["location"]["range"]["start"]["character"],
            strict=True,
            include_body=include_body,
        )

    def _get_preferred_definition(self, definitions: list[ls_types.Location]) -> ls_types.Location:
        """
        Select the preferred definition from a list of definitions.

        When multiple definitions are returned (e.g., both source and type definitions),
        this method determines which one to use. The base implementation simply returns
        the first definition.

        Subclasses can override this method to implement language-specific preferences.
        For example, TypeScript/Vue servers may prefer source files over .d.ts type
        definition files.

        :param definitions: A non-empty list of definition locations.
        :return: The preferred definition location.
        """
        return definitions[0]

    def _get_document_symbols_with_locations(self, relative_file_path: str) -> list[ls_types.UnifiedSymbolInformation]:
        abs_path = os.path.join(self.repository_root_path, relative_file_path)
        if self._path_contains_dots(relative_file_path):
            abs_path = str(pathlib.Path(abs_path).resolve())
        document_symbols = self.request_document_symbols(relative_file_path)
        file_uri = self._resolve_file_uri(relative_file_path)

        # copy symbol and location dicts so cached DocumentSymbols entries are never mutated in place
        copied_symbols: list[ls_types.UnifiedSymbolInformation] = []
        for symbol in document_symbols.iter_symbols():
            sym_copy = cast(ls_types.UnifiedSymbolInformation, dict(symbol))
            loc_copy = cast(ls_types.Location, dict(symbol["location"]))
            loc_copy["absolutePath"] = abs_path
            loc_copy["relativePath"] = relative_file_path
            loc_copy["uri"] = file_uri
            sym_copy["location"] = loc_copy
            copied_symbols.append(sym_copy)
        return copied_symbols

    @staticmethod
    def _position_matches_range(range_d: ls_types.Range, line: int, column: int | None = None) -> bool:
        start = range_d["start"]
        end = range_d["end"]
        if not (start["line"] <= line <= end["line"]):
            return False
        if column is None:
            return True
        if line == start["line"] and column < start["character"]:
            return False
        if line == end["line"] and column > end["character"]:
            return False
        return True

    @staticmethod
    def _symbol_match_sort_key(symbol: ls_types.UnifiedSymbolInformation, match_priority: int) -> tuple[int, int, int, int, int]:
        location = symbol["location"]
        symbol_range = location["range"]
        start = symbol_range["start"]
        end = symbol_range["end"]
        line_span = end["line"] - start["line"]
        character_span = end["character"] - start["character"] if line_span == 0 else end["character"]
        return match_priority, line_span, character_span, start["line"], start["character"]

    def _request_symbol_at_location(
        self,
        relative_file_path: str,
        line: int,
        column: int,
        include_body: bool = False,
        body_factory: SymbolBodyFactory | None = None,
    ) -> ls_types.UnifiedSymbolInformation | None:
        candidates: list[tuple[tuple[int, int, int, int, int], ls_types.UnifiedSymbolInformation]] = []
        for symbol in self._get_document_symbols_with_locations(relative_file_path):
            location = symbol["location"]
            symbol_range = location["range"]
            selection_range = symbol.get("selectionRange") or symbol_range

            match_priority: int | None = None
            if self._position_matches_range(selection_range, line, column):
                match_priority = 0
            elif self._position_matches_range(symbol_range, line, column):
                match_priority = 1
            else:
                selection_start = selection_range["start"]
                symbol_start = symbol_range["start"]
                if (selection_start["line"], selection_start["character"]) == (line, column):
                    match_priority = 2
                elif (symbol_start["line"], symbol_start["character"]) == (line, column):
                    match_priority = 3
                elif selection_start["line"] == line and column <= selection_start["character"]:
                    match_priority = 4
                elif symbol_start["line"] == line and column <= symbol_start["character"]:
                    match_priority = 5

            if match_priority is None:
                continue
            candidates.append((self._symbol_match_sort_key(symbol, match_priority), symbol))

        if not candidates:
            return None

        candidates.sort(key=lambda item: item[0])
        best_symbol = candidates[0][1]
        if include_body:
            best_symbol["body"] = self.create_symbol_body(best_symbol, factory=body_factory)
        return best_symbol

    @staticmethod
    def _iter_symbol_descendants(symbol: ls_types.UnifiedSymbolInformation) -> Iterator[ls_types.UnifiedSymbolInformation]:
        """Yield descendant symbols in depth-first order."""
        for child in symbol.get("children", []):
            yield child
            yield from SolidLanguageServer._iter_symbol_descendants(child)

    def _refine_implementing_symbol(
        self,
        target_symbol: ls_types.UnifiedSymbolInformation | None,
        implementing_symbol: ls_types.UnifiedSymbolInformation,
        include_body: bool = False,
    ) -> ls_types.UnifiedSymbolInformation:
        """Resolve member-level implementation symbols when the LS returns a containing type."""
        if target_symbol is None:
            return implementing_symbol

        target_kind = target_symbol["kind"]
        if target_kind not in (ls_types.SymbolKind.Method, ls_types.SymbolKind.Function):
            return implementing_symbol

        if implementing_symbol["kind"] == target_kind and implementing_symbol.get("name") == target_symbol.get("name"):
            return implementing_symbol

        candidate_descendants: list[ls_types.UnifiedSymbolInformation] = []
        for descendant in self._iter_symbol_descendants(implementing_symbol):
            if descendant.get("name") != target_symbol.get("name"):
                continue
            if descendant["kind"] != target_kind:
                continue
            candidate_descendants.append(descendant)

        if not candidate_descendants:
            return implementing_symbol

        refined_symbol = min(
            candidate_descendants,
            key=lambda symbol: self._symbol_match_sort_key(symbol, match_priority=0),
        )
        if include_body:
            refined_symbol = refined_symbol.copy()
            refined_symbol["body"] = self.create_symbol_body(refined_symbol)
        return refined_symbol

    def request_symbol_at_location(
        self,
        relative_file_path: str,
        line: int,
        column: int,
        include_body: bool = False,
    ) -> ls_types.UnifiedSymbolInformation | None:
        """
        Finds the symbol at the given position, preferring exact identifier matches and otherwise
        falling back to the innermost symbol whose body contains the position.

        :param relative_file_path: The relative path to the file.
        :param line: The 0-indexed line number.
        :param column: The 0-indexed column number.
        :param include_body: whether to include the body of the symbol in the result.
        :return: The symbol at the given location, or None if no symbol could be resolved.
        """
        if not self.server_started:
            log.error("request_symbol_at_location called before language server started")
            raise SolidLSPException("Language Server not started")
        return self._request_symbol_at_location(relative_file_path, line, column, include_body=include_body)

    def _should_override_defining_symbol_with_fallback(
        self,
        definition: ls_types.Location,
        symbol: ls_types.UnifiedSymbolInformation,
    ) -> bool:
        """
        Optional hook allowing subclasses to prefer ``_fallback_defining_symbol_for_location``
        over a mapped document symbol (e.g., preferring ``SymbolKind.File`` over a leading
        ``%%`` section ``SymbolKind.Module`` for a canonical MATLAB script target).
        """
        return False

    def _fallback_defining_symbol_for_location(
        self,
        definition: ls_types.Location,
        include_body: bool = False,
    ) -> ls_types.UnifiedSymbolInformation | None:
        """
        Optional hook for subclasses to synthesize a defining symbol when ``textDocument/definition``
        resolved to an in-repo file location that has no matching document symbol (e.g., symbol-less
        MATLAB script files).
        """
        return None

    def _request_defining_symbol_with_status_default(
        self,
        relative_file_path: str,
        line: int,
        column: int,
        include_body: bool = False,
    ) -> DefiningSymbolResult:
        """
        Default non-redispatching implementation of defining-symbol lookup with status.
        Subclasses overriding ``request_defining_symbol`` (such as ``PyreflyServer``) safely call
        ``super().request_defining_symbol(...)`` without re-entering virtual status dispatch.
        """
        def_result = self.request_definition_with_status(relative_file_path, line, column)
        if def_result.status != "resolved" or not def_result.locations:
            return DefiningSymbolResult(
                symbol=None,
                status=def_result.status if def_result.status != "resolved" else "not_found",
                reason=def_result.reason,
                external_target=def_result.external_target,
                candidates=list(def_result.candidates),
                dropped_locations=list(def_result.dropped_locations),
            )

        definition = self._get_preferred_definition(def_result.locations)
        def_path = definition["relativePath"]
        def_abs_path = definition.get("absolutePath")
        if def_path is None:
            return DefiningSymbolResult(
                symbol=None,
                status="not_found",
                reason=def_result.reason,
                dropped_locations=list(def_result.dropped_locations),
            )
        has_additional_ws = bool(getattr(self, "_abs_workspace_folders_additional", None))
        is_outside_workspace = (
            not self._is_abs_path_in_configured_workspaces(def_abs_path)
            if isinstance(def_abs_path, str)
            else (PathUtils.has_parent_segment(def_path) and not has_additional_ws)
        )
        if is_outside_workspace:
            def_uri = definition.get("uri")
            ext_target = (
                ExternalDefinitionTarget(
                    qualified_name=os.path.basename(def_abs_path or def_path),
                    origin="file",
                    uri=def_uri,
                    kind="unknown",
                )
                if isinstance(def_uri, str) and def_uri.startswith("file://")
                else None
            )
            return DefiningSymbolResult(
                symbol=None,
                status="external",
                reason=f"Definition resolved outside repository root: {def_abs_path or def_path}.",
                external_target=ext_target,
                dropped_locations=list(def_result.dropped_locations),
            )
        def_line = definition["range"]["start"]["line"]
        def_col = definition["range"]["start"]["character"]

        symbol = self._request_symbol_at_location(
            def_path,
            def_line,
            def_col,
            include_body=include_body,
        )
        if symbol is None or self._should_override_defining_symbol_with_fallback(definition, symbol):
            fallback_symbol = self._fallback_defining_symbol_for_location(definition, include_body=include_body)
            if fallback_symbol is not None:
                symbol = fallback_symbol

        if symbol is None:
            return DefiningSymbolResult(
                symbol=None,
                status="not_found",
                reason=f"Definition resolved to {def_path}:{def_line + 1}, but no symbol could be mapped at that location.",
                dropped_locations=list(def_result.dropped_locations),
            )

        return DefiningSymbolResult(
            symbol=symbol,
            status="resolved",
            dropped_locations=list(def_result.dropped_locations),
        )

    def get_authoritative_navigation(self) -> AuthoritativeNavigation | None:
        """
        Returns the server's optional typed authoritative navigation provider, or ``None`` if this
        language server uses standard LSP location-based navigation.
        """
        return None

    def get_authoritative_test_impact(self) -> AuthoritativeTestImpact | None:
        """
        Returns the server's optional typed authoritative test-impact provider, or ``None`` if this
        language server uses Serena's generic reverse-traversal analyzer.
        """
        return None

    @staticmethod
    def _external_definition_target_from_authoritative(
        target: ExternalNavigationTarget | None,
    ) -> ExternalDefinitionTarget | None:
        if target is None:
            return None
        return ExternalDefinitionTarget(
            qualified_name=target.qualified_name,
            origin=target.origin,
            uri=target.uri if isinstance(target, FileExternalTarget) else None,
            kind=target.kind,
        )

    @classmethod
    def _definition_candidates_from_authoritative(
        cls,
        raw_candidates: tuple[NavigationDefinitionCandidate, ...],
    ) -> list[DefinitionCandidate]:
        candidates: list[DefinitionCandidate] = []
        for cand in raw_candidates:
            if isinstance(cand, LocalDefinitionCandidate):
                candidates.append(
                    DefinitionCandidate(
                        label=cand.label,
                        uri=cand.entity.uri,
                        range=cand.entity.selection_range.to_lsp_range(),
                    )
                )
            elif isinstance(cand, ExternalDefinitionCandidate):
                projected_ext = cls._external_definition_target_from_authoritative(cand.target)
                candidates.append(
                    DefinitionCandidate(
                        label=cand.label,
                        uri=cand.target.uri if isinstance(cand.target, FileExternalTarget) else None,
                        external_target=projected_ext,
                    )
                )
            elif isinstance(cand, LabelOnlyDefinitionCandidate):
                candidates.append(DefinitionCandidate(label=cand.label))
        return candidates

    @classmethod
    def _defining_symbol_result_from_authoritative(
        cls,
        auth_result: AuthoritativeDefinitionResult,
    ) -> DefiningSymbolResult:
        primary = auth_result.primary_declaration
        ext = cls._external_definition_target_from_authoritative(auth_result.external_target)
        candidates = cls._definition_candidates_from_authoritative(auth_result.candidates)
        return DefiningSymbolResult(
            symbol=primary.to_unified_symbol() if primary is not None else None,
            status=auth_result.status,
            reason=auth_result.reason,
            external_target=ext,
            candidates=candidates,
            dropped_locations=list(auth_result.dropped_locations),
        )

    def request_defining_symbol_with_status(
        self,
        relative_file_path: str,
        line: int,
        column: int,
        include_body: bool = False,
    ) -> DefiningSymbolResult:
        """
        Like :meth:`request_defining_symbol`, but returns a :class:`DefiningSymbolResult`
        preserving structured resolution status and external/ambiguity/unsupported diagnostics.
        """
        if not self.server_started:
            log.error("request_defining_symbol_with_status called before language server started")
            raise SolidLSPException("Language Server not started")

        nav = self.get_authoritative_navigation()
        if isinstance(nav, AuthoritativeNavigation):
            snapshot, _view = nav.capture_source_view(relative_file_path)
            bound_target = BoundPositionTarget(
                source=snapshot,
                position=NavigationPosition(line=line, character=column),
            )
            auth_result = nav.resolve_definition(bound_target, include_body=include_body)
            return self._defining_symbol_result_from_authoritative(auth_result)

        # Respect subclasses (e.g., PyreflyServer) that override request_defining_symbol directly
        if "request_defining_symbol" in self.__dict__ or (
            type(self).request_defining_symbol is not SolidLanguageServer.request_defining_symbol
            and type(self).request_defining_symbol_with_status is SolidLanguageServer.request_defining_symbol_with_status
        ):
            symbol = self.request_defining_symbol(relative_file_path, line, column, include_body=include_body)
            return DefiningSymbolResult(
                symbol=symbol,
                status="resolved" if symbol is not None else "not_found",
            )

        return self._request_defining_symbol_with_status_default(
            relative_file_path,
            line,
            column,
            include_body=include_body,
        )

    def request_field_path_usages_with_status(
        self,
        target: BoundPositionTarget,
        *,
        include_snippets: bool = False,
    ) -> FieldPathUsagesResult:
        """
        Requests cross-file struct field-path producers, readers, and existence checks with
        per-category tri-state completeness. Unsupported by default unless overridden.
        """
        return FieldPathUsagesResult.unsupported(f"Struct field-path usage analysis is not supported by {type(self).__name__}.")

    def supports_struct_shape_for_server(self) -> bool:
        """Whether this language server supports cross-file struct shape discovery."""
        return False

    def get_unsupported_struct_shape_reason(self) -> str:
        """Human-readable reason why struct shape discovery is unavailable on this server."""
        return f"Struct shape discovery is not supported by {type(self).__name__}."

    def request_struct_shape_with_status(
        self,
        target: BoundPositionTarget,
        max_depth: int = 4,
        *,
        site_mode: StructShapeSiteMode,
    ) -> StructShapeResult:
        """
        Requests the cross-file produced & consumed struct contract tree at the given position.
        Unsupported by default unless overridden.
        """
        return StructShapeResult.unsupported(self.get_unsupported_struct_shape_reason(), max_depth=max_depth, site_mode=site_mode)

    def supports_authoritative_symbol_query(self) -> bool:
        """Whether this language server owns authoritative symbol queries via :meth:`request_symbol_query`."""
        return False

    def parse_symbol_query_selector(
        self,
        name_path_pattern: str,
        *,
        substring_matching: bool = False,
    ) -> SymbolQuerySelector:
        """Parse a user-supplied symbol pattern into a typed :data:`SymbolQuerySelector`."""
        raise NotImplementedError(f"Authoritative symbol query selector parsing is not supported by {type(self).__name__}.")

    def request_symbol_query(self, query: SymbolQuery) -> SymbolQueryResult:
        """
        Execute an authoritative server-owned symbol catalog query with tri-state completeness metadata.
        Unsupported by default unless overridden by a language server implementation.
        """
        return SymbolQueryResult(
            coverage=SymbolQueryCoverage(unsupported_codes=("unsupported_provider",)),
            scope_kind=query.scope_kind,
            view=query.view,
            depth=max(0, query.depth),
        )

    def materialize_symbol_query_result(
        self,
        result: SymbolQueryResult,
        *,
        include_body: bool = False,
    ) -> list[ls_types.UnifiedSymbolInformation]:
        """Convert an admitted :class:`SymbolQueryResult` into display-ready symbol trees."""
        raise NotImplementedError(f"Symbol query materialization is not supported by {type(self).__name__}.")

    def request_defining_symbol(
        self,
        relative_file_path: str,
        line: int,
        column: int,
        include_body: bool = False,
    ) -> ls_types.UnifiedSymbolInformation | None:
        """
        Finds the symbol that defines the symbol at the given location.

        This method first finds the definition of the symbol at the given position,
        then retrieves the full symbol information for that definition.

        :param relative_file_path: The relative path to the file.
        :param line: The 0-indexed line number.
        :param column: The 0-indexed column number.
        :param include_body: whether to include the body of the symbol in the result.
        :return: The symbol information for the definition, or None if not found.
        """
        if not self.server_started:
            log.error("request_defining_symbol called before language server started")
            raise SolidLSPException("Language Server not started")

        if (
            "request_defining_symbol_with_status" in self.__dict__
            or type(self).request_defining_symbol_with_status is not SolidLanguageServer.request_defining_symbol_with_status
        ):
            return self.request_defining_symbol_with_status(
                relative_file_path,
                line,
                column,
                include_body=include_body,
            ).symbol

        return self._request_defining_symbol_with_status_default(
            relative_file_path,
            line,
            column,
            include_body=include_body,
        ).symbol

    @staticmethod
    def _project_authoritative_implementations_result(
        auth_result: AuthoritativeImplementationsResult,
    ) -> ImplementingSymbolsResult:
        """
        Projects an :class:`AuthoritativeImplementationsResult` into an :class:`ImplementingSymbolsResult`
        using server-verified physical symbol entities directly without client-side reconstruction.
        """
        return ImplementingSymbolsResult(
            symbols=[ent.to_unified_symbol() for ent in auth_result.implementations],
            coverage=auth_result.coverage,
        )

    def request_implementing_symbols_with_status(
        self,
        relative_file_path: str,
        line: int,
        column: int,
        include_body: bool = False,
    ) -> ImplementingSymbolsResult:
        """
        Like :meth:`request_implementing_symbols`, but returns an :class:`ImplementingSymbolsResult`
        preserving tri-state completeness metadata from the language server, SolidLSP location
        normalization, and location-to-symbol resolution.

        Intentional deduplication of multiple locations mapping to the same implementing symbol
        does NOT downgrade completeness.
        """
        if not self.server_started:
            log.error("request_implementing_symbols_with_status called before language server started")
            raise SolidLSPException("Language Server not started")

        nav = self.get_authoritative_navigation()
        if isinstance(nav, AuthoritativeNavigation):
            if not self.supports_implementation_request_for_server():
                return ImplementingSymbolsResult(
                    symbols=[],
                    coverage=ImplementationCoverage(unsupported_reason=self.get_unsupported_implementation_reason()),
                )
            snapshot, _view = nav.capture_source_view(relative_file_path)
            auth_result = nav.resolve_implementations(
                BoundPositionTarget(source=snapshot, position=NavigationPosition(line=line, character=column)),
                include_body=include_body,
            )
            return self._project_authoritative_implementations_result(auth_result)

        impl_result = self.request_implementation_with_status(relative_file_path, line, column)
        if not impl_result.locations:
            return ImplementingSymbolsResult(symbols=[], coverage=impl_result.coverage)

        target_symbol = self._request_symbol_at_location(relative_file_path, line, column, include_body=False)
        result: list[ls_types.UnifiedSymbolInformation] = []
        seen_keys: set[tuple[str, int, int, int]] = set()
        dropped_symbol_locations: list[str] = []

        has_additional_ws = bool(getattr(self, "_abs_workspace_folders_additional", None))
        for implementation in impl_result.locations:
            implementation_path = implementation.get("relativePath")
            implementation_abs = implementation.get("absolutePath")
            implementation_line = implementation["range"]["start"]["line"]
            implementation_col = implementation["range"]["start"]["character"]
            is_outside_workspace = (
                not self._is_abs_path_in_configured_workspaces(implementation_abs)
                if isinstance(implementation_abs, str)
                else (bool(implementation_path) and PathUtils.has_parent_segment(implementation_path) and not has_additional_ws)
            )
            if not implementation_path or is_outside_workspace:
                dropped_symbol_locations.append(f"{implementation.get('uri', '<unknown>')}:{implementation_line + 1}")
                continue
            implementing_symbol = self._request_symbol_at_location(
                implementation_path,
                implementation_line,
                implementation_col,
                include_body=include_body,
                body_factory=None,
            )
            if implementing_symbol is None:
                dropped_symbol_locations.append(f"{implementation_path}:{implementation_line + 1}")
                continue
            implementing_symbol = self._refine_implementing_symbol(target_symbol, implementing_symbol, include_body=include_body)
            if "location" not in implementing_symbol:
                dropped_symbol_locations.append(f"{implementation_path}:{implementation_line + 1}")
                continue
            symbol_location = implementing_symbol["location"]
            symbol_key = (
                cast(str, symbol_location["relativePath"]),
                symbol_location["range"]["start"]["line"],
                symbol_location["range"]["start"]["character"],
                implementing_symbol["kind"],
            )
            if symbol_key in seen_keys:
                continue
            seen_keys.add(symbol_key)
            result.append(implementing_symbol)

        return ImplementingSymbolsResult(
            symbols=result,
            coverage=impl_result.coverage.with_dropped_symbols(dropped_symbol_locations),
        )

    def request_implementing_symbols(
        self,
        relative_file_path: str,
        line: int,
        column: int,
        include_body: bool = False,
    ) -> list[ls_types.UnifiedSymbolInformation]:
        """
        Finds the symbols that implement the symbol at the given location.

        This method first finds implementation locations for the symbol at the given position,
        then retrieves the full symbol information for each implementation and de-duplicates
        results that map to the same containing symbol.

        :param relative_file_path: The relative path to the file.
        :param line: The 0-indexed line number.
        :param column: The 0-indexed column number.
        :param include_body: whether to include the body of the symbols in the result.
        :return: The symbol information for each implementation.
        """
        return self.request_implementing_symbols_with_status(
            relative_file_path=relative_file_path,
            line=line,
            column=column,
            include_body=include_body,
        ).symbols

    def _document_symbols_cache_fingerprint(self) -> Hashable | None:
        """
        Returns a fingerprint of any language server-specific aspects that result in changes
        to the high-level document symbol information.

        Language servers must implement this method/change the return value if
        the `_build_document_symbols_from_raw_symbols` implementation (or any of the methods called by it)
        are changed to modify the returned content.

        Whenever the value changes, the high-level document symbols cache will be invalidated and re-populated.

        Note: For aspects that change the values returned by the language server itself,
        change `_raw_document_symbols_cache_fingerprint` instead.

        The value must be hashable and safe for inclusion in cache version tuples.
        E.g. use an integer, a string or a tuple of integers/strings.

        For example, if there is a single aspect being considered, use an integer to reflect the version
        of this aspect (incrementing it whenever the implementation changes).
        If multiple versioned aspects exist, use a tuple of versions, etc.
        """
        return None

    def _document_symbols_cache_version(self) -> Hashable:
        """
        Return the version for the document symbols cache.

        Incorporates cache fingerprints if provided by the language server.
        """
        version: list[Hashable] = [self.DOCUMENT_SYMBOL_CACHE_VERSION]
        high_level_fingerprint = self._document_symbols_cache_fingerprint()
        if high_level_fingerprint is not None:
            version.append(high_level_fingerprint)
        version.append(self._raw_document_symbols_cache_version())
        return tuple(version)

    def _raw_document_symbols_cache_fingerprint(self) -> Hashable | None:
        """
        Returns a fingerprint of any language server-specific aspects that result in changes
        to the raw document symbol information produced by the language server.

        Language servers must implement this method/change the return value whenever they
        are reconfigured or otherwise affected in a way that affects the contents returned
        by the language server for document symbol requests (raw request result).
        For example, this could be context-specific configuration such as build flags or environment variables;
        configuration options can, in such cases, be hashed together to produce a single fingerprint value.

        Whenever the value changes, the raw document symbols cache (as well as the high-level cache that
        builds on the raw results) will be invalidated and re-populated.

        The value must be hashable and safe for inclusion in cache version tuples.
        E.g. use an integer, a string or a tuple of integers/strings.

        For example, if there is a single aspect being considered, use an integer to reflect the version
        of this aspect (incrementing it whenever the implementation changes).
        If multiple versioned aspects exist, use a tuple of versions, etc.
        """
        return None

    def _raw_document_symbols_cache_version(self) -> Hashable:
        base_version = (self.RAW_DOCUMENT_SYMBOLS_CACHE_VERSION, self._ls_specific_raw_document_symbols_cache_version)
        fingerprint = self._raw_document_symbols_cache_fingerprint()
        if fingerprint is not None:
            return (*base_version, fingerprint)
        return base_version

    def save_cache(self) -> None:
        self._raw_document_symbols_cache.save()
        self._document_symbols_cache.save()

    def request_workspace_symbol(self, query: str) -> list[ls_types.UnifiedSymbolInformation] | None:
        """
        Raise a [workspace/symbol](https://microsoft.github.io/language-server-protocol/specifications/lsp/3.17/specification/#workspace_symbol) request to the Language Server
        to find symbols across the whole workspace. Wait for the response and return the result.

        :param query: The query string to filter symbols by

        :return: A list of matching symbols
        """
        response = self.server.send.workspace_symbol({"query": query})
        if response is None:
            return None

        assert isinstance(response, list)

        ret: list[ls_types.UnifiedSymbolInformation] = []
        for item in response:
            assert isinstance(item, dict)

            assert LSPConstants.NAME in item
            assert LSPConstants.KIND in item
            assert LSPConstants.LOCATION in item

            ret.append(ls_types.UnifiedSymbolInformation(**item))  # type: ignore

        return ret

    def request_rename_symbol_edit(
        self,
        relative_file_path: str,
        line: int,
        column: int,
        new_name: str,
    ) -> ls_types.WorkspaceEdit | None:
        """
        Retrieve a WorkspaceEdit for renaming the symbol at the given location to the new name.
        Does not apply the edit, just retrieves it. In order to actually rename the symbol, call apply_workspace_edit.

        :param relative_file_path: The relative path to the file containing the symbol
        :param line: The 0-indexed line number of the symbol
        :param column: The 0-indexed column number of the symbol
        :param new_name: The new name for the symbol
        :return: A WorkspaceEdit containing the changes needed to rename the symbol, or None if rename is not supported
        """
        # a rename edits every reference, so it needs the same cross-file readiness as a references request;
        # otherwise a server that is still loading the project may answer from the open files only
        self._pre_open_for_cross_file_references()
        with self.open_file(relative_file_path) as fb:
            params = RenameParams(
                textDocument=ls_types.TextDocumentIdentifier(
                    uri=self._buffer_uri_or_fallback(fb, self._resolve_file_uri(relative_file_path))
                ),
                position=ls_types.Position(line=line, character=column),
                newName=new_name,
            )
            self._wait_for_cross_file_references_if_needed()
            return self.server.send.rename(params)

    def get_authoritative_mutations(self) -> AuthoritativeMutations | None:
        """Return a source-bound mutation planner for servers that support it."""
        return None

    def admit_mutation_plan(self, plan: MutationPlan) -> None:
        """Check any provider-specific project rules before reserving an edit."""

    def validate_plan_freshness(self, plan: MutationPlan) -> SealedPlan | StalePlan:
        """Check the server's workspace evidence before applying a planned edit."""
        return StalePlan(reason=f"Language server {self.ls_id} cannot validate the issued plan.")

    def sync_after_workspace_mutation(
        self,
        changed_uris: list[str],
        *,
        require_complete_workspace: bool = True,
    ) -> MutationSynced | MutationSyncFailure | None:
        """Await the optional synchronization barrier after commit or rollback."""
        _ = (changed_uris, require_complete_workspace)
        return None

    def request_type_hierarchy_subtypes(
        self, relative_file_path: str, line: int, column: int, include_body: bool = False
    ) -> list[ls_types.UnifiedSymbolInformation]:
        """
        Finds the direct subtypes of the type at the given location — the classes that extend it and the types that
        implement it — via `textDocument/prepareTypeHierarchy` + `typeHierarchy/subtypes`, resolved to the symbols
        that define them.

        :param relative_file_path: The relative path to the file.
        :param line: The 0-indexed line number.
        :param column: The 0-indexed column number.
        :param include_body: whether to include the body of the symbols in the result.
        :return: The symbol information for each direct subtype; empty if the server has no type hierarchy support.
        """
        return self._request_type_hierarchy_symbols(relative_file_path, line, column, subtypes=True, include_body=include_body)

    def request_type_hierarchy_supertypes(
        self, relative_file_path: str, line: int, column: int, include_body: bool = False
    ) -> list[ls_types.UnifiedSymbolInformation]:
        """
        Finds the direct supertypes of the type at the given location (the bases it extends, the interfaces it implements)
        via `textDocument/prepareTypeHierarchy` + `typeHierarchy/supertypes`, resolved to the symbols that define them.
        Supertypes defined outside the repository (the standard library, installed packages) are not included.

        :param relative_file_path: The relative path to the file.
        :param line: The 0-indexed line number.
        :param column: The 0-indexed column number.
        :param include_body: whether to include the body of the symbols in the result.
        :return: The symbol information for each direct supertype; empty if the server has no type hierarchy support.
        """
        return self._request_type_hierarchy_symbols(relative_file_path, line, column, subtypes=False, include_body=include_body)

    @staticmethod
    def _is_method_not_found(e: SolidLSPException) -> bool:
        """Whether the language server answered a request with MethodNotFound (-32601), i.e. it does not implement it."""
        return isinstance(e.cause, LSPError) and e.cause.code == ErrorCodes.MethodNotFound

    def _is_type_hierarchy_unsupported_error(self, e: SolidLSPException) -> bool:
        """
        Whether the error means that the language server does not implement type hierarchy requests.

        Some servers (e.g. ``tsc --lsp``) answer unknown methods with InvalidRequest instead of MethodNotFound.
        InvalidRequest is a genuine failure if the server advertises type hierarchy support.
        """
        if self._is_method_not_found(e):
            return True
        is_invalid_request = isinstance(e.cause, LSPError) and e.cause.code == ErrorCodes.InvalidRequest
        return is_invalid_request and self._capability_advertised("typeHierarchyProvider", "textDocument/prepareTypeHierarchy") is False

    def request_type_hierarchy_subtypes_with_status(
        self, relative_file_path: str, line: int, column: int, include_body: bool = False
    ) -> tuple[list[ls_types.UnifiedSymbolInformation], bool]:
        """
        Like :meth:`request_type_hierarchy_subtypes`, returning ``(symbols, supported)`` where
        ``supported`` is ``False`` when the session disabled type hierarchy or the server
        does not implement it.
        """
        result = self.request_type_hierarchy_subtypes_with_coverage(relative_file_path, line, column, include_body=include_body)
        return result.symbols, result.coverage.status != "unsupported"

    def request_type_hierarchy_subtypes_with_coverage(
        self, relative_file_path: str, line: int, column: int, include_body: bool = False
    ) -> ImplementingSymbolsResult:
        """
        Like :meth:`request_type_hierarchy_subtypes`, returning an :class:`ImplementingSymbolsResult`
        that records unsupported status and any dropped or unresolvable subtype locations.
        """
        return self._request_type_hierarchy_symbols_with_coverage(
            relative_file_path, line, column, subtypes=True, include_body=include_body
        )

    def request_type_hierarchy_supertypes_with_coverage(
        self, relative_file_path: str, line: int, column: int, include_body: bool = False
    ) -> ImplementingSymbolsResult:
        """
        Like :meth:`request_type_hierarchy_supertypes`, returning an :class:`ImplementingSymbolsResult`
        that records unsupported status and any dropped or unresolvable supertype locations.
        """
        return self._request_type_hierarchy_symbols_with_coverage(
            relative_file_path, line, column, subtypes=False, include_body=include_body
        )

    def _request_type_hierarchy_symbols(
        self, relative_file_path: str, line: int, column: int, *, subtypes: bool, include_body: bool
    ) -> list[ls_types.UnifiedSymbolInformation]:
        result = self._request_type_hierarchy_symbols_with_coverage(
            relative_file_path, line, column, subtypes=subtypes, include_body=include_body
        )
        return result.symbols

    def _request_type_hierarchy_symbols_with_status(
        self, relative_file_path: str, line: int, column: int, *, subtypes: bool, include_body: bool
    ) -> tuple[list[ls_types.UnifiedSymbolInformation], bool]:
        result = self._request_type_hierarchy_symbols_with_coverage(
            relative_file_path, line, column, subtypes=subtypes, include_body=include_body
        )
        return result.symbols, result.coverage.status != "unsupported"

    def _request_type_hierarchy_symbols_with_coverage(
        self, relative_file_path: str, line: int, column: int, *, subtypes: bool, include_body: bool
    ) -> ImplementingSymbolsResult:
        if not self.server_started:
            log.error("type hierarchy requested before language server started")
            raise SolidLSPException("Language Server not started")
        if not self._is_type_hierarchy_enabled_for_session():
            return ImplementingSymbolsResult(
                symbols=[],
                coverage=ImplementationCoverage(unsupported_reason=self.get_unsupported_type_hierarchy_reason()),
            )

        direction = "subtypes" if subtypes else "supertypes"
        related_items: list[TypeHierarchyItem] = []
        try:
            with self.open_file(relative_file_path) as fb:
                fb_uri = getattr(fb, "uri", None)
                prepared = self.server.send.prepare_type_hierarchy(
                    self._create_text_document_position_params(
                        relative_file_path,
                        line,
                        column,
                        uri=fb_uri if isinstance(fb_uri, str) and fb_uri else None,
                    )
                )
                for item in prepared or []:
                    if subtypes:
                        found = self.server.send.type_hierarchy_subtypes({"item": item})
                    else:
                        found = self.server.send.type_hierarchy_supertypes({"item": item})
                    related_items.extend(found or [])
        except SolidLSPException as e:
            if not self._is_type_hierarchy_unsupported_error(e):
                raise
            # A server without a typeHierarchyProvider rejects the request; that is
            # "no hierarchy known here", not a failure of the caller's question.
            log.info("Type hierarchy (%s) not available from %s: %s", direction, self.ls_id, e)
            return ImplementingSymbolsResult(
                symbols=[],
                coverage=ImplementationCoverage(unsupported_reason=self.get_unsupported_type_hierarchy_reason()),
            )

        result: list[ls_types.UnifiedSymbolInformation] = []
        seen_keys: set[tuple[str, int, int, int]] = set()
        dropped_locations: list[DroppedReferenceLocation] = []
        dropped_symbol_locations: list[str] = []
        for item in related_items:
            raw_uri = item.get("uri")
            selection_range = item.get("selectionRange") or item["range"]
            item_line = selection_range["start"]["line"]
            abs_path, rel_path, drop_reason = self._normalize_workspace_file_uri(
                raw_uri if isinstance(raw_uri, str) else "",
                require_exists=True,
                skip_ignored=True,
            )
            if drop_reason is not None or abs_path is None or rel_path is None:
                log.info("typeHierarchy/%s skipping target %r (%s)", direction, raw_uri, drop_reason)
                dropped_locations.append(
                    DroppedReferenceLocation(
                        uri=raw_uri if isinstance(raw_uri, str) else "",
                        reason=drop_reason or "outside_repository",
                        path=rel_path,
                    )
                )
                continue
            if not self._is_abs_path_in_configured_workspaces(abs_path):
                log.info("typeHierarchy/%s found a type outside configured workspaces, skipping: %s", direction, abs_path)
                dropped_locations.append(
                    DroppedReferenceLocation(
                        uri=raw_uri if isinstance(raw_uri, str) else "",
                        reason="outside_repository",
                        path=rel_path,
                    )
                )
                continue
            if not os.path.isfile(abs_path):
                log.info("typeHierarchy/%s found a non-file target, skipping: %s", direction, abs_path)
                dropped_locations.append(
                    DroppedReferenceLocation(
                        uri=raw_uri if isinstance(raw_uri, str) else "",
                        reason="nonexistent_path",
                        path=rel_path,
                    )
                )
                continue
            symbol = self._request_symbol_at_location(
                rel_path,
                item_line,
                selection_range["start"]["character"],
                include_body=include_body,
                body_factory=None,
            )
            if symbol is None or "location" not in symbol:
                dropped_symbol_locations.append(f"{rel_path}:{item_line + 1}")
                continue
            symbol_location = symbol["location"]
            symbol_key = (
                cast(str, symbol_location["relativePath"]),
                symbol_location["range"]["start"]["line"],
                symbol_location["range"]["start"]["character"],
                symbol["kind"],
            )
            if symbol_key in seen_keys:
                continue
            seen_keys.add(symbol_key)
            result.append(symbol)
        return ImplementingSymbolsResult(
            symbols=result,
            coverage=ImplementationCoverage(
                dropped_locations=tuple(dropped_locations),
                dropped_symbol_locations=tuple(dropped_symbol_locations),
            ),
        )

    def apply_text_edits_to_file(self, relative_path: str, edits: list[ls_types.TextEdit]) -> None:
        """
        Apply a list of LSP text edits (whose column offsets are UTF-16 code units) to a file.

        Pre-validates ALL edit spans against the original buffer snapshot (rejecting overlaps,
        reversed ranges, out-of-range lines, or split surrogate pairs BEFORE mutating the buffer
        or emitting any ``textDocument/didChange`` notifications), preserves LSP array order for
        same-position zero-width insertions, applies all edits atomically against the original
        snapshot by absolute code-point indices (preventing bare-CR + LF merge divergence), and
        emits a single atomic full-document ``textDocument/didChange`` notification.

        :param relative_path: The relative path of the file to edit
        :param edits: List of TextEdit dictionaries to apply
        """
        if not edits:
            return
        abs_path = self._resolve_workspace_relative_path(relative_path)
        _tx_lock, res_lock, _reserved_paths, _reserved_prefixes = self._ensure_reservation_state()
        with self.open_file(relative_path) as fb:
            cleared_uris: list[str] = []
            with res_lock:
                matched = self._find_open_buffers_for_path_locked(abs_path)
                if fb not in matched:
                    matched = [fb, *matched]
                for target_buf in matched:
                    self._apply_text_edits_to_buffer_locked(target_buf, edits)
                    cleared_uris.append(target_buf.uri)
            for buffer_uri in cleared_uris:
                self._clear_published_diagnostics_for_uri(buffer_uri)
        for companion in self._iter_companion_servers():
            companion._sync_open_buffers_text_edits(abs_path, edits)

    def _has_any_running_process(self) -> bool:
        server = getattr(self, "server", None)
        return (
            self.is_running()
            or bool(server is not None and server.is_running())
            or any(c._has_any_running_process() for c in self._iter_companion_servers())
        )

    def start(self) -> "SolidLanguageServer":
        """
        Starts the language server process and connects to it. Call shutdown when ready.

        :return: self for method chaining
        """
        log.info(f"Starting language server {self.language_server.ls_id} for {self.language_server.repository_root_path}")
        self._clear_published_diagnostics_cache()
        self._progress.reset()
        self.server_started = True
        try:
            self._start_server()
        except BaseException:
            # Always invoke `stop()` on startup failure so partial processes, descendant daemons,
            # storage locks, and warm-up buffers are cleaned up even when the child already exited.
            self.stop()
            raise
        return self

    def stop(self, shutdown_timeout: float = 2.0) -> None:
        """
        Stops the language server process.
        This function never raises an exception (any exceptions during shutdown are logged).

        :param shutdown_timeout: time, in seconds, to wait for the server to shutdown gracefully before killing it
        """
        try:
            server = getattr(self, "server", None)
            if server is not None and (isinstance(server, StdioLanguageServer | TCPLanguageServer) or server.is_running()):
                server.stop(timeout=shutdown_timeout)
        except Exception as e:
            log.warning(f"Exception while shutting down language server: {e}")
        finally:
            self.server_started = False
            self._has_waited_for_cross_file_references = False
            self._clear_published_diagnostics_cache()
            _tx_lock, res_lock, _reserved_paths, _reserved_prefixes = self._ensure_reservation_state()
            with res_lock:
                open_buffers = getattr(self, "open_file_buffers", None)
                if isinstance(open_buffers, dict):
                    for fb in open_buffers.values():
                        fb._is_open_in_ls = False
                        fb._read_file_stat_passed_to_ls = None
                    open_buffers.clear()

    @property
    def language_server(self) -> Self:
        return self

    @property
    def handler(self) -> LanguageServerInterface:
        """Access the underlying language server handler.

        Useful for advanced operations like sending custom commands
        or registering notification handlers.
        """
        return self.server

    def is_running(self) -> bool:
        return self.server.is_running() and all(c.is_running() for c in self._iter_companion_servers())

    def _create_initialize_params_builder(self) -> InitializeParamsBuilder:
        return DefaultInitializeParamsBuilder(self)

    def _create_base_initialize_params(self) -> dict:
        """
        Subclasses should override this method if the language server requires specific settings in the InitializeParams
        object which is sent to it during initialization, e.g. `initializationOptions`.

        The returned dictionary is passed to the builder constructed by _create_initialize_params_builder()
        in order to create the final InitializeParams object.

        The default builder implementation already sets the following keys, so implementations of this method
        should not set them:

        - processId
        - rootPath
        - rootUri
        - clientInfo
        - locale
        - workspaceFolders

        It also provides the default client capabilities. Hence `capabilities` shall contain only the entries in which
        the server requires values that differ from the defaults; they take precedence over the defaults at every level.

        :return: the base InitializeParams settings
        """
        return {}

    def _create_initialize_params(self) -> InitializeParams:
        """
        Create the InitializeParams object to send to the language server during initialization.
        """
        params = self._create_initialize_params_builder().with_base_options(self._create_base_initialize_params()).build()
        self._register_content_modified_retry_methods(params)

        self._lsp_workspace_folders = params.get("workspaceFolders")
        return params

    def _get_cached_raw_published_diagnostics(self, uri: str) -> list[dict[str, Any]] | None:
        key = self._canonicalize_published_diagnostics_uri(uri)
        with self._published_diagnostics_condition:
            raw_store = getattr(self, "_raw_published_diagnostics", None)
            raw = raw_store.get(key) if raw_store is not None else None
            return [dict(item) for item in raw] if raw is not None else None

    @staticmethod
    def _compute_inclusive_line_range(
        contents: str,
        start_line: int | None,
        end_line: int | None,
        *,
        exclusive_next_line: bool = True,
    ) -> ls_types.Range:
        """Build an LSP Range covering the entire document or the 0-based inclusive ``start_line..end_line``."""
        lines = contents.split("\n")
        num_lines = len(lines)
        if start_line is None and end_line is None:
            last_line = max(0, num_lines - 1)
            last_text = lines[last_line].rstrip("\r") if lines else ""
            return {
                "start": {"line": 0, "character": 0},
                "end": {"line": last_line, "character": TextUtils.codepoint_col_to_utf16_col(last_text, len(last_text))},
            }
        if start_line is None or end_line is None:
            raise ValueError("start_line and end_line must either both be omitted or both be provided.")
        if start_line < 0 or end_line < start_line:
            raise ValueError(f"Invalid line range: start_line={start_line}, end_line={end_line}.")
        clamped_start = min(start_line, max(0, num_lines - 1))
        clamped_end = min(end_line, max(0, num_lines - 1))
        end_pos: ls_types.Position
        if exclusive_next_line and clamped_end + 1 < num_lines:
            # Use exclusive start of next line when another line follows so range formatters
            # (including MATLAB FormatSupportProvider, which decrements endLine when end.character == 0)
            # format the exact inclusive [clamped_start, clamped_end] span.
            end_pos = {"line": clamped_end + 1, "character": 0}
        else:
            end_text = lines[clamped_end].rstrip("\r") if lines else ""
            end_pos = {"line": clamped_end, "character": TextUtils.codepoint_col_to_utf16_col(end_text, len(end_text))}
        return {
            "start": {"line": clamped_start, "character": 0},
            "end": end_pos,
        }

    def get_server_capabilities(self) -> dict[str, Any]:
        """Return negotiated LSP ``ServerCapabilities`` captured during ``initialize`` (empty if unavailable)."""
        server = getattr(self, "server", None)
        getter = getattr(server, "get_server_capabilities", None)
        if callable(getter):
            caps = getter()
            return dict(caps) if isinstance(caps, dict) else {}
        caps = getattr(server, "server_capabilities", None)
        return dict(caps) if isinstance(caps, dict) else {}

    def _has_dynamic_registration(self, method: str) -> bool:
        server = getattr(self, "server", None)
        checker = getattr(server, "has_dynamic_registration", None)
        return bool(checker(method)) if callable(checker) else False

    def _get_dynamic_registration_options(self, method: str) -> list[Any]:
        server = getattr(self, "server", None)
        getter = getattr(server, "get_dynamic_registration_options", None)
        if callable(getter):
            opts = getter(method)
            return list(opts) if isinstance(opts, list) else []
        return []

    @staticmethod
    def _is_capability_enabled(value: Any) -> bool:
        """Whether an LSP ``boolean | *Options`` capability value advertises support."""
        return value is True or isinstance(value, dict)

    def _capability_advertised(self, capability_key: str, dynamic_method: str) -> bool | None:
        """
        Evaluate static + dynamic LSP capability advertisement.

        Returns ``True`` when supported (``True``, options ``dict`` including ``{}``, or
        dynamically registered), ``False`` when explicitly disabled or omitted from a
        non-empty ``ServerCapabilities`` dictionary without dynamic registration, or
        ``None`` when server capabilities have not been populated (empty dict).
        """
        if self._has_dynamic_registration(dynamic_method):
            return True
        caps = self.get_server_capabilities()
        if not caps:
            return None
        if capability_key in caps:
            val = caps[capability_key]
            if self._is_capability_enabled(val):
                return True
            if val is False:
                return False
        return False

    def _supports_code_action_resolve(self) -> bool:
        caps = self.get_server_capabilities()
        ca_cap = caps.get("codeActionProvider")
        if isinstance(ca_cap, dict) and bool(ca_cap.get("resolveProvider")):
            return True
        return any(
            isinstance(opt, dict) and bool(opt.get("resolveProvider"))
            for opt in self._get_dynamic_registration_options("textDocument/codeAction")
        )

    def supports_document_formatting(self) -> bool:
        """Return whether the running server advertised ``documentFormattingProvider``."""
        return self._capability_advertised("documentFormattingProvider", "textDocument/formatting") is True

    def supports_document_range_formatting(self) -> bool:
        """Return whether the running server advertised ``documentRangeFormattingProvider``."""
        return self._capability_advertised("documentRangeFormattingProvider", "textDocument/rangeFormatting") is True

    def supports_code_actions(self) -> bool:
        """Return whether the running server advertised ``codeActionProvider``."""
        return self._capability_advertised("codeActionProvider", "textDocument/codeAction") is True

    def supports_call_hierarchy(self) -> bool | None:
        """
        Return whether the running server advertised ``callHierarchyProvider`` (``True``),
        explicitly disabled it (``False``), or omitted it (``None``, allowing LSP probing).
        """
        return self._capability_advertised("callHierarchyProvider", "textDocument/prepareCallHierarchy")

    @staticmethod
    def _is_valid_lsp_range_dict(raw: Any) -> bool:
        if not isinstance(raw, dict):
            return False
        start = raw.get("start")
        end = raw.get("end")
        if not isinstance(start, dict) or not isinstance(end, dict):
            return False
        for pos in (start, end):
            line_v = pos.get("line")
            char_v = pos.get("character")
            if not isinstance(line_v, int) or isinstance(line_v, bool) or not isinstance(char_v, int) or isinstance(char_v, bool):
                return False
        return True

    @staticmethod
    def _is_call_hierarchy_unsupported_error(exc: SolidLSPException) -> bool:
        if SolidLanguageServer._is_method_not_found(exc):
            return True
        cause = getattr(exc, "cause", None)
        return isinstance(cause, LSPError) and cause.code == ErrorCodes.InvalidRequest

    @staticmethod
    def _is_invalid_params_error(exc: SolidLSPException) -> bool:
        cause = getattr(exc, "cause", None)
        return isinstance(cause, LSPError) and cause.code == ErrorCodes.InvalidParams

    def _request_call_hierarchy_edges(
        self,
        relative_file_path: str,
        line: int,
        column: int,
        *,
        outgoing: bool,
    ) -> tuple[lsp_types.CallHierarchyItem | None, list[CallHierarchyEdge], bool]:
        if not self.server_started:
            raise SolidLSPException("Language Server not started")
        if self.supports_call_hierarchy() is False:
            return None, [], False

        direction = "outgoingCalls" if outgoing else "incomingCalls"
        edges: list[CallHierarchyEdge] = []
        root_item: lsp_types.CallHierarchyItem | None = None
        if hasattr(self, "_pre_open_for_cross_file_references") and hasattr(self, "_has_waited_for_cross_file_references"):
            self._pre_open_for_cross_file_references()
        try:
            with self.open_file(relative_file_path) as buf:
                if hasattr(self, "_wait_for_cross_file_references_if_needed") and hasattr(self, "_has_waited_for_cross_file_references"):
                    self._wait_for_cross_file_references_if_needed()
                buf_uri = self._buffer_uri_or_fallback(buf, self._resolve_file_uri(relative_file_path))
                raw_prepared: Any = self.server.send.prepare_call_hierarchy(
                    self._create_text_document_position_params(relative_file_path, line, column, uri=buf_uri)
                )
                if not raw_prepared:
                    return None, [], True
                if isinstance(raw_prepared, dict):
                    prepared_items = [cast(lsp_types.CallHierarchyItem, raw_prepared)]
                elif isinstance(raw_prepared, list):
                    prepared_items = [cast(lsp_types.CallHierarchyItem, p) for p in raw_prepared if isinstance(p, dict)]
                else:
                    return None, [], True
                if not prepared_items:
                    return None, [], True

                # Prefer the prepared item matching the requested file URI so fromRanges align with its file
                configured_unc = self._get_configured_unc_authorities()

                def _safe_norm_file_uri(u: str) -> str | None:
                    if not u.lower().startswith("file://"):
                        return None
                    netloc = urlparse(u).netloc.lower()
                    if netloc and netloc != "localhost" and netloc not in configured_unc:
                        return None
                    try:
                        return os.path.normcase(os.path.realpath(PathUtils.uri_to_path(u)))
                    except (ValueError, OSError):
                        return None

                buf_norm_path = _safe_norm_file_uri(buf_uri)

                def _item_matches_uri(it: lsp_types.CallHierarchyItem, ref_uri: str, ref_norm: str | None) -> bool:
                    u = it.get("uri")
                    if not isinstance(u, str):
                        return False
                    if u == ref_uri:
                        return True
                    if ref_norm is not None:
                        cand_norm = _safe_norm_file_uri(u)
                        return cand_norm is not None and cand_norm == ref_norm
                    return False

                root_item = next((p for p in prepared_items if _item_matches_uri(p, buf_uri, buf_norm_path)), prepared_items[0])
                root_uri = root_item.get("uri") if isinstance(root_item.get("uri"), str) else ""
                root_norm_path = _safe_norm_file_uri(root_uri)
                scoped_items = [p for p in prepared_items if _item_matches_uri(p, root_uri, root_norm_path)] or [root_item]

                for item in scoped_items:
                    raw_calls: list[Any] | None = (
                        self.server.send.outgoing_calls({"item": item}) if outgoing else self.server.send.incoming_calls({"item": item})
                    )
                    target_key = "to" if outgoing else "from"
                    for entry in raw_calls or []:
                        if not isinstance(entry, dict):
                            continue
                        target_item = entry.get(target_key)
                        if not isinstance(target_item, dict):
                            continue
                        raw_ranges = entry.get("fromRanges")
                        from_ranges = (
                            tuple(cast(lsp_types.Range, r) for r in raw_ranges if self._is_valid_lsp_range_dict(r))
                            if isinstance(raw_ranges, list)
                            else ()
                        )
                        edges.append(
                            CallHierarchyEdge(
                                item=cast(lsp_types.CallHierarchyItem, target_item),
                                from_ranges=from_ranges,
                            )
                        )
        except SolidLSPException as exc:
            if self._is_call_hierarchy_unsupported_error(exc):
                log.info("Call hierarchy (%s) not available from %s: %s", direction, self.ls_id, exc)
                return None, [], False
            if self._is_invalid_params_error(exc):
                log.debug("Call hierarchy (%s) returned InvalidParams for %s:%d:%d: %s", direction, relative_file_path, line, column, exc)
                return None, [], True
            raise
        return root_item, edges, True

    def request_call_hierarchy_outgoing_calls(
        self,
        relative_file_path: str,
        line: int,
        column: int,
    ) -> tuple[lsp_types.CallHierarchyItem | None, list[CallHierarchyEdge], bool]:
        """
        Query LSP 3.17 ``textDocument/prepareCallHierarchy`` + ``callHierarchy/outgoingCalls``.

        :param relative_file_path: repository-relative file path containing the caller symbol
        :param line: 0-based line number of the caller symbol
        :param column: 0-based UTF-16 column of the caller symbol
        :return: ``(prepared_item, outgoing_edges, supported)``
        """
        return self._request_call_hierarchy_edges(relative_file_path, line, column, outgoing=True)

    def request_call_hierarchy_incoming_calls(
        self,
        relative_file_path: str,
        line: int,
        column: int,
    ) -> tuple[lsp_types.CallHierarchyItem | None, list[CallHierarchyEdge], bool]:
        """
        Query LSP 3.17 ``textDocument/prepareCallHierarchy`` + ``callHierarchy/incomingCalls``.

        :param relative_file_path: repository-relative file path containing the callee symbol
        :param line: 0-based line number of the callee symbol
        :param column: 0-based UTF-16 column of the callee symbol
        :return: ``(prepared_item, incoming_edges, supported)``
        """
        return self._request_call_hierarchy_edges(relative_file_path, line, column, outgoing=False)

    def request_document_formatting(
        self,
        relative_file_path: str,
        *,
        start_line: int | None = None,
        end_line: int | None = None,
        tab_size: int = 4,
        insert_spaces: bool = True,
    ) -> list[ls_types.TextEdit]:
        """
        Request LSP document or range formatting edits for ``relative_file_path``.

        :param relative_file_path: repository-relative file path
        :param start_line: optional 0-based inclusive start line for range formatting
        :param end_line: optional 0-based inclusive end line for range formatting
        :param tab_size: spaces per tab stop (default 4)
        :param insert_spaces: whether to indent with spaces rather than tabs (default True)
        :return: list of LSP ``TextEdit`` operations returned by the server
        """
        if not self.server_started:
            raise SolidLSPException("Language Server not started")
        if tab_size < 1:
            raise ValueError(f"tab_size must be >= 1; got {tab_size!r}")
        if (start_line is None) != (end_line is None):
            raise ValueError("start_line and end_line must either both be omitted or both be provided.")
        if start_line is not None and end_line is not None and (start_line < 0 or end_line < start_line):
            raise ValueError(f"Invalid line range: start_line={start_line}, end_line={end_line}.")
        if start_line is not None:
            if self._capability_advertised("documentRangeFormattingProvider", "textDocument/rangeFormatting") is False:
                raise SolidLSPException(f"{type(self).__name__} does not support textDocument/rangeFormatting.")
        else:
            if self._capability_advertised("documentFormattingProvider", "textDocument/formatting") is False:
                raise SolidLSPException(f"{type(self).__name__} does not support textDocument/formatting.")

        resolved_uri = self._resolve_file_uri(relative_file_path)
        options: dict[str, Any] = {"tabSize": tab_size, "insertSpaces": insert_spaces}
        try:
            with self.open_file(relative_file_path) as buf:
                uri = getattr(buf, "uri", None) or resolved_uri
                if start_line is not None and end_line is not None:
                    lsp_range = self._compute_inclusive_line_range(buf.contents, start_line, end_line, exclusive_next_line=True)
                    raw_edits = self.server.send.range_formatting(
                        {"textDocument": {"uri": uri}, "range": lsp_range, "options": options}  # type: ignore[arg-type]
                    )
                else:
                    raw_edits = self.server.send.formatting(
                        {"textDocument": {"uri": uri}, "options": options}  # type: ignore[arg-type]
                    )
        except SolidLSPException as exc:
            if self._is_method_not_found(exc):
                method = "textDocument/rangeFormatting" if start_line is not None else "textDocument/formatting"
                raise SolidLSPException(f"{type(self).__name__} does not support {method}.", cause=exc.cause) from exc
            raise
        return list(raw_edits or [])

    @staticmethod
    def _diagnostic_overlaps_lines(raw_diag: dict[str, Any], start_line: int | None, end_line: int | None) -> bool:
        if start_line is None or end_line is None:
            return True
        diag_range = raw_diag.get("range")
        if not isinstance(diag_range, dict):
            return False
        raw_start = diag_range.get("start")
        raw_end = diag_range.get("end")
        if not isinstance(raw_start, dict) or not isinstance(raw_end, dict):
            return False
        d_start = raw_start.get("line")
        d_end = raw_end.get("line")
        if not isinstance(d_start, int) or isinstance(d_start, bool) or not isinstance(d_end, int) or isinstance(d_end, bool):
            return False
        return SolidLanguageServer._diagnostic_matches_range(cast(ls_types.Diagnostic, raw_diag), start_line, end_line)

    @staticmethod
    def _extract_confirmation_descriptions(workspace_edit: ls_types.WorkspaceEdit | None) -> tuple[str, ...]:
        """Collect descriptions for any ``changeAnnotations`` marked ``needsConfirmation: true``."""
        if not isinstance(workspace_edit, dict):
            return ()
        annotations = workspace_edit.get("changeAnnotations")
        if not isinstance(annotations, dict):
            return ()
        descriptions: list[str] = []
        for ann_id in sorted(annotations.keys()):
            ann = annotations[ann_id]
            if isinstance(ann, dict) and ann.get("needsConfirmation") is True:
                label = str(ann.get("label") or ann_id)
                desc = ann.get("description")
                descriptions.append(f"{label}: {desc}" if isinstance(desc, str) and desc else label)
        return tuple(descriptions)

    @classmethod
    def _code_action_matches_kinds(cls, kind: str | None, only_kinds: Sequence[str] | None) -> bool:
        if not only_kinds:
            return True
        if "" in only_kinds:
            return True
        if kind is None:
            return False
        return any(kind == wanted or kind.startswith(f"{wanted}.") for wanted in only_kinds)

    @classmethod
    def _normalize_code_action_items(
        cls,
        raw_actions: list[Any],
        *,
        only_kinds: Sequence[str] | None = None,
        resolve_supported: bool = False,
    ) -> list[CodeActionItem]:
        items: list[CodeActionItem] = []
        seen_ids: dict[str, int] = {}
        for raw in raw_actions:
            if not isinstance(raw, dict):
                continue
            title = raw.get("title")
            if not isinstance(title, str) or not title:
                continue
            # Distinguish LSP CodeAction from legacy Command (`{"title": ..., "command": "<id>", "arguments": [...]}`)
            raw_edit = raw.get("edit")
            workspace_edit: ls_types.WorkspaceEdit | None = cast(ls_types.WorkspaceEdit, raw_edit) if isinstance(raw_edit, dict) else None
            raw_kind = raw.get("kind")
            kind = raw_kind if isinstance(raw_kind, str) else None
            if not cls._code_action_matches_kinds(kind, only_kinds):
                continue
            is_preferred = bool(raw.get("isPreferred", False))
            raw_diags = raw.get("diagnostics")
            diag_msgs: list[str] = []
            if isinstance(raw_diags, list):
                for d in raw_diags:
                    if isinstance(d, dict) and isinstance(d.get("message"), str):
                        diag_msgs.append(d["message"])

            raw_disabled = raw.get("disabled")
            disabled_reason: str | None = None
            if isinstance(raw_disabled, dict):
                reason_val = raw_disabled.get("reason")
                disabled_reason = str(reason_val) if isinstance(reason_val, str) and reason_val else "disabled"

            cmd_title: str | None = None
            cmd_id: str | None = None
            cmd_args: Any = None
            raw_cmd = raw.get("command")
            if isinstance(raw_cmd, str):
                cmd_id = raw_cmd
                cmd_title = title
                cmd_args = raw.get("arguments")
            elif isinstance(raw_cmd, dict):
                if isinstance(raw_cmd.get("command"), str):
                    cmd_id = raw_cmd["command"]
                if isinstance(raw_cmd.get("title"), str):
                    cmd_title = raw_cmd["title"]
                cmd_args = raw_cmd.get("arguments")

            raw_data = raw.get("data")
            is_resolvable = (
                workspace_edit is None and resolve_supported and disabled_reason is None and (raw_data is not None or cmd_id is None)
            )
            confirmation_descriptions = cls._extract_confirmation_descriptions(workspace_edit)

            digest_payload = json.dumps(
                {
                    "title": title,
                    "kind": kind,
                    "edit": workspace_edit,
                    "command": cmd_id,
                    "arguments": cmd_args,
                    "data": raw_data,
                    "diagnostics": raw_diags,
                    "disabled": disabled_reason,
                },
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            )
            base_id = hashlib.sha256(digest_payload.encode("utf-8")).hexdigest()[:12]
            occ = seen_ids.get(base_id, 0)
            seen_ids[base_id] = occ + 1
            action_id = base_id if occ == 0 else f"{base_id}-{occ}"

            items.append(
                CodeActionItem(
                    action_id=action_id,
                    title=title,
                    kind=kind,
                    is_preferred=is_preferred,
                    diagnostic_messages=tuple(diag_msgs),
                    workspace_edit=workspace_edit,
                    command_title=cmd_title,
                    command_id=cmd_id,
                    disabled_reason=disabled_reason,
                    is_resolvable=is_resolvable,
                    requires_confirmation=bool(confirmation_descriptions),
                    confirmation_descriptions=confirmation_descriptions,
                    raw_action_=dict(raw) if is_resolvable else None,
                )
            )
        return items

    def resolve_code_action(self, item: CodeActionItem, *, relative_file_path: str | None = None) -> CodeActionItem:
        """
        Resolve a lazy ``CodeActionItem`` via ``codeAction/resolve`` to materialize its ``WorkspaceEdit``.
        """
        if item.workspace_edit is not None or not item.is_resolvable or item.raw_action_ is None:
            return item
        if not self.server_started:
            raise SolidLSPException("Language Server not started")
        try:
            if relative_file_path is not None:
                with self.open_file(relative_file_path):
                    resolved = self.server.send.resolve_code_action(cast(lsp_types.CodeAction, item.raw_action_))
            else:
                resolved = self.server.send.resolve_code_action(cast(lsp_types.CodeAction, item.raw_action_))
        except SolidLSPException as exc:
            if self._is_method_not_found(exc):
                raise SolidLSPException(f"{type(self).__name__} does not support codeAction/resolve.", cause=exc.cause) from exc
            raise
        if not isinstance(resolved, dict):
            return item

        raw_edit = resolved.get("edit")
        workspace_edit: ls_types.WorkspaceEdit | None = cast(ls_types.WorkspaceEdit, raw_edit) if isinstance(raw_edit, dict) else None
        raw_disabled = resolved.get("disabled")
        disabled_reason = item.disabled_reason
        if isinstance(raw_disabled, dict):
            reason_val = raw_disabled.get("reason")
            disabled_reason = str(reason_val) if isinstance(reason_val, str) and reason_val else "disabled"

        cmd_title = item.command_title
        cmd_id = item.command_id
        raw_cmd = resolved.get("command")
        if isinstance(raw_cmd, dict):
            if isinstance(raw_cmd.get("command"), str):
                cmd_id = raw_cmd["command"]
            if isinstance(raw_cmd.get("title"), str):
                cmd_title = raw_cmd["title"]
        confirmation_descriptions = self._extract_confirmation_descriptions(workspace_edit)
        return CodeActionItem(
            action_id=item.action_id,
            title=item.title,
            kind=item.kind,
            is_preferred=item.is_preferred,
            diagnostic_messages=item.diagnostic_messages,
            workspace_edit=workspace_edit,
            command_title=cmd_title,
            command_id=cmd_id,
            disabled_reason=disabled_reason,
            is_resolvable=False,
            requires_confirmation=bool(confirmation_descriptions),
            confirmation_descriptions=confirmation_descriptions,
            raw_action_=None,
        )

    def _collect_raw_diagnostics_in_open_session(
        self,
        relative_file_path: str,
        uri: str,
        published_uri: str,
        diagnostics_before: int,
    ) -> list[dict[str, Any]]:
        """Collect raw LSP ``Diagnostic`` dicts inside an already-open document session."""
        self._prepare_open_document_for_diagnostics(uri)
        raw_diags: list[dict[str, Any]] | None = None
        pull_failed = False

        if self._supports_pull_diagnostics_for_server():
            try:
                pull_resp: Any = self.server.send.text_document_diagnostic(
                    {LSPConstants.TEXT_DOCUMENT: {LSPConstants.URI: uri}}  # type: ignore[arg-type]
                )
            except SolidLSPException as exc:
                if exc.is_language_server_terminated() or self._is_pull_diagnostics_authoritative():
                    raise
                pull_failed = True
                pull_resp = None

            if pull_resp is not None:
                if self._is_pull_diagnostics_authoritative():
                    if not isinstance(pull_resp, dict) or not isinstance(pull_resp.get("items"), list):
                        raise SolidLSPException(
                            f"Pull diagnostics response for {relative_file_path} did not include diagnostic items: {pull_resp}"
                        )
                raw_items = pull_resp.get("items") if isinstance(pull_resp, dict) else None
                if isinstance(raw_items, list):
                    pulled = [dict(d) for d in raw_items if isinstance(d, dict)]
                    if pulled or self._is_pull_diagnostics_authoritative():
                        raw_diags = pulled

        if raw_diags is None:
            self._wait_for_relevant_published_diagnostics(
                published_uri,
                after_generation=diagnostics_before,
                timeout=self._get_published_diagnostics_wait_timeout(pull_failed),
                allow_cached=True,
            )
            raw_diags = self._get_cached_raw_published_diagnostics(published_uri) or []

        return raw_diags

    def request_code_actions(
        self,
        relative_file_path: str,
        *,
        start_line: int | None = None,
        end_line: int | None = None,
        only_kinds: Sequence[str] | None = None,
    ) -> list[CodeActionItem]:
        """
        Request LSP code actions (quick-fixes and refactorings) for ``relative_file_path``.

        Pulls fresh diagnostics inside the **same** ``open_file`` session when supported and forwards
        unmodified raw LSP ``Diagnostic`` payloads (preserving ``source``, ``code``, ``data``, and
        ``tags``) so pull-diagnostic servers like MATLAB's ``LintingSupportProvider`` and
        push-diagnostic servers like Ruff/ESLint/Pyright match diagnostics accurately.
        """
        if not self.server_started:
            raise SolidLSPException("Language Server not started")
        if (start_line is None) != (end_line is None):
            raise ValueError("start_line and end_line must either both be omitted or both be provided.")
        if start_line is not None and end_line is not None and (start_line < 0 or end_line < start_line):
            raise ValueError(f"Invalid line range: start_line={start_line}, end_line={end_line}.")
        if self._capability_advertised("codeActionProvider", "textDocument/codeAction") is False:
            raise SolidLSPException(f"{type(self).__name__} does not support textDocument/codeAction.")

        resolved_uri = self._resolve_file_uri(relative_file_path)
        published_uri = self._get_published_diagnostics_uri(resolved_uri)
        diagnostics_before = self._get_published_diagnostics_generation(published_uri)
        resolve_supported = self._supports_code_action_resolve()

        with self.open_file(relative_file_path) as buf:
            uri = getattr(buf, "uri", None) or resolved_uri
            query_range = self._compute_inclusive_line_range(buf.contents, start_line, end_line, exclusive_next_line=False)
            raw_diags = self._collect_raw_diagnostics_in_open_session(relative_file_path, uri, published_uri, diagnostics_before)

            context_diagnostics = [d for d in raw_diags if self._diagnostic_overlaps_lines(d, start_line, end_line)]
            context: dict[str, Any] = {
                "diagnostics": context_diagnostics,
                "triggerKind": lsp_types.CodeActionTriggerKind.Invoked,
            }
            if only_kinds:
                context["only"] = list(only_kinds)

            try:
                raw_actions = self.server.send.code_action(
                    {
                        "textDocument": {"uri": uri},
                        "range": query_range,
                        "context": context,
                    }  # type: ignore[arg-type]
                )
            except SolidLSPException as exc:
                if self._is_method_not_found(exc):
                    raise SolidLSPException(f"{type(self).__name__} does not support textDocument/codeAction.", cause=exc.cause) from exc
                raise

        return self._normalize_code_action_items(
            list(raw_actions or []),
            only_kinds=only_kinds,
            resolve_supported=resolve_supported,
        )

    def _register_content_modified_retry_methods(self, params: InitializeParams) -> None:
        """
        Reads back `general.staleRequestSupport.retryOnContentModified` from the InitializeParams
        we are about to send and registers it with the underlying `LanguageServerInterface`, so
        that `send_request` only retries `ContentModified` (-32801) responses for methods we have
        actually told the server we will retry (see `LanguageServerInterface.send_request`).
        """
        general_capabilities = cast(dict, params.get("capabilities", {})).get("general", {})
        retry_methods = general_capabilities.get("staleRequestSupport", {}).get("retryOnContentModified", [])
        self.server.set_content_modified_retry_methods(retry_methods)
