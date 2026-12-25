"""
Typed authoritative navigation contracts: deeply immutable targets, source-backed entities,
structured definition/reference outcomes, and the optional language-server extension interface.
"""

# SPDX-License-Identifier: MIT

from __future__ import annotations

import dataclasses
from abc import ABC, abstractmethod
from collections.abc import Iterator, Sequence
from functools import cached_property
from typing import TYPE_CHECKING, Literal, Self, get_args

from sensai.util.string import ToStringMixin

from solidlsp import ls_types
from solidlsp.ls_exceptions import InvalidTextLocationError
from solidlsp.ls_types import SymbolKind
from solidlsp.ls_utils import TextUtils
from solidlsp.symbol_source import SymbolSourceSnapshot, VerifiedSourceView

if TYPE_CHECKING:
    from solidlsp.ls import MutationPlan, RenameRefusal, SafeDeleteRefusal


class SymbolBody(ToStringMixin):
    """
    Representation of the body of a symbol, which allows the extraction of the symbol's text
    from the lines of the file it is defined in.

    Instances that share the same lines buffer are memory-efficient,
    using only 4 integers and a reference to the lines buffer from which the text can be extracted,
    i.e. a core representation of only about 40 bytes per body.
    """

    def __init__(self, lines: Sequence[str], start_line: int, start_col: int, end_line: int, end_col: int) -> None:
        self._lines = lines
        self._start_line = start_line
        self._start_col = start_col
        self._end_line = end_line
        self._end_col = end_col

    def _tostring_excludes(self) -> list[str]:
        return ["_lines"]

    @staticmethod
    def _coordinates_from_symbol(
        symbol: ls_types.UnifiedSymbolInformation,
        lines: Sequence[str] | None = None,
    ) -> tuple[int, int, int, int]:
        if "location" not in symbol:
            raise ValueError("Symbol does not have a location; cannot extract coordinates")
        loc_range = symbol["location"]["range"]
        start_line = loc_range["start"]["line"]
        start_col = loc_range["start"]["character"]
        end_line = loc_range["end"]["line"]
        end_col = loc_range["end"]["character"]
        if lines is not None:
            if 0 <= start_line < len(lines):
                start_col = TextUtils.utf16_col_to_codepoint_col(lines[start_line], start_col)
            if 0 <= end_line < len(lines):
                end_col = TextUtils.utf16_col_to_codepoint_col(lines[end_line], end_col)
        return (start_line, start_col, end_line, end_col)

    @classmethod
    def from_symbol(cls, lines: Sequence[str], symbol: ls_types.UnifiedSymbolInformation) -> Self:
        start_line, start_col, end_line, end_col = cls._coordinates_from_symbol(symbol, lines=lines)
        return cls(lines, start_line, start_col, end_line, end_col)

    def update_coordinates(self, symbol: ls_types.UnifiedSymbolInformation) -> None:
        """
        Updates the coordinates of the symbol body based on changed symbol information.
        This method is designed to be called *only* during high-level symbol creation,
        i.e. during (an override of) `_build_document_symbols_from_raw_symbols`.

        :param symbol: the updated symbol information with updated location.
        """
        start_line, start_col, end_line, end_col = self._coordinates_from_symbol(symbol, lines=self._lines)
        self._start_line = start_line
        self._start_col = start_col
        self._end_line = end_line
        self._end_col = end_col

    def get_text(self) -> str:
        end_line = self._end_line
        end_col = self._end_col
        if not self._lines:
            if self._start_line == 0 and self._start_col == 0 and end_line == 0 and end_col == 0:
                return ""
            raise InvalidTextLocationError(
                f"Symbol range end (line {self._end_line}, col {self._end_col}) is out of bounds for an empty file"
            )
        if end_line >= len(self._lines):
            if end_line == len(self._lines) and end_col == 0:
                # LSP convention: a range covering whole lines through EOF sometimes ends
                # at the start of the following, non-existent line (exactly one line past
                # the last valid index, at column 0). That is well-defined: it means
                # "through EOF", so treat it as ending at the end of the actual last line.
                end_line = len(self._lines) - 1
                end_col = len(self._lines[end_line])
            else:
                # Any other out-of-range end position (further past EOF, or exactly one
                # line past EOF but not at column 0) is not the well-defined convention
                # above; applying the same correction there would silently assume that
                # a column meant for a nonexistent line still applies to the corrected
                # one, which can produce a garbage body. Reject it instead of guessing.
                raise InvalidTextLocationError(
                    f"Symbol range end (line {self._end_line}, col {self._end_col}) is out of bounds "
                    f"for a file with {len(self._lines)} lines"
                )

        if self._start_line >= len(self._lines) or self._start_line > end_line:
            return ""

        # extract relevant lines
        symbol_body = "\n".join(self._lines[self._start_line : end_line + 1])

        # remove leading content from the first line
        symbol_body = symbol_body[self._start_col :]

        # remove trailing content from the last line
        last_line = self._lines[end_line]
        trailing_length = len(last_line) - end_col
        if trailing_length > 0:
            symbol_body = symbol_body[:-trailing_length]

        return symbol_body


NavigationEntityKind = Literal["symbol", "binding", "file", "section"]
NavigationDeclarationRole = Literal["definition", "prototype", "implementation"]
NamedNavigationMatchMode = Literal["exact", "suffix"]
ReferenceRole = Literal["declaration", "identifier", "import", "metaclass", "string_dispatch", "run_script"]
NON_DECLARATION_REFERENCE_ROLES: frozenset[ReferenceRole] = frozenset(
    {"identifier", "import", "metaclass", "string_dispatch", "run_script"}
)
REFERENCE_ROLES: frozenset[ReferenceRole] = NON_DECLARATION_REFERENCE_ROLES | frozenset[ReferenceRole]({"declaration"})
DefinitionStatus = Literal["resolved", "external", "ambiguous", "unsupported", "not_found"]
AmbiguityCode = Literal["import_scope", "wildcard_import", "inherited_member", "inherited_property_type"]
ReferenceCompletenessStatus = Literal["complete", "partial", "unsupported"]
ImplementationCompletenessStatus = Literal["complete", "partial", "unsupported"]
ReferenceSymbolScope = Literal["file", "class", "workspace"]
OutgoingCallerKind = Literal[
    "function",
    "local_function",
    "nested_function",
    "method",
    "static_method",
    "constructor",
    "script",
]
OutgoingCallTargetKind = Literal[
    "function",
    "local_function",
    "nested_function",
    "private_function",
    "method",
    "static_method",
    "constructor",
    "class",
    "script",
    "builtin",
    "unknown",
]
OutgoingCallEdgeKind = Literal[
    "direct_call",
    "constructor",
    "superclass_call",
    "function_handle",
    "arguments_validator",
    "dynamic_literal_call",
]

_VALID_OUTGOING_TARGET_KINDS = frozenset(
    {
        "function",
        "local_function",
        "nested_function",
        "private_function",
        "method",
        "static_method",
        "constructor",
        "class",
        "script",
        "builtin",
        "unknown",
    }
)

OutgoingCallUnresolvedKind = Literal[
    "untyped_receiver",
    "indirect_handle_call",
    "dynamic_dispatch",
    "eval_taint",
    "ambiguous",
    "release_ambiguous",
    "unsupported",
    "not_found",
    "unverified_target",
    "filtered_target",
]


ExternalTargetOrigin = Literal["file", "metadata", "builtin"]
ExternalFileTargetKind = Literal["class", "function", "method", "property", "event", "script", "unknown"]
ExternalMetadataTargetKind = Literal["class", "method", "property"]
ExternalBuiltinTargetKind = Literal["builtin"]
ExternalTargetKind = ExternalFileTargetKind | ExternalBuiltinTargetKind

_VALID_EXTERNAL_FILE_KINDS = frozenset({"class", "function", "method", "property", "event", "script", "unknown"})
_VALID_EXTERNAL_METADATA_KINDS = frozenset({"class", "method", "property"})


def _require_non_negative_int(value: int, field_name: str) -> None:
    if type(value) is not int or value < 0:
        raise ValueError(f"{field_name} must be a non-negative integer, got {value!r}.")


def _require_non_empty_str(value: str, field_name: str) -> None:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field_name} must be a non-empty string.")


def _require_non_blank_str(value: str, field_name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-blank string.")


@dataclasses.dataclass(frozen=True, kw_only=True)
class NavigationPosition:
    """
    Immutable 0-based UTF-16 LSP position within a verified analysis view.
    """

    line: int
    character: int

    def __post_init__(self) -> None:
        _require_non_negative_int(self.line, "line")
        _require_non_negative_int(self.character, "character")

    def to_lsp_position(self) -> ls_types.Position:
        """
        :return: LSP ``Position`` dictionary representation
        """
        return {"line": self.line, "character": self.character}


@dataclasses.dataclass(frozen=True, kw_only=True)
class NavigationRange:
    """
    Immutable 0-based UTF-16 LSP range within a verified analysis view.
    """

    start: NavigationPosition
    end: NavigationPosition

    def __post_init__(self) -> None:
        if (self.start.line, self.start.character) > (self.end.line, self.end.character):
            raise ValueError(f"NavigationRange start {self.start} cannot follow end {self.end}.")

    def to_lsp_range(self) -> ls_types.Range:
        """
        :return: LSP ``Range`` dictionary representation
        """
        return {
            "start": self.start.to_lsp_position(),
            "end": self.end.to_lsp_position(),
        }


@dataclasses.dataclass(frozen=True, kw_only=True)
class NavigationPathSegment:
    """
    Immutable symbol-path segment with optional 0-based overload index.
    """

    name: str
    overload_index: int | None = None

    def __post_init__(self) -> None:
        _require_non_empty_str(self.name, "name")
        if self.overload_index is not None:
            _require_non_negative_int(self.overload_index, "overload_index")


@dataclasses.dataclass(frozen=True, kw_only=True)
class NavigationNamePathSelector:
    """
    Immutable file-scoped structured name-path selector restricted to exact or suffix matching.
    """

    segments: tuple[NavigationPathSegment, ...]
    match_mode: NamedNavigationMatchMode

    def __post_init__(self) -> None:
        if not isinstance(self.segments, tuple) or not self.segments:
            raise ValueError("segments must be a non-empty tuple of NavigationPathSegment.")
        if self.match_mode not in ("exact", "suffix"):
            raise ValueError(f"match_mode must be 'exact' or 'suffix', got {self.match_mode!r}.")


@dataclasses.dataclass(frozen=True, kw_only=True)
class NavigationQualifiedNameSelector:
    """
    Immutable file-scoped structured qualified-name selector restricted to exact or suffix matching.
    """

    qualified_path: str
    match_mode: NamedNavigationMatchMode
    overload_index: int | None = None
    local_segments: tuple[NavigationPathSegment, ...] = ()

    def __post_init__(self) -> None:
        _require_non_empty_str(self.qualified_path, "qualified_path")
        if self.match_mode not in ("exact", "suffix"):
            raise ValueError(f"match_mode must be 'exact' or 'suffix', got {self.match_mode!r}.")
        if self.overload_index is not None:
            _require_non_negative_int(self.overload_index, "overload_index")
        if not isinstance(self.local_segments, tuple):
            raise TypeError("local_segments must be a tuple of NavigationPathSegment.")


NamedNavigationSelector = NavigationNamePathSelector | NavigationQualifiedNameSelector


@dataclasses.dataclass(frozen=True, kw_only=True)
class BoundPositionTarget:
    """
    Immutable navigation target binding a UTF-16 position to the exact source snapshot used to select it.
    """

    source: SymbolSourceSnapshot
    position: NavigationPosition


@dataclasses.dataclass(frozen=True, kw_only=True)
class BoundNameTarget:
    """A file-scoped selector bound to the exact source revision used for selection."""

    source: SymbolSourceSnapshot
    selector: NamedNavigationSelector


BoundSymbolTarget = BoundNameTarget | BoundPositionTarget


class AuthoritativeMutations(ABC):
    """Plan complete workspace edits against an explicit source revision."""

    @abstractmethod
    def plan_rename(self, target: BoundSymbolTarget, new_name: str) -> MutationPlan | RenameRefusal:
        """Plan a rename or return the reason for refusing the request."""

    @abstractmethod
    def plan_safe_delete(self, target: BoundSymbolTarget) -> MutationPlan | SafeDeleteRefusal:
        """Plan a deletion or return the reason for refusing the request."""


@dataclasses.dataclass(frozen=True, kw_only=True)
class ScriptTarget:
    """
    Immutable outgoing-calls target binding a plain script file to its exact captured source snapshot.
    """

    source: SymbolSourceSnapshot


OutgoingTarget = BoundNameTarget | ScriptTarget


@dataclasses.dataclass(frozen=True, kw_only=True)
class NavigationEntity:
    """
    Immutable, picklable, source-backed navigation entity returned by an authoritative server.
    """

    id: str
    entity_kind: NavigationEntityKind
    uri: str
    relative_path: str
    absolute_path: str
    name: str
    name_path: str
    container_name: str
    symbol_kind: SymbolKind
    range: NavigationRange
    selection_range: NavigationRange
    source_snapshot: SymbolSourceSnapshot
    qualified_name: str | None = None
    overload_index: int | None = None
    declaration_role: NavigationDeclarationRole | None = None
    body: SymbolBody | None = None

    def to_unified_symbol(self) -> ls_types.UnifiedSymbolInformation:
        """
        Converts this navigation entity into a Serena :class:`UnifiedSymbolInformation`
        preserving its server-owned names, physical ranges, source snapshot, and optional body.

        :return: unified symbol dictionary with attached ``source_snapshot``
        """
        lsp_range = self.range.to_lsp_range()
        lsp_sel_range = self.selection_range.to_lsp_range()
        node = ls_types.UnifiedSymbolInformation(
            name=self.name,
            kind=self.symbol_kind,
            range=lsp_range,
            selectionRange=lsp_sel_range,
            location=ls_types.Location(
                uri=self.uri,
                range=lsp_range,
                absolutePath=self.absolute_path,
                relativePath=self.relative_path,
            ),
            containerName=self.container_name,
            name_path=self.name_path,
            source_snapshot=self.source_snapshot,
            children=[],
        )
        if self.qualified_name is not None:
            node["qualified_name"] = self.qualified_name
        if self.overload_index is not None:
            node["overload_idx"] = self.overload_index
        if self.body is not None:
            node["body"] = self.body
        return node


@dataclasses.dataclass(frozen=True, kw_only=True)
class FileExternalTarget:
    """
    Immutable verified external symbol backed by a canonical file URI outside all workspace roots.
    """

    qualified_name: str
    kind: ExternalFileTargetKind
    uri: str
    origin: Literal["file"] = "file"

    def __post_init__(self) -> None:
        if self.origin != "file":
            raise ValueError(f"FileExternalTarget.origin must be 'file', got {self.origin!r}.")
        _require_non_blank_str(self.qualified_name, "qualified_name")
        if self.kind not in _VALID_EXTERNAL_FILE_KINDS:
            raise ValueError(f"FileExternalTarget.kind invalid: {self.kind!r}.")
        _require_non_blank_str(self.uri, "uri")
        if not self.uri.startswith("file://"):
            raise ValueError(f"FileExternalTarget.uri must start with 'file://', got {self.uri!r}.")


@dataclasses.dataclass(frozen=True, kw_only=True)
class MetadataExternalTarget:
    """
    Immutable verified external symbol identified through MATLAB class or member metadata.
    """

    qualified_name: str
    kind: ExternalMetadataTargetKind
    origin: Literal["metadata"] = "metadata"

    def __post_init__(self) -> None:
        if self.origin != "metadata":
            raise ValueError(f"MetadataExternalTarget.origin must be 'metadata', got {self.origin!r}.")
        _require_non_blank_str(self.qualified_name, "qualified_name")
        if self.kind not in _VALID_EXTERNAL_METADATA_KINDS:
            raise ValueError(f"MetadataExternalTarget.kind invalid: {self.kind!r}.")


@dataclasses.dataclass(frozen=True, kw_only=True)
class BuiltinExternalTarget:
    """
    Immutable verified external symbol confirmed as a MATLAB built-in.
    """

    qualified_name: str
    origin: Literal["builtin"] = "builtin"
    kind: Literal["builtin"] = "builtin"

    def __post_init__(self) -> None:
        if self.origin != "builtin":
            raise ValueError(f"BuiltinExternalTarget.origin must be 'builtin', got {self.origin!r}.")
        if self.kind != "builtin":
            raise ValueError(f"BuiltinExternalTarget.kind must be 'builtin', got {self.kind!r}.")
        _require_non_blank_str(self.qualified_name, "qualified_name")


ExternalNavigationTarget = FileExternalTarget | MetadataExternalTarget | BuiltinExternalTarget


@dataclasses.dataclass(frozen=True, kw_only=True)
class LocalDefinitionCandidate:
    """
    Immutable local ambiguity candidate backed by a verified navigation entity.
    """

    label: str
    entity: NavigationEntity


@dataclasses.dataclass(frozen=True, kw_only=True)
class ExternalDefinitionCandidate:
    """
    Immutable external ambiguity candidate carrying a verified external target.
    """

    label: str
    target: ExternalNavigationTarget

    def __post_init__(self) -> None:
        _require_non_blank_str(self.label, "label")
        if not isinstance(self.target, ExternalNavigationTarget):
            raise TypeError(f"ExternalDefinitionCandidate.target must be an ExternalNavigationTarget, got {type(self.target).__name__}.")


@dataclasses.dataclass(frozen=True, kw_only=True)
class LabelOnlyDefinitionCandidate:
    """
    Immutable ambiguity candidate carrying only a display label without verified target evidence.
    """

    label: str

    def __post_init__(self) -> None:
        _require_non_blank_str(self.label, "label")


NavigationDefinitionCandidate = LocalDefinitionCandidate | ExternalDefinitionCandidate | LabelOnlyDefinitionCandidate


@dataclasses.dataclass(frozen=True, kw_only=True)
class AuthoritativeDefinitionResult:
    """
    Immutable result of a source-bound authoritative declaration lookup.
    """

    status: DefinitionStatus
    declarations: tuple[NavigationEntity, ...] = ()
    reason: str | None = None
    external_target: ExternalNavigationTarget | None = None
    candidates: tuple[NavigationDefinitionCandidate, ...] = ()
    ambiguity_codes: tuple[AmbiguityCode, ...] = ()
    dropped_locations: tuple[DroppedReferenceLocation, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.candidates, tuple):
            raise TypeError("AuthoritativeDefinitionResult.candidates must be a tuple.")
        if not isinstance(self.ambiguity_codes, tuple):
            raise TypeError("AuthoritativeDefinitionResult.ambiguity_codes must be a tuple.")
        if not isinstance(self.dropped_locations, tuple):
            raise TypeError("AuthoritativeDefinitionResult.dropped_locations must be a tuple.")
        if self.status == "ambiguous" and not self.ambiguity_codes:
            raise ValueError("An ambiguous definition result requires at least one ambiguity code.")
        if self.status != "ambiguous" and self.ambiguity_codes:
            raise ValueError("Ambiguity codes are only valid for an ambiguous definition result.")

    @property
    def primary_declaration(self) -> NavigationEntity | None:
        """
        :return: server-selected primary declaration entity, or ``None`` if unresolved
        """
        return self.declarations[0] if self.declarations else None


ReferenceOwnerIssue = Literal[
    "source_unavailable",
    "parse_error",
    "out_of_bounds",
    "ambiguous_callable",
    "ambiguous_section",
    "ambiguous_class",
    "boundary_straddle",
]


_VALID_REFERENCE_OWNER_ISSUES = frozenset(
    {
        "source_unavailable",
        "parse_error",
        "out_of_bounds",
        "ambiguous_callable",
        "ambiguous_section",
        "ambiguous_class",
        "boundary_straddle",
    }
)


@dataclasses.dataclass(frozen=True, kw_only=True)
class AuthoritativeReferenceOccurrence:
    """
    Immutable verified reference occurrence paired with its physical owner (or explicit unresolved issue/reason).
    """

    uri: str
    relative_path: str
    absolute_path: str
    range: NavigationRange
    role: ReferenceRole
    source_snapshot: SymbolSourceSnapshot
    owner: NavigationEntity | None = None
    unresolved_owner_issue: ReferenceOwnerIssue | None = None
    unresolved_owner_reason: str | None = None

    def __post_init__(self) -> None:
        if self.owner is not None and (self.unresolved_owner_issue is not None or self.unresolved_owner_reason is not None):
            raise ValueError("A reference occurrence with a resolved owner cannot carry unresolved owner metadata.")
        if self.unresolved_owner_issue is not None and self.unresolved_owner_issue not in _VALID_REFERENCE_OWNER_ISSUES:
            raise ValueError(f"Invalid unresolved_owner_issue: {self.unresolved_owner_issue!r}.")
        if self.unresolved_owner_reason is not None and (
            not isinstance(self.unresolved_owner_reason, str) or not self.unresolved_owner_reason.strip()
        ):
            raise ValueError("unresolved_owner_reason must be a non-blank string when provided.")


ReferenceCandidateCause = Literal[
    "conditional_import",
    "dynamic_dispatch",
    "inheritance",
    "unverified_reference",
    "ambiguous_reference",
    "script_argument_uncertain",
    "script_target_unresolved",
    "script_effects_unverified",
    "script_variable_conflict",
    "caller_variable_conflict",
    "script_scope_uncertain",
]

_VALID_REFERENCE_CANDIDATE_CAUSES: frozenset[str] = frozenset(get_args(ReferenceCandidateCause))


@dataclasses.dataclass(frozen=True, kw_only=True)
class NavigationUnresolvedCandidate:
    """
    A possible match whose identity could not be confirmed.
    """

    uri: str
    range: NavigationRange
    expression: str
    cause_code: ReferenceCandidateCause
    reason: str
    relative_path: str | None = None

    def __post_init__(self) -> None:
        _require_non_blank_str(self.uri, "uri")
        _require_non_blank_str(self.expression, "expression")
        if self.cause_code not in _VALID_REFERENCE_CANDIDATE_CAUSES:
            raise ValueError(f"Invalid NavigationUnresolvedCandidate.cause_code: {self.cause_code!r}.")
        _require_non_blank_str(self.reason, "reason")


NavigationDiagnosticKind = Literal[
    "failed_files", "skipped_files", "unresolved_candidates", "unresolved_superclasses", "inheritance_cycles"
]
NavigationCoverageCause = Literal[
    NavigationDiagnosticKind, "unresolved_owners", "workspace_discovery", "release_unavailable", "unverified_implementation"
]


@dataclasses.dataclass(frozen=True, kw_only=True)
class DroppedNavigationDiagnostic:
    """Record the category and admission decision without retaining rejected details."""

    kind: NavigationDiagnosticKind
    reason: str


@dataclasses.dataclass(frozen=True, kw_only=True)
class NavigationDroppedLocation:
    """
    Immutable record describing a non-target occurrence or owner dropped by local project policy.
    """

    uri: str
    path: str | None
    reason: str


DroppedLocationReason = Literal["outside_repository", "nonexistent_path", "ignored_path", "invalid_item"]


@dataclasses.dataclass(frozen=True, kw_only=True)
class DroppedReferenceLocation:
    """A reference location excluded during project admission."""

    uri: str
    reason: DroppedLocationReason
    path: str | None = None


SymbolQueryLimitation = Literal["workspace_discovery", "indexing_failed", "indexing_timeout", "content_modified", "timeout"]
SymbolQueryUnsupportedCode = Literal["matlab_unavailable", "indexing_disabled", "outside_workspace", "not_indexed", "unsupported_provider"]


@dataclasses.dataclass(frozen=True, kw_only=True)
class SymbolQueryCoverage:
    """Evidence for one symbol query across all participating language servers.

    :ivar failed_files: Admitted paths that could not be indexed.
    :ivar skipped_files: Admitted paths excluded by the indexer's file size limit.
    :ivar dropped_diagnostics: One path-free record per excluded diagnostic.
    :ivar unsupported_codes: One code for each provider that could not run the query.
    """

    failed_files: tuple[str, ...] = ()
    skipped_files: tuple[str, ...] = ()
    dropped_diagnostics: tuple[DroppedNavigationDiagnostic, ...] = ()
    dropped_locations: tuple[DroppedReferenceLocation, ...] = ()
    limitations: tuple[SymbolQueryLimitation, ...] = ()
    unsupported_codes: tuple[SymbolQueryUnsupportedCode, ...] = ()
    provider_count: int = 1

    def __post_init__(self) -> None:
        evidence = (
            self.failed_files,
            self.skipped_files,
            self.dropped_diagnostics,
            self.dropped_locations,
            self.limitations,
            self.unsupported_codes,
        )
        if not all(isinstance(items, tuple) for items in evidence):
            raise TypeError("Symbol query evidence must use immutable tuples.")
        if len(self.unsupported_codes) > self.provider_count:
            raise ValueError("Each provider can report at most one unsupported code.")

    @property
    def status(self) -> Literal["complete", "partial", "unsupported"]:
        """Determine completeness from all providers, including those with no matches."""
        if self.unsupported_codes and len(self.unsupported_codes) == self.provider_count:
            return "unsupported"
        if (
            self.failed_files
            or self.skipped_files
            or self.dropped_diagnostics
            or self.dropped_locations
            or self.limitations
            or self.unsupported_codes
        ):
            return "partial"
        return "complete"

    @property
    def failed_count(self) -> int:
        """Total failed files, including those whose paths were withheld."""
        return len(self.failed_files) + sum(item.kind == "failed_files" for item in self.dropped_diagnostics)

    @property
    def skipped_count(self) -> int:
        """Total skipped files, including those whose paths were withheld."""
        return len(self.skipped_files) + sum(item.kind == "skipped_files" for item in self.dropped_diagnostics)

    @classmethod
    def combine(cls, parts: list[SymbolQueryCoverage]) -> SymbolQueryCoverage:
        """Merge admitted identities and keep each path-free exclusion separately."""
        if len(parts) == 1:
            return parts[0]
        return cls(
            failed_files=tuple(dict.fromkeys(path for part in parts for path in part.failed_files)),
            skipped_files=tuple(dict.fromkeys(path for part in parts for path in part.skipped_files)),
            dropped_diagnostics=tuple(item for part in parts for item in part.dropped_diagnostics),
            dropped_locations=tuple(item for part in parts for item in part.dropped_locations),
            limitations=tuple(dict.fromkeys(code for part in parts for code in part.limitations)),
            unsupported_codes=tuple(code for part in parts for code in part.unsupported_codes),
            provider_count=sum(part.provider_count for part in parts),
        )


@dataclasses.dataclass(frozen=True, kw_only=True)
class ReferenceCoverage:
    """Completeness of one reference search, independent of how its matches are displayed.

    :ivar coverage_causes: Analysis limitations and causes derived before project admission.
    :ivar unresolved_candidates: Admitted possible matches.
    :ivar unresolved_owners: Confirmed sites without a unique enclosing symbol.
    """

    status: ReferenceCompletenessStatus = "complete"
    reason: str | None = None
    symbol_scope: ReferenceSymbolScope | None = "workspace"
    failed_files: tuple[str, ...] = ()
    skipped_files: tuple[str, ...] = ()
    unresolved_candidates: tuple[NavigationUnresolvedCandidate, ...] = ()
    unresolved_owners: tuple[AuthoritativeReferenceOccurrence, ...] = ()
    dropped_locations: tuple[DroppedReferenceLocation, ...] = ()
    coverage_causes: tuple[NavigationCoverageCause, ...] = ()
    dropped_diagnostics: tuple[DroppedNavigationDiagnostic, ...] = ()

    def __post_init__(self) -> None:
        evidence = (
            self.failed_files,
            self.skipped_files,
            self.unresolved_candidates,
            self.unresolved_owners,
            self.dropped_locations,
            self.coverage_causes,
            self.dropped_diagnostics,
        )
        if not all(isinstance(items, tuple) for items in evidence):
            raise TypeError("Reference evidence must use immutable tuples.")
        if self.status == "complete" and any(evidence):
            object.__setattr__(self, "status", "partial")

    @property
    def unresolved_counts(self) -> dict[str, int]:
        """Count possible matches and confirmed sites with unknown owners independently."""
        return {"unresolved_candidates": len(self.unresolved_candidates), "unresolved_owners": len(self.unresolved_owners)}


@dataclasses.dataclass(frozen=True, kw_only=True)
class AuthoritativeReferencesResult:
    """Source-backed occurrences and coverage of the selected target."""

    target: NavigationEntity | None
    occurrences: tuple[AuthoritativeReferenceOccurrence, ...] = ()
    coverage: ReferenceCoverage = dataclasses.field(default_factory=ReferenceCoverage)

    def iter_owned_occurrences(
        self,
        *,
        include_file_symbols: bool,
        include_kinds: Sequence[SymbolKind] | None = None,
        exclude_kinds: Sequence[SymbolKind] | None = None,
    ) -> Iterator[AuthoritativeReferenceOccurrence]:
        """Yield resolved occurrences that survive owner and kind selection in response order."""
        for occurrence in self.occurrences:
            owner = occurrence.owner
            if owner is None:
                continue
            if not include_file_symbols and owner.entity_kind == "file":
                continue
            if include_kinds is not None and owner.symbol_kind not in include_kinds:
                continue
            if exclude_kinds is not None and owner.symbol_kind in exclude_kinds:
                continue
            yield occurrence


UnresolvedSuperclassCause = Literal[
    "failed_file",
    "not_found",
    "metadata_error",
    "metadata_unavailable",
]


_VALID_UNRESOLVED_SUPERCLASS_CAUSES = frozenset(
    {
        "failed_file",
        "not_found",
        "metadata_error",
        "metadata_unavailable",
    }
)


@dataclasses.dataclass(frozen=True, kw_only=True)
class NavigationUnresolvedSuperclass:
    """
    Immutable record describing an unresolved superclass encountered during implementation lookup.
    """

    subclass_uri: str
    subclass_name: str
    superclass_name: str
    reason: str
    cause: UnresolvedSuperclassCause | None = None
    subclass_relative_path: str | None = None

    def __post_init__(self) -> None:
        _require_non_blank_str(self.subclass_uri, "subclass_uri")
        _require_non_blank_str(self.subclass_name, "subclass_name")
        _require_non_blank_str(self.superclass_name, "superclass_name")
        _require_non_blank_str(self.reason, "reason")
        if self.cause is not None and self.cause not in _VALID_UNRESOLVED_SUPERCLASS_CAUSES:
            raise ValueError(f"Invalid NavigationUnresolvedSuperclass.cause: {self.cause!r}.")


@dataclasses.dataclass(frozen=True, kw_only=True)
class NavigationHierarchyCycle:
    """
    Immutable record describing an inheritance cycle detected during implementation lookup.
    """

    classes: tuple[str, ...]
    uris: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.classes, tuple) or not self.classes or any(not isinstance(c, str) or not c.strip() for c in self.classes):
            raise ValueError("NavigationHierarchyCycle.classes must be a non-empty tuple of non-blank strings.")
        if not isinstance(self.uris, tuple) or any(not isinstance(u, str) or not u.strip() for u in self.uris):
            raise ValueError("NavigationHierarchyCycle.uris must be a tuple of non-blank strings.")


@dataclasses.dataclass(frozen=True, kw_only=True)
class ImplementationCoverage:
    """Completeness of an implementation search, independent of its presentation.

    :ivar coverage_causes: Analysis limitations and causes identified before project admission.
    :ivar dropped_locations: Implementation sites excluded by project policy.
    :ivar dropped_diagnostics: Path-free evidence of excluded diagnostics.
    :ivar dropped_symbol_locations: Admitted locations that could not be resolved to symbols.
    """

    unsupported_reason: str | None = None
    partial_reason: str | None = None
    failed_files: tuple[str, ...] = ()
    skipped_files: tuple[str, ...] = ()
    unresolved_superclasses: tuple[NavigationUnresolvedSuperclass, ...] = ()
    cycles: tuple[NavigationHierarchyCycle, ...] = ()
    dropped_locations: tuple[DroppedReferenceLocation, ...] = ()
    coverage_causes: tuple[NavigationCoverageCause, ...] = ()
    dropped_diagnostics: tuple[DroppedNavigationDiagnostic, ...] = ()
    dropped_symbol_locations: tuple[str, ...] = ()
    status: ImplementationCompletenessStatus = dataclasses.field(init=False)

    def __post_init__(self) -> None:
        # preserve the original outcome even when an unsupported lookup carries diagnostics
        evidence = (
            self.failed_files,
            self.skipped_files,
            self.unresolved_superclasses,
            self.cycles,
            self.dropped_locations,
            self.coverage_causes,
            self.dropped_diagnostics,
            self.dropped_symbol_locations,
        )
        if not all(isinstance(items, tuple) for items in evidence):
            raise TypeError("Implementation evidence must use immutable tuples.")
        if self.unsupported_reason is not None:
            status = "unsupported"
        elif self.partial_reason or any(evidence):
            status = "partial"
        else:
            status = "complete"
        object.__setattr__(self, "status", status)

    @property
    def reason(self) -> str | None:
        """Explain unavailable searches and losses during generic symbol resolution."""
        if self.unsupported_reason is not None:
            return self.unsupported_reason
        dropped = self.dropped_symbol_locations
        if not dropped:
            return self.partial_reason

        # report a bounded sample of admitted locations
        sample = ", ".join(dropped[:3])
        suffix = "..." if len(dropped) > 3 else ""
        summary = f"Failed to resolve implementing symbol for {len(dropped)} implementation location(s) ({sample}{suffix})."
        return f"{self.partial_reason} {summary}" if self.partial_reason else summary

    def with_dropped_symbols(self, locations: list[str]) -> ImplementationCoverage:
        """Include only additional losses during location-to-symbol resolution."""
        if not locations:
            return self
        return dataclasses.replace(self, dropped_symbol_locations=(*self.dropped_symbol_locations, *locations))


AuthoritativeImplementationTarget = NavigationEntity | ExternalNavigationTarget


@dataclasses.dataclass(frozen=True, kw_only=True)
class AuthoritativeImplementationsResult:
    """Source-backed implementations and coverage of the selected target."""

    target: AuthoritativeImplementationTarget | None
    implementations: tuple[NavigationEntity, ...] = ()
    coverage: ImplementationCoverage = dataclasses.field(default_factory=ImplementationCoverage)


@dataclasses.dataclass(frozen=True, kw_only=True)
class WorkspaceCallee:
    """
    Immutable verified workspace outgoing-call target paired with its server classification.
    """

    entity: NavigationEntity
    kind: OutgoingCallTargetKind

    def __post_init__(self) -> None:
        if not isinstance(self.entity, NavigationEntity):
            raise TypeError(f"WorkspaceCallee.entity must be a NavigationEntity, got {type(self.entity).__name__}.")
        if self.kind not in _VALID_OUTGOING_TARGET_KINDS or self.kind == "unknown":
            raise ValueError(f"WorkspaceCallee.kind invalid: {self.kind!r}.")


@dataclasses.dataclass(frozen=True, kw_only=True)
class CallEdge:
    """
    Immutable verified depth-1 outgoing call edge from a single call-site occurrence.
    """

    callee: WorkspaceCallee | ExternalNavigationTarget
    edge_kind: OutgoingCallEdgeKind
    is_virtual_dispatch: bool


@dataclasses.dataclass(frozen=True, kw_only=True)
class ResolvedCallSite:
    """
    Immutable resolved call-site occurrence carrying one or more verified outgoing edges.
    """

    range: NavigationRange
    expression: str
    edges: tuple[CallEdge, ...]

    def __post_init__(self) -> None:
        _require_non_empty_str(self.expression, "expression")
        if not isinstance(self.edges, tuple) or not self.edges:
            raise ValueError("ResolvedCallSite.edges must be a non-empty tuple of CallEdge.")


@dataclasses.dataclass(frozen=True, kw_only=True)
class UnresolvedCallSite:
    """
    Immutable unresolved call-site occurrence carrying an explicit issue kind, reason, and optional candidates.
    For an ambiguous site, ``reason`` is generated from ``ambiguity_codes`` after project admission.
    """

    range: NavigationRange
    expression: str
    issue: OutgoingCallUnresolvedKind
    reason: str
    candidates: tuple[NavigationDefinitionCandidate, ...] = ()
    ambiguity_codes: tuple[AmbiguityCode, ...] = ()

    def __post_init__(self) -> None:
        _require_non_empty_str(self.expression, "expression")
        _require_non_empty_str(self.reason, "reason")
        if not isinstance(self.candidates, tuple):
            raise TypeError("UnresolvedCallSite.candidates must be a tuple.")
        if not isinstance(self.ambiguity_codes, tuple):
            raise TypeError("UnresolvedCallSite.ambiguity_codes must be a tuple.")
        if self.issue == "ambiguous" and not self.ambiguity_codes:
            raise ValueError("An ambiguous call site requires at least one ambiguity code.")
        if self.issue != "ambiguous" and self.ambiguity_codes:
            raise ValueError("Ambiguity codes are only valid for an ambiguous call site.")


OutgoingCallSite = ResolvedCallSite | UnresolvedCallSite


@dataclasses.dataclass(frozen=True, kw_only=True)
class AuthoritativeOutgoingResult:
    """
    Immutable result of a source-verified depth-1 outgoing calls lookup.
    """

    caller: NavigationEntity | None = None
    caller_kind: OutgoingCallerKind | None = None
    prototype: NavigationEntity | None = None
    sites: tuple[OutgoingCallSite, ...] = ()
    dropped_locations: tuple[NavigationDroppedLocation, ...] = ()
    unsupported_reason: str | None = None
    best_effort_note: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.sites, tuple) or not isinstance(self.dropped_locations, tuple):
            raise TypeError("Outgoing sites and dropped locations must be tuples.")
        if self.unsupported_reason is not None:
            if not self.unsupported_reason.strip():
                raise ValueError("An unsupported outgoing request requires a non-blank reason.")
            if (
                self.caller is not None
                or self.caller_kind is not None
                or self.prototype is not None
                or self.sites
                or self.dropped_locations
                or self.best_effort_note is not None
            ):
                raise ValueError("An unsupported outgoing request cannot carry analysis evidence.")
        else:
            if self.caller is None or self.caller_kind is None:
                raise ValueError("An analyzed outgoing request requires a caller and caller kind.")
            if self.best_effort_note is not None and not self.best_effort_note.strip():
                raise ValueError("best_effort_note must be non-blank when provided.")

    @cached_property
    def _unresolved_sites(self) -> tuple[UnresolvedCallSite, ...]:
        return tuple(site for site in self.sites if isinstance(site, UnresolvedCallSite))

    @property
    def unresolved_sites(self) -> tuple[UnresolvedCallSite, ...]:
        """Unresolved occurrences in caller order after project filtering."""
        return self._unresolved_sites

    @property
    def status(self) -> Literal["complete", "partial", "unsupported"]:
        """Completeness of the retained calls, including lost targets and best-effort LSP call hierarchy."""
        if self.unsupported_reason is not None:
            return "unsupported"
        return "partial" if self.unresolved_sites or self.dropped_locations or self.best_effort_note is not None else "complete"


class AuthoritativeNavigation(ABC):
    """
    Typed navigation extension implemented by language servers that own declaration selection,
    named reference selection, physical owner attribution, and committed source evidence.
    """

    @abstractmethod
    def validate_source_path(self, relative_file_path: str, source: SymbolSourceSnapshot | None = None) -> None:
        """Check path admission and the identity of an optional snapshot before reading its source."""

    @abstractmethod
    def capture_source_view(self, relative_file_path: str) -> tuple[SymbolSourceSnapshot, VerifiedSourceView]:
        """
        Captures an exact source snapshot and matching verified analysis view for ``relative_file_path``
        without opening a closed file.

        :param relative_file_path: repository-relative file path
        :return: tuple ``(snapshot, verified_view)``
        """

    @abstractmethod
    def resolve_definition(
        self,
        target: BoundPositionTarget,
        *,
        include_body: bool = False,
    ) -> AuthoritativeDefinitionResult:
        """
        Resolves the declaration(s) of the symbol at a source-bound position.

        :param target: bound position target carrying the exact source snapshot
        :param include_body: whether to attach verified :class:`SymbolBody` objects to resolved entities
        :return: authoritative definition result
        """

    @abstractmethod
    def parse_named_selector(self, name_path: str) -> NamedNavigationSelector:
        """
        Parses a caller-supplied symbol name path into a file-scoped exact or suffix
        :data:`NamedNavigationSelector`.

        :param name_path: symbol name path pattern (leading ``/`` for exact, otherwise suffix)
        :return: structured immutable selector
        """

    def bind_name_target(self, relative_file_path: str, name_path: str) -> BoundNameTarget:
        """Bind a named selector to the current buffer or disk revision of one file."""
        selector = self.parse_named_selector(name_path)
        source, _ = self.capture_source_view(relative_file_path)
        return BoundNameTarget(source=source, selector=selector)

    @abstractmethod
    def resolve_references(
        self,
        target: BoundSymbolTarget,
        *,
        include_declaration: bool = False,
        include_imports: bool = False,
        include_body: bool = False,
    ) -> AuthoritativeReferencesResult:
        """
        Resolves references and physical owners for a source-bound position or named selector.

        :param target: source-bound position or named target
        :param include_declaration: whether declaration occurrences are retained
        :param include_imports: whether import occurrences are retained
        :param include_body: whether to attach verified :class:`SymbolBody` objects to owner/target entities
        :return: authoritative references result
        """

    @abstractmethod
    def resolve_implementations(
        self,
        target: BoundSymbolTarget,
        *,
        include_body: bool = False,
    ) -> AuthoritativeImplementationsResult:
        """
        Resolves concrete implementing symbols for a source-bound position or named selector.

        :param target: source-bound position or named target
        :param include_body: whether to attach verified :class:`SymbolBody` objects to implementing entities
        :return: authoritative implementations result
        """

    @abstractmethod
    def resolve_outgoing_calls(self, target: OutgoingTarget) -> AuthoritativeOutgoingResult:
        """
        Resolves verified depth-1 outgoing call sites for a source-bound callable or script.

        :param target: source-bound named target or script
        :return: authoritative outgoing calls result
        """
