# SPDX-License-Identifier: GPL-3.0-or-later

import copy
import hashlib
import json
import logging
import os
from abc import ABC, abstractmethod
from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from time import perf_counter
from typing import Any, Generic, Literal, NotRequired, Self, TypedDict, TypeVar
from urllib.parse import urlparse

from sensai.util.string import ToStringMixin

import serena.jetbrains.jetbrains_types as jb
from serena.util.file_system import normalize_platform_path
from serena.workspace_read import WorkspaceRead
from solidlsp import SolidLanguageServer, ls_types
from solidlsp.field_analysis import FieldPathUsagesResult, StructShapeResult, StructShapeSiteMode
from solidlsp.ls import (
    DefinitionCandidate,
    DefinitionResolutionStatus,
    DocumentDiagnosticsResult,
    ExternalDefinitionTarget,
    ImplementingSymbolsResult,
    LSPFileBuffer,
    ReferencingSymbolsResult,
    SymbolQuery,
    SymbolQueryAllSelector,
    SymbolQueryCoverage,
    SymbolQueryScopeKind,
)
from solidlsp.ls import ReferenceInSymbol as LSPReferenceInSymbol
from solidlsp.ls_exceptions import SolidLSPException, StaleSymbolSourceError
from solidlsp.ls_types import Position, SymbolKind, UnifiedSymbolInformation
from solidlsp.ls_utils import PathUtils, TextUtils
from solidlsp.lsp_protocol_handler import lsp_types
from solidlsp.lsp_protocol_handler.lsp_types import ErrorCodes
from solidlsp.lsp_protocol_handler.server import LSPError
from solidlsp.navigation import (
    AuthoritativeNavigation,
    AuthoritativeOutgoingResult,
    AuthoritativeReferencesResult,
    BoundPositionTarget,
    CallEdge,
    DroppedReferenceLocation,
    ExternalFileTargetKind,
    ExternalNavigationTarget,
    FileExternalTarget,
    ImplementationCoverage,
    MetadataExternalTarget,
    NavigationDroppedLocation,
    NavigationEntity,
    NavigationPosition,
    NavigationRange,
    OutgoingCallerKind,
    OutgoingCallTargetKind,
    ReferenceCoverage,
    ResolvedCallSite,
    ScriptTarget,
    WorkspaceCallee,
)
from solidlsp.symbol_source import DiskSourceEvidence, OpenSourceEvidence, SymbolSourceSnapshot, SymbolSourceVerifier

from .ls_manager import LanguageServerManager
from .project import Project

log = logging.getLogger(__name__)
NAME_PATH_SEP = "/"


@dataclass
class LanguageServerSymbolLocation:
    """
    Represents the (start) location of a symbol identifier, which, within Serena, uniquely identifies the symbol.
    """

    relative_path: str | None
    """
    the relative path of the file containing the symbol; if None, the symbol is defined outside of the project's scope
    """
    line: int | None
    """
    the line number in which the symbol identifier is defined (if the symbol is a function, class, etc.);
    may be None for some types of symbols (e.g. SymbolKind.File)
    """
    column: int | None
    """
    the column number in which the symbol identifier is defined (if the symbol is a function, class, etc.);
    may be None for some types of symbols (e.g. SymbolKind.File)
    """

    def __post_init__(self) -> None:
        if self.relative_path is not None:
            self.relative_path = self.relative_path.replace("/", os.path.sep)

    def to_dict(self, include_relative_path: bool = True) -> dict[str, Any]:
        result = asdict(self)
        if not include_relative_path:
            result.pop("relative_path", None)
        return result

    def has_position_in_file(self) -> bool:
        return self.relative_path is not None and self.line is not None and self.column is not None


@dataclass
class PositionInFile:
    """
    Represents a character position within a file
    """

    line: int
    """
    the 0-based line number in the file
    """
    col: int
    """
    the 0-based column
    """

    def to_lsp_position(self) -> Position:
        """
        Convert to LSP Position.
        """
        return Position(line=self.line, character=self.col)


class Symbol(ToStringMixin, ABC):
    @abstractmethod
    def get_body_start_position(self) -> PositionInFile | None:
        pass

    @abstractmethod
    def get_body_end_position(self) -> PositionInFile | None:
        pass

    @property
    @abstractmethod
    def body(self) -> str | None:
        pass

    @property
    @abstractmethod
    def name(self) -> str:
        pass

    def get_body_start_position_or_raise(self) -> PositionInFile:
        """
        Get the start position of the symbol body, raising an error if it is not defined.
        """
        pos = self.get_body_start_position()
        if pos is None:
            raise ValueError(f"Body start position is not defined for {self}")
        return pos

    def get_body_end_position_or_raise(self) -> PositionInFile:
        """
        Get the end position of the symbol body, raising an error if it is not defined.
        """
        pos = self.get_body_end_position()
        if pos is None:
            raise ValueError(f"Body end position is not defined for {self}")
        return pos

    @abstractmethod
    def is_neighbouring_definition_separated_by_empty_line(self) -> bool:
        """
        :return: whether a symbol definition of this symbol's kind is usually separated from the
            previous/next definition by at least one empty line.
        """


class NamePathComponent:
    def __init__(self, name: str, overload_idx: int | None = None) -> None:
        self.name = name
        self.overload_idx = overload_idx

    def __repr__(self) -> str:
        if self.overload_idx is not None:
            return f"{self.name}[{self.overload_idx}]"
        else:
            return self.name


class NamePathMatcher(ToStringMixin):
    """
    Matches name paths of symbols against search patterns.

    A name path is a path in the symbol tree *within a source file*.
    For example, the method `my_method` defined in class `MyClass` would have the name path `MyClass/my_method`.
    If a symbol is overloaded (e.g., in Java), a 0-based index is appended (e.g. "MyClass/my_method[0]") to
    uniquely identify it.

    A matching pattern can be:
     * a simple name (e.g. "method"), which will match any symbol with that name
     * a relative path like "class/method", which will match any symbol with that name path suffix
     * an absolute name path "/class/method" (absolute name path), which requires an exact match of the full name path within the source file.
    Append an index `[i]` to match a specific overload only, e.g. "MyClass/my_method[1]".
    """

    class PatternComponent(NamePathComponent):
        @classmethod
        def from_string(cls, component_str: str) -> Self:
            overload_idx = None
            if component_str.endswith("]") and "[" in component_str:
                bracket_idx = component_str.rfind("[")
                index_part = component_str[bracket_idx + 1 : -1]
                if index_part.isdigit():
                    component_str = component_str[:bracket_idx]
                    overload_idx = int(index_part)
            return cls(name=component_str, overload_idx=overload_idx)

        def matches(self, name_path_component: NamePathComponent, substring_matching: bool) -> bool:
            if substring_matching:
                if self.name not in name_path_component.name:
                    return False
            else:
                if self.name != name_path_component.name:
                    return False
            if self.overload_idx is not None and self.overload_idx != name_path_component.overload_idx:
                return False
            return True

    def __init__(self, name_path_pattern: str, substring_matching: bool) -> None:
        """
        :param name_path_pattern: the name path expression to match against
        :param substring_matching: whether to use substring matching for the last segment
        """
        assert name_path_pattern, "name_path must not be empty"
        self._expr = name_path_pattern
        self._substring_matching = substring_matching
        self._is_absolute_pattern = name_path_pattern.startswith(NAME_PATH_SEP)
        self._components = [
            self.PatternComponent.from_string(x) for x in name_path_pattern.lstrip(NAME_PATH_SEP).rstrip(NAME_PATH_SEP).split(NAME_PATH_SEP)
        ]

    def _tostring_includes(self) -> list[str]:
        return ["_expr"]

    def matches_ls_symbol(self, symbol: "LanguageServerSymbol") -> bool:
        return self.matches_reversed_components(symbol.iter_name_path_components_reversed())

    def matches_reversed_components(self, components_reversed: Iterator[NamePathComponent]) -> bool:
        for i, pattern_component in enumerate(reversed(self._components)):
            try:
                symbol_component = next(components_reversed)
            except StopIteration:
                return False
            use_substring_matching = self._substring_matching and (i == 0)
            if not pattern_component.matches(symbol_component, use_substring_matching):
                return False
        if self._is_absolute_pattern:
            # ensure that there are no more components in the symbol
            try:
                next(components_reversed)
                return False
            except StopIteration:
                pass
        return True


class LanguageServerSymbol(Symbol, ToStringMixin):
    def __init__(self, symbol_root_from_ls: UnifiedSymbolInformation) -> None:
        self._symbol_root = symbol_root_from_ls

    @property
    def symbol_root(self) -> UnifiedSymbolInformation:
        """Return the mutable LSP value backing an ordinary symbol."""
        return self._symbol_root

    @symbol_root.setter
    def symbol_root(self, value: UnifiedSymbolInformation) -> None:
        self._symbol_root = value

    def _tostring_includes(self) -> list[str]:
        return []

    def _tostring_additional_entries(self) -> dict[str, Any]:
        return dict(name=self.name, kind=self.symbol_kind_name, num_children=len(self._symbol_root["children"]))

    @property
    def name(self) -> str:
        return self._symbol_root["name"]

    @property
    def symbol_kind_name(self) -> str:
        """
        :return: string representation of the symbol kind (name attribute of the `SymbolKind` enum item)
        """
        return SymbolKind(self.symbol_kind).name

    @property
    def symbol_kind(self) -> SymbolKind:
        return self._symbol_root["kind"]

    def is_low_level(self) -> bool:
        """
        :return: whether the symbol is a low-level symbol (variable, constant, etc.), which typically represents data
            rather than structure and therefore is not relevant in a high-level overview of the code.
        """
        return not SymbolKind.is_container(self.symbol_kind)

    @property
    def overload_idx(self) -> int | None:
        return self._symbol_root.get("overload_idx")

    def is_neighbouring_definition_separated_by_empty_line(self) -> bool:
        return self.symbol_kind in (SymbolKind.Function, SymbolKind.Method, SymbolKind.Class, SymbolKind.Interface, SymbolKind.Struct)

    @property
    def relative_path(self) -> str | None:
        location = self._symbol_root.get("location")
        if location:
            return location.get("relativePath")
        return None

    @property
    def location(self) -> LanguageServerSymbolLocation:
        """
        :return: the start location of the actual symbol identifier
        """
        return LanguageServerSymbolLocation(relative_path=self.relative_path, line=self.line, column=self.column)

    @property
    def body_start_position(self) -> Position | None:
        location = self._symbol_root.get("location")
        if location:
            range_info = location.get("range")
            if range_info:
                start_pos = range_info.get("start")
                if start_pos:
                    return start_pos
        return None

    @property
    def body_end_position(self) -> Position | None:
        location = self._symbol_root.get("location")
        if location:
            range_info = location.get("range")
            if range_info:
                end_pos = range_info.get("end")
                if end_pos:
                    return end_pos
        return None

    def get_body_start_position(self) -> PositionInFile | None:
        start_pos = self.body_start_position
        if start_pos is None:
            return None
        return PositionInFile(line=start_pos["line"], col=start_pos["character"])

    def get_body_end_position(self) -> PositionInFile | None:
        end_pos = self.body_end_position
        if end_pos is None:
            return None
        return PositionInFile(line=end_pos["line"], col=end_pos["character"])

    def get_body_line_numbers(self) -> tuple[int | None, int | None]:
        start_pos = self.body_start_position
        end_pos = self.body_end_position
        start_line = start_pos["line"] if start_pos else None
        end_line = end_pos["line"] if end_pos else None
        return start_line, end_line

    def get_body_line_numbers_or_raise(self) -> tuple[int, int]:
        start_line, end_line = self.get_body_line_numbers()
        if start_line is None or end_line is None:
            raise ValueError(f"Body line numbers could not be determined for {self.get_name_path()}")
        return start_line, end_line

    @property
    def line(self) -> int | None:
        """
        :return: the line in which the symbol identifier is defined.
        """
        if "selectionRange" in self._symbol_root:
            return self._symbol_root["selectionRange"]["start"]["line"]
        else:
            # line is expected to be undefined for some types of symbols (e.g. SymbolKind.File)
            return None

    @property
    def column(self) -> int | None:
        if "selectionRange" in self._symbol_root:
            return self._symbol_root["selectionRange"]["start"]["character"]
        else:
            # precise location is expected to be undefined for some types of symbols (e.g. SymbolKind.File)
            return None

    @property
    def body(self) -> str | None:
        body = self._symbol_root.get("body")
        if body is None:
            return None
        else:
            return body.get_text()

    @property
    def qualified_name(self) -> str | None:
        """Server-supplied language-qualified name (e.g. ``pkg.Widget.helper``), if present."""
        return self._symbol_root.get("qualified_name")

    @property
    def source_snapshot(self) -> SymbolSourceSnapshot | None:
        """Immutable admitted source snapshot for an authoritative symbol, if present."""
        return self._symbol_root.get("source_snapshot")

    def get_name_path(self) -> str:
        """
        Get the name path of the symbol, e.g. "class/method/inner_function" or
        "class/method[1]" (overloaded method with identifying index).
        """
        stored_name_path = self._symbol_root.get("name_path")
        if stored_name_path is not None:
            return stored_name_path
        name_path = NAME_PATH_SEP.join(reversed([str(x) for x in self.iter_name_path_components_reversed()]))
        return name_path

    def iter_name_path_components_reversed(self) -> Iterator[NamePathComponent]:
        yield NamePathComponent(self.name, self.overload_idx)
        for ancestor in self.iter_ancestors(up_to_symbol_kind=SymbolKind.File):
            yield NamePathComponent(ancestor.name, ancestor.overload_idx)

    def iter_children(self) -> Iterator[Self]:
        for c in self._symbol_root["children"]:
            yield self.__class__(c)

    def iter_ancestors(self, up_to_symbol_kind: SymbolKind | None = None) -> Iterator[Self]:
        """
        Iterate over all ancestors of the symbol, starting with the parent and going up to the root or
        the given symbol kind.

        :param up_to_symbol_kind: if provided, iteration will stop *before* the first ancestor of the given kind.
            A typical use case is to pass `SymbolKind.File` or `SymbolKind.Package`.
        """
        parent = self.get_parent()
        if parent is not None:
            if up_to_symbol_kind is None or parent.symbol_kind != up_to_symbol_kind:
                yield parent
                yield from parent.iter_ancestors(up_to_symbol_kind=up_to_symbol_kind)

    def get_parent(self) -> Self | None:
        parent_root = self._symbol_root.get("parent")
        if parent_root is None:
            return None
        return self.__class__(parent_root)

    def find(
        self,
        name_path_pattern: str,
        substring_matching: bool = False,
        include_kinds: Sequence[SymbolKind] | None = None,
        exclude_kinds: Sequence[SymbolKind] | None = None,
    ) -> list[Self]:
        """
        Find all symbols within the symbol's subtree that match the given name path pattern.

        :param name_path_pattern: the name path pattern to match against (see class :class:`NamePathMatcher` for details)
        :param substring_matching: whether to use substring matching (as opposed to exact matching)
            of the last segment of `name_path` against the symbol name.
        :param include_kinds: an optional sequence of ints representing the LSP symbol kind.
            If provided, only symbols of the given kinds will be included in the result.
        :param exclude_kinds: If provided, symbols of the given kinds will be excluded from the result.
        """
        result = []
        name_path_matcher = NamePathMatcher(name_path_pattern, substring_matching)

        def should_include(s: "LanguageServerSymbol") -> bool:
            if include_kinds is not None and s.symbol_kind not in include_kinds:
                return False
            if exclude_kinds is not None and s.symbol_kind in exclude_kinds:
                return False
            return name_path_matcher.matches_ls_symbol(s)

        def traverse(s: "LanguageServerSymbol") -> None:
            if should_include(s):
                result.append(s)
            for c in s.iter_children():
                traverse(c)

        traverse(self)
        return result

    class OutputDict(TypedDict):
        name_path: NotRequired[str]
        qualified_name: NotRequired[str]
        name: NotRequired[str]
        location: NotRequired[dict[str, Any]]
        relative_path: NotRequired[str | None]
        body_location: NotRequired[dict[str, Any]]
        body: NotRequired[str | None]
        kind: NotRequired[str]
        """
        string representation of the symbol kind (name attribute of the `SymbolKind` enum item)
        """
        children: NotRequired[list["LanguageServerSymbol.OutputDict"]]
        content_around_reference: NotRequired[str]
        """set by :class:`FindReferencingSymbolsTool` when including surrounding code lines"""
        reference_line: NotRequired[int]
        """line number of the reference, set by :class:`FindReferencingSymbolsTool`"""

    OutputDictKey = Literal[
        "name",
        "name_path",
        "qualified_name",
        "relative_path",
        "location",
        "body_location",
        "body",
        "kind",
        "children",
        "content_around_reference",
        "reference_line",
    ]

    def to_dict(
        self,
        *,
        name_path: bool = True,
        qualified_name: bool = False,
        name: bool = False,
        kind: bool = False,
        location: bool = False,
        depth: int = 0,
        body: bool = False,
        body_location: bool = False,
        children_body: bool = False,
        children_name_path: bool | None = None,
        children_name: bool | None = None,
        relative_path: bool = False,
        child_inclusion_predicate: Callable[[Self], bool] | None = None,
    ) -> OutputDict:
        """
        Converts the symbol to a dictionary.

        :param name_path: whether to include the name path of the symbol
        :param name: whether to include the name of the symbol
        :param kind: whether to include the kind of the symbol
        :param location: whether to include the location of the symbol
        :param depth: the depth up to which to include child symbols (0 = do not include children)
        :param body: whether to include the body of the top-level symbol.
        :param children_body: whether to also include the body of the children.
            Note that the body of the children is part of the body of the parent symbol,
            so there is usually no need to set this to True unless you want process the output
            and pass the children without passing the parent body to the LM.
        :param children_name_path: whether to include the name path of the children; if None, defaults to the value of `name_path`
        :param children_name: whether to include the name of the children; if None, defaults to the value of `name`
        :param relative_path: whether to include the relative path of the symbol.
            If `location` is True, this defines whether to include the path in the location entry.
            If `location` is False, this defines whether to include the relative path as a top-level entry.
            Relative paths of the symbol's children are always excluded.
        :param child_inclusion_predicate: an optional predicate that decides whether a child symbol
            should be included.
        :return: a dictionary representation of the symbol
        """
        result: LanguageServerSymbol.OutputDict = {}

        if children_name_path is None:
            children_name_path = name_path
        if children_name is None:
            children_name = name

        if name_path:
            result["name_path"] = self.get_name_path()
        if qualified_name:
            stored_qualified_name = self.qualified_name
            if stored_qualified_name is not None and stored_qualified_name != self.get_name_path():
                result["qualified_name"] = stored_qualified_name
        if name:
            result["name"] = self.name

        if kind:
            result["kind"] = self.symbol_kind_name

        if location:
            result["location"] = self.location.to_dict(include_relative_path=relative_path)
        elif relative_path:
            result["relative_path"] = self.relative_path

        if body_location:
            body_start_line, body_end_line = self.get_body_line_numbers()
            result["body_location"] = {"start_line": body_start_line, "end_line": body_end_line}

        if body:
            result["body"] = self.body

        if child_inclusion_predicate is None:
            child_inclusion_predicate = lambda s: True

        def included_children(s: Self) -> list[LanguageServerSymbol.OutputDict]:
            children = []
            parent_norm_path = normalize_platform_path(s.relative_path) if s.relative_path is not None else None
            for c in s.iter_children():
                if not child_inclusion_predicate(c):
                    continue
                child_is_external = c.relative_path is not None and (
                    parent_norm_path is None or normalize_platform_path(c.relative_path) != parent_norm_path
                )
                children.append(
                    c.to_dict(
                        name_path=children_name_path,
                        qualified_name=False,
                        name=children_name,
                        kind=kind,
                        location=location,
                        body_location=body_location,
                        depth=depth - 1,
                        child_inclusion_predicate=child_inclusion_predicate,
                        body=children_body,
                        children_body=children_body,
                        # Same-file children omit relative_path; cross-file projection children (e.g. MATLAB @Class siblings) emit it.
                        relative_path=child_is_external,
                    )
                )
            return children

        if depth > 0:
            children = included_children(self)
            if len(children) > 0:
                result["children"] = children

        return result


class _AuthoritativeLanguageServerSymbol(LanguageServerSymbol):
    """Read-only symbol view sharing its immutable server-owned navigation entity."""

    def __init__(self, symbol: NavigationEntity | UnifiedSymbolInformation) -> None:
        self.navigation_entity = symbol if isinstance(symbol, NavigationEntity) else None
        super().__init__(symbol.to_unified_symbol() if isinstance(symbol, NavigationEntity) else symbol)

    @property
    def symbol_root(self) -> UnifiedSymbolInformation:
        """Return an independent value for callers that need mutable LSP data."""
        return copy.deepcopy(self._symbol_root)


@dataclass
class ReferenceInLanguageServerSymbol(ToStringMixin):
    """
    Represents the location of a reference to another symbol within a symbol/file.

    The contained symbol is the symbol within which the reference is located,
    not the symbol that is referenced.
    """

    symbol: LanguageServerSymbol
    """
    the symbol within which the reference is located
    """
    line: int
    """
    the line number in which the reference is located (0-based)
    """
    character: int
    """
    the column number in which the reference is located (0-based)
    """
    source_snapshot: SymbolSourceSnapshot | None = None
    """
    committed source snapshot backing this reference occurrence, when supplied by the server
    """

    @classmethod
    def from_lsp_reference(cls, reference: LSPReferenceInSymbol) -> Self:
        return cls(
            symbol=LanguageServerSymbol(reference.symbol),
            line=reference.line,
            character=reference.character,
            source_snapshot=reference.source_snapshot,
        )

    def get_relative_path(self) -> str | None:
        return self.symbol.location.relative_path


@dataclass(kw_only=True)
class ReferencingLanguageServerSymbolsResult:
    """Referencing symbols together with tri-state completeness metadata from the language server."""

    references: list[ReferenceInLanguageServerSymbol]
    coverage: ReferenceCoverage = field(default_factory=ReferenceCoverage)


class _AuthoritativeReferenceProjector:
    """Project one authoritative response while converting each retained owner at most once."""

    def __init__(self, result: AuthoritativeReferencesResult) -> None:
        self._result = result
        self._symbols: dict[str, _AuthoritativeLanguageServerSymbol] = {}

    def symbol_for(self, entity: NavigationEntity) -> _AuthoritativeLanguageServerSymbol:
        symbol = self._symbols.get(entity.id)
        if symbol is None:
            symbol = _AuthoritativeLanguageServerSymbol(entity)
            self._symbols[entity.id] = symbol
        return symbol

    def project(
        self,
        *,
        include_kinds: Sequence[SymbolKind] | None = None,
        exclude_kinds: Sequence[SymbolKind] | None = None,
    ) -> ReferencingLanguageServerSymbolsResult:
        references: list[ReferenceInLanguageServerSymbol] = []
        for occurrence in self._result.iter_owned_occurrences(
            include_file_symbols=True,
            include_kinds=include_kinds,
            exclude_kinds=exclude_kinds,
        ):
            assert occurrence.owner is not None
            references.append(
                ReferenceInLanguageServerSymbol(
                    symbol=self.symbol_for(occurrence.owner),
                    line=occurrence.range.start.line,
                    character=occurrence.range.start.character,
                    source_snapshot=occurrence.source_snapshot,
                )
            )
        return ReferencingLanguageServerSymbolsResult(references=references, coverage=self._result.coverage)


@dataclass(kw_only=True)
class ImplementingLanguageServerSymbolsResult:
    """Implementing symbols together with tri-state completeness metadata from the language server."""

    symbols: list[LanguageServerSymbol]
    coverage: ImplementationCoverage = field(default_factory=ImplementationCoverage)


def format_navigation_coverage(
    result: ReferenceCoverage | ImplementationCoverage,
) -> str:
    """Format a coverage suffix for a search warning or a diagnostic refusal."""
    # count only evidence that passed project admission
    counts = {"failed_files": len(result.failed_files), "skipped_files": len(result.skipped_files)}
    details: list[str] = []
    if isinstance(result, ImplementationCoverage):
        counts["unresolved_superclasses"] = len(result.unresolved_superclasses)
        counts["cycles"] = len(result.cycles)
        counts["dropped_symbols"] = len(result.dropped_symbol_locations)
    else:
        if result.symbol_scope is not None:
            details.append(f"scope: {result.symbol_scope}")
        counts.update(result.unresolved_counts)
    counts["dropped_locations"] = len(result.dropped_locations)
    counts["dropped_diagnostics"] = len(result.dropped_diagnostics)
    details.extend(f"{kind}={count}" for kind, count in counts.items() if count)

    # report independent limits even when all associated locations were filtered
    explanations: list[str] = []
    if "workspace_discovery" in result.coverage_causes:
        explanations.append("Workspace discovery was incomplete.")
    if "release_unavailable" in result.coverage_causes:
        explanations.append("The MATLAB release is unknown or older than R2026a. Import precedence could not be verified.")
    if "unverified_implementation" in result.coverage_causes:
        explanations.append("Some implementations could not be verified.")
    if result.reason:
        reason = " ".join(result.reason.split())
        if isinstance(result, ReferenceCoverage) and len(reason) > 240:
            reason = f"{reason[:237]}..."
        explanations.append(reason)

    detail_str = f" ({', '.join(details)})" if details else ""
    explanation = f": {' '.join(explanations)}" if explanations else ""
    return detail_str + explanation


@dataclass(kw_only=True)
class DefiningLanguageServerSymbolResult:
    """Defining symbol together with structured resolution status and external/ambiguity metadata."""

    symbol: LanguageServerSymbol | None
    status: DefinitionResolutionStatus = "resolved"
    reason: str | None = None
    external_target: ExternalDefinitionTarget | None = None
    candidates: list[DefinitionCandidate] = field(default_factory=list)
    dropped_locations: list[DroppedReferenceLocation] = field(default_factory=list)


@dataclass(kw_only=True)
class SymbolDiagnosticsResult:
    """Diagnostics of symbols, qualified by the files on which the language server has not reported."""

    diagnostics_by_symbol: dict[LanguageServerSymbol, list[ls_types.Diagnostic]]
    """
    maps each symbol with diagnostics to the diagnostics that overlap its body range
    """
    unreported_files: list[str] = field(default_factory=list)
    """
    relative paths of the files for which no report was received in time,
    such that the absence of diagnostics for their symbols has no significance
    """


@dataclass(kw_only=True)
class LanguageServerSymbolQueryResult:
    """Matched symbols and the coverage of the requested search scope."""

    symbols: list[LanguageServerSymbol]
    scope_kind: SymbolQueryScopeKind = "workspace"
    coverage: SymbolQueryCoverage = field(default_factory=SymbolQueryCoverage)

    def coverage_details(self) -> str:
        """Describe diagnostic totals and independent limitations without disclosing excluded paths."""
        evidence = self.coverage
        counts = {
            "failed_files": evidence.failed_count,
            "skipped_files": evidence.skipped_count,
            "excluded_diagnostics": len(evidence.dropped_diagnostics),
            "dropped_locations": len(evidence.dropped_locations),
        }
        details: list[str] = [f"scope: {self.scope_kind}"]
        details.extend(f"{key}={count}" for key, count in counts.items() if count)
        messages = {
            "workspace_discovery": "Workspace discovery was incomplete.",
            "indexing_failed": "Workspace indexing failed.",
            "indexing_timeout": "Workspace indexing timed out.",
            "content_modified": "Sources changed during the symbol query.",
            "timeout": "The symbol query timed out.",
            "matlab_unavailable": "MATLAB is unavailable.",
            "indexing_disabled": "MATLAB workspace indexing is disabled.",
            "outside_workspace": "The requested scope is outside the indexed workspace.",
            "not_indexed": "The requested file is not in the index.",
            "unsupported_provider": "The language server does not support symbol queries.",
        }
        codes = dict.fromkeys((*evidence.limitations, *evidence.unsupported_codes))
        return " ".join([f"({', '.join(details)})", *(messages[code] for code in codes)])


class LanguageServerSymbolRetriever:
    def __init__(self, project: Project) -> None:
        """
        :param project: the project instance
        """
        self._ls_manager: LanguageServerManager = project.get_language_server_manager_or_raise()
        self.project = project

    def get_ls_manager(self) -> LanguageServerManager:
        return self._ls_manager

    @staticmethod
    def _extract_hover_info(hover_info: ls_types.Hover | None) -> str | None:
        if hover_info is None:
            return None

        contents = hover_info["contents"]

        # Handle various response formats
        if isinstance(contents, list):
            # Array format: extract all parts and join them
            stripped_parts = []
            for part in contents:
                if isinstance(part, str) and (stripped_part := part.strip()):
                    stripped_parts.append(stripped_part)
                else:
                    # should be a dict with "value" key
                    stripped_parts.append(part["value"].strip())  # type: ignore
            return "\n".join(stripped_parts) if stripped_parts else None

        if isinstance(contents, dict) and (stripped_contents := contents.get("value", "").strip()):
            return stripped_contents

        if isinstance(contents, str) and (stripped_contents := contents.strip()):
            return stripped_contents

        return None

    def _request_info(self, relative_file_path: str, line: int, column: int, file_buffer: LSPFileBuffer | None = None) -> str | None:
        """Retrieves information (in a sanitized format) about the symbol at the desired location,
        typically containing the docstring and signature.

        Returns None if no information is available.
        """
        lang_server = self.get_language_server(relative_file_path)
        try:
            hover_info = lang_server.request_hover(relative_file_path=relative_file_path, line=line, column=column, file_buffer=file_buffer)
        except SolidLSPException as e:
            if isinstance(e.cause, LSPError) and e.cause.code == ErrorCodes.MethodNotFound:
                return None
            raise
        return self._extract_hover_info(hover_info)

    def _request_info_for_open_buffer(
        self,
        ls: SolidLanguageServer,
        file_buffer: LSPFileBuffer,
        line: int,
        column: int,
    ) -> str | None:
        try:
            hover_info = ls.request_hover_for_open_buffer(file_buffer=file_buffer, line=line, column=column)
        except SolidLSPException as e:
            if isinstance(e.cause, LSPError) and e.cause.code == ErrorCodes.MethodNotFound:
                return None
            raise
        return self._extract_hover_info(hover_info)

    def request_info_at_position(
        self, relative_file_path: str, line: int, column: int, file_buffer: LSPFileBuffer | None = None
    ) -> str | None:
        return self._request_info(relative_file_path=relative_file_path, line=line, column=column, file_buffer=file_buffer)

    def _request_verified_info_for_open_snapshot(
        self,
        ls: SolidLanguageServer,
        line: int,
        column: int,
        snapshot: SymbolSourceSnapshot,
    ) -> str | None:
        # check the existing LS-open buffer directly without refreshing from disk or opening closed files
        open_buf = ls.find_open_buffer_for_path(snapshot.absolute_path)
        if open_buf is None or not open_buf.is_open_in_ls:
            return None
        try:
            SymbolSourceVerifier.read_verified_source(snapshot, open_buffer=open_buf)
        except StaleSymbolSourceError:
            return None

        info = self._request_info_for_open_buffer(ls, open_buf, line, column)

        open_buf_after = ls.find_open_buffer_for_path(snapshot.absolute_path)
        if open_buf_after is not open_buf or not open_buf_after.is_open_in_ls:
            return None
        try:
            SymbolSourceVerifier.read_verified_source(snapshot, open_buffer=open_buf_after)
        except StaleSymbolSourceError:
            return None
        return info

    def _request_verified_info_for_disk_snapshot(
        self,
        ls: SolidLanguageServer,
        file_path: str,
        line: int,
        column: int,
        snapshot: SymbolSourceSnapshot,
    ) -> str | None:
        existing_open = ls.find_open_buffer_for_path(snapshot.absolute_path)
        if existing_open is not None:
            # verify the live buffer before hovering without triggering any disk reload or didOpen/didChange
            if not existing_open.is_open_in_ls:
                return None
            try:
                SymbolSourceVerifier.verify_edit_buffer(snapshot, existing_open)
            except StaleSymbolSourceError:
                return None
            info = self._request_info_for_open_buffer(ls, existing_open, line, column)
            open_after = ls.find_open_buffer_for_path(snapshot.absolute_path)
            if open_after is not existing_open or not open_after.is_open_in_ls:
                return None
            try:
                SymbolSourceVerifier.verify_edit_buffer(snapshot, existing_open)
            except StaleSymbolSourceError:
                return None
            return info

        # verify disk bytes before opening so stale closed files never send didOpen
        try:
            SymbolSourceVerifier.read_verified_source(snapshot, open_buffer=None)
        except StaleSymbolSourceError:
            return None

        with ls.open_file(file_path, open_in_ls=False) as file_buffer:
            try:
                SymbolSourceVerifier.verify_edit_buffer(snapshot, file_buffer)
            except StaleSymbolSourceError:
                return None
            ls.ensure_buffer_open_in_ls(file_buffer)
            try:
                SymbolSourceVerifier.verify_edit_buffer(snapshot, file_buffer)
            except StaleSymbolSourceError:
                return None
            info = self._request_info_for_open_buffer(ls, file_buffer, line, column)
            try:
                SymbolSourceVerifier.verify_edit_buffer(snapshot, file_buffer)
            except StaleSymbolSourceError:
                return None
            return info

    def request_info_for_symbol(self, symbol: LanguageServerSymbol) -> str | None:
        if None in [symbol.relative_path, symbol.line, symbol.column]:
            return None
        file_path = symbol.relative_path
        line = symbol.line
        column = symbol.column
        assert file_path is not None and line is not None and column is not None
        snapshot = symbol.source_snapshot
        if not isinstance(snapshot, SymbolSourceSnapshot):
            return self._request_info(relative_file_path=file_path, line=line, column=column)
        ls = self.get_language_server(file_path)
        if isinstance(snapshot.evidence, OpenSourceEvidence):
            return self._request_verified_info_for_open_snapshot(ls, line, column, snapshot)
        return self._request_verified_info_for_disk_snapshot(ls, file_path, line, column, snapshot)

    def _get_symbol_info_budget(self) -> float:
        symbol_info_budget = self.project.serena_config.symbol_info_budget
        project_symbol_info_budget = self.project.project_config.symbol_info_budget
        if project_symbol_info_budget is not None:
            symbol_info_budget = project_symbol_info_budget
        return symbol_info_budget

    def request_info_for_symbol_batch(
        self,
        symbols: list[LanguageServerSymbol],
    ) -> dict[LanguageServerSymbol, str | None]:
        """Retrieves information for multiple symbols while staying within a time budget.

        The request_hover operation used here is potentially expensive, we optimize by grouping by file
        and stop executing it (returning the info as None) after the symbol_info_budget is exceeded.
        The hover budget is 5s by default

        Groups symbols by file path to minimize file switching overhead and uses a per-file
        cache keyed by ``(line, col, source_snapshot)`` to avoid duplicate hover lookups while
        keeping snapshot-verified symbols tied to their committed source revision.

        The hover budget (symbol_info_budget) limits total time spent on hover
        requests. If exceeded, remaining symbols get info=None (partial results).

        :param symbols: list of symbols to get info for
        :return: a dict mapping each processable symbol to its info (or None if unavailable). Symbols with missing location attributes (relative_path/line/column is None) are skipped and omitted from the result.
        """
        if not symbols:
            return {}

        debug_enabled = log.isEnabledFor(logging.DEBUG)
        t0_total = perf_counter() if debug_enabled else 0.0

        info_by_symbol: dict[LanguageServerSymbol, str | None] = {}
        skipped_symbols = 0

        # Group symbols by file path, filtering invalid symbols.
        symbols_by_file: dict[str, list[LanguageServerSymbol]] = {}
        for sym in symbols:
            file_path = sym.relative_path
            line = sym.line
            column = sym.column
            if file_path is None or line is None or column is None:
                skipped_symbols += 1
                continue

            symbols_by_file.setdefault(file_path, []).append(sym)

        hover_spent_seconds = 0.0
        symbol_info_budget_seconds = self._get_symbol_info_budget()
        # the vars below are only for debug logging
        per_file_stats: list[tuple[str, int, float]] = []
        total_hover_lookups = 0
        hover_cache_hits = 0
        skipped_due_to_budget = 0

        for file_path, file_symbols in symbols_by_file.items():
            t0_file = perf_counter() if debug_enabled else 0.0
            file_hover_lookups = 0
            file_hover_cache: dict[tuple[int, int, SymbolSourceSnapshot | None], str | None] = {}

            ls = self.get_language_server(file_path)

            non_snapshot_syms: list[LanguageServerSymbol] = []
            open_snapshot_syms: list[LanguageServerSymbol] = []
            disk_snapshot_groups: dict[SymbolSourceSnapshot, list[LanguageServerSymbol]] = {}
            for sym in file_symbols:
                snap = sym.source_snapshot
                if not isinstance(snap, SymbolSourceSnapshot):
                    non_snapshot_syms.append(sym)
                elif isinstance(snap.evidence, OpenSourceEvidence):
                    open_snapshot_syms.append(sym)
                else:
                    disk_snapshot_groups.setdefault(snap, []).append(sym)

            # non-snapshot symbols preserve existing blanket open_file batching
            if non_snapshot_syms:
                with ls.open_file(file_path) as file_buffer:
                    for sym in non_snapshot_syms:
                        line = sym.line
                        column = sym.column
                        assert line is not None and column is not None
                        coord_key: tuple[int, int, SymbolSourceSnapshot | None] = (line, column, None)
                        if coord_key in file_hover_cache:
                            hover_cache_hits += 1
                            info = file_hover_cache[coord_key]
                        elif 0 < symbol_info_budget_seconds <= hover_spent_seconds:
                            skipped_due_to_budget += 1
                            info = None
                            if skipped_due_to_budget == 1:
                                log.debug("Skipping further hover operations due to budget exceeded")
                        else:
                            t0_hover = perf_counter()
                            info = self._request_info(file_path, line, column, file_buffer=file_buffer)
                            hover_spent_seconds += perf_counter() - t0_hover
                            file_hover_cache[coord_key] = info
                            file_hover_lookups += 1
                            total_hover_lookups += 1
                        info_by_symbol[sym] = info

            # open-snapshot symbols verify the existing open buffer directly without sending didOpen
            for sym in open_snapshot_syms:
                line = sym.line
                column = sym.column
                snap = sym.source_snapshot
                assert line is not None and column is not None and isinstance(snap, SymbolSourceSnapshot)
                coord_key = (line, column, snap)
                if coord_key in file_hover_cache:
                    hover_cache_hits += 1
                    info = file_hover_cache[coord_key]
                elif 0 < symbol_info_budget_seconds <= hover_spent_seconds:
                    skipped_due_to_budget += 1
                    info = None
                    if skipped_due_to_budget == 1:
                        log.debug("Skipping further hover operations due to budget exceeded")
                else:
                    t0_hover = perf_counter()
                    info = self._request_verified_info_for_open_snapshot(ls, line, column, snap)
                    hover_spent_seconds += perf_counter() - t0_hover
                    file_hover_cache[coord_key] = info
                    file_hover_lookups += 1
                    total_hover_lookups += 1
                info_by_symbol[sym] = info

            # disk-snapshot symbols verify disk bytes before opening and re-verify edit buffer around each hover
            for disk_snap, group_syms in disk_snapshot_groups.items():
                assert isinstance(disk_snap.evidence, DiskSourceEvidence)
                if 0 < symbol_info_budget_seconds <= hover_spent_seconds:
                    for sym in group_syms:
                        skipped_due_to_budget += 1
                        if skipped_due_to_budget == 1:
                            log.debug("Skipping further hover operations due to budget exceeded")
                        info_by_symbol[sym] = None
                    continue

                existing_open = ls.find_open_buffer_for_path(disk_snap.absolute_path)
                if existing_open is not None:
                    if not existing_open.is_open_in_ls:
                        for sym in group_syms:
                            info_by_symbol[sym] = None
                        continue
                    try:
                        SymbolSourceVerifier.verify_edit_buffer(disk_snap, existing_open)
                    except StaleSymbolSourceError:
                        for sym in group_syms:
                            info_by_symbol[sym] = None
                        continue
                    for sym in group_syms:
                        line = sym.line
                        column = sym.column
                        assert line is not None and column is not None
                        coord_key = (line, column, disk_snap)
                        if coord_key in file_hover_cache:
                            hover_cache_hits += 1
                            info = file_hover_cache[coord_key]
                        elif 0 < symbol_info_budget_seconds <= hover_spent_seconds:
                            skipped_due_to_budget += 1
                            info = None
                            if skipped_due_to_budget == 1:
                                log.debug("Skipping further hover operations due to budget exceeded")
                        else:
                            t0_hover = perf_counter()
                            try:
                                open_before = ls.find_open_buffer_for_path(disk_snap.absolute_path)
                                if open_before is not existing_open or not open_before.is_open_in_ls:
                                    info = None
                                else:
                                    SymbolSourceVerifier.verify_edit_buffer(disk_snap, existing_open)
                                    raw_info = self._request_info_for_open_buffer(ls, existing_open, line, column)
                                    open_after = ls.find_open_buffer_for_path(disk_snap.absolute_path)
                                    if open_after is not existing_open or not open_after.is_open_in_ls:
                                        info = None
                                    else:
                                        SymbolSourceVerifier.verify_edit_buffer(disk_snap, existing_open)
                                        info = raw_info
                            except StaleSymbolSourceError:
                                info = None
                            hover_spent_seconds += perf_counter() - t0_hover
                            file_hover_cache[coord_key] = info
                            file_hover_lookups += 1
                            total_hover_lookups += 1
                        info_by_symbol[sym] = info
                    continue

                try:
                    SymbolSourceVerifier.read_verified_source(disk_snap, open_buffer=None)
                except StaleSymbolSourceError:
                    for sym in group_syms:
                        info_by_symbol[sym] = None
                    continue

                with ls.open_file(file_path, open_in_ls=False) as file_buffer:
                    try:
                        SymbolSourceVerifier.verify_edit_buffer(disk_snap, file_buffer)
                    except StaleSymbolSourceError:
                        for sym in group_syms:
                            info_by_symbol[sym] = None
                        continue
                    ls.ensure_buffer_open_in_ls(file_buffer)
                    for sym in group_syms:
                        line = sym.line
                        column = sym.column
                        assert line is not None and column is not None
                        coord_key = (line, column, disk_snap)
                        if coord_key in file_hover_cache:
                            hover_cache_hits += 1
                            info = file_hover_cache[coord_key]
                        elif 0 < symbol_info_budget_seconds <= hover_spent_seconds:
                            skipped_due_to_budget += 1
                            info = None
                            if skipped_due_to_budget == 1:
                                log.debug("Skipping further hover operations due to budget exceeded")
                        else:
                            t0_hover = perf_counter()
                            try:
                                SymbolSourceVerifier.verify_edit_buffer(disk_snap, file_buffer)
                                raw_info = self._request_info_for_open_buffer(ls, file_buffer, line, column)
                                SymbolSourceVerifier.verify_edit_buffer(disk_snap, file_buffer)
                                info = raw_info
                            except StaleSymbolSourceError:
                                info = None
                            hover_spent_seconds += perf_counter() - t0_hover
                            file_hover_cache[coord_key] = info
                            file_hover_lookups += 1
                            total_hover_lookups += 1
                        info_by_symbol[sym] = info

            if debug_enabled:
                file_elapsed_ms = (perf_counter() - t0_file) * 1000
                per_file_stats.append((file_path, file_hover_lookups, file_elapsed_ms))

        if debug_enabled:
            total_elapsed_ms = (perf_counter() - t0_total) * 1000
            total_symbols = len(symbols)
            unique_files = len(symbols_by_file)
            budget_exceeded = skipped_due_to_budget > 0

            log.debug(
                f"perf: request_info_for_symbols {total_elapsed_ms=:.2f} {total_symbols=} {skipped_symbols=} "
                f"{total_hover_lookups=} {hover_cache_hits=} {unique_files=} "
                f"{symbol_info_budget_seconds=:.1f} {hover_spent_seconds=:.2f} {budget_exceeded=} {skipped_due_to_budget=}"
            )

            for file_path, lookup_count, elapsed_ms in per_file_stats:
                log.debug(f"perf: {file_path=} {lookup_count=} {elapsed_ms=:.2f}")

        return info_by_symbol

    def can_analyze_file(self, relative_file_path: str) -> bool:
        return self._ls_manager.has_suitable_ls_for_file(relative_file_path)

    def get_language_server(self, relative_path: str) -> SolidLanguageServer:
        """:param relative_path: relative path to a file"""
        return self._ls_manager.get_language_server(relative_path)

    def find_with_status(
        self,
        name_path_pattern: str,
        include_kinds: Sequence[SymbolKind] | None = None,
        exclude_kinds: Sequence[SymbolKind] | None = None,
        substring_matching: bool = False,
        within_relative_path: str | None = None,
        depth: int = 0,
        include_body: bool = False,
    ) -> LanguageServerSymbolQueryResult:
        """
        Finds all symbols matching the given pattern together with tri-state completeness metadata.

        For language servers that own authoritative symbol queries, delegates matching, qualification,
        and logical class membership to the server. Each result carries its coverage evidence. Other language
        servers use the generic symbol-tree traversal.
        """
        symbols: list[LanguageServerSymbol] = []
        within_is_file = bool(within_relative_path and os.path.isfile(os.path.join(self.project.project_root, within_relative_path)))
        scope_kind: SymbolQueryScopeKind
        scope_relative_path: str | None
        if not within_relative_path:
            scope_kind = "workspace"
            scope_relative_path = None
        elif within_is_file:
            scope_kind = "file"
            scope_relative_path = within_relative_path
        else:
            scope_kind = "directory"
            scope_relative_path = within_relative_path

        if within_is_file:
            """
            For a specific file, use get_language_server to select the best LS for the file type
            (consistent with get_symbol_overview). This ensures e.g. PHP files are served by the
            PHP language server rather than being rejected by all LSes via is_ignored_path.
            """
            assert within_relative_path is not None
            lang_servers: Iterable[SolidLanguageServer] = [self._ls_manager.get_language_server(within_relative_path)]
        else:
            lang_servers = self._ls_manager.iter_language_servers()

        coverages: list[SymbolQueryCoverage] = []

        effective_depth = 0 if include_body else max(0, depth)

        for lang_server in lang_servers:
            if lang_server.supports_authoritative_symbol_query():
                selector = lang_server.parse_symbol_query_selector(
                    name_path_pattern,
                    substring_matching=substring_matching,
                )
                query = SymbolQuery(
                    scope_kind=scope_kind,
                    scope_relative_path=scope_relative_path,
                    selector=selector,
                    view="logical" if (not within_is_file or effective_depth > 0) else "physical",
                    include_kinds=tuple(include_kinds) if include_kinds is not None else None,
                    exclude_kinds=tuple(exclude_kinds) if exclude_kinds is not None else None,
                    depth=effective_depth,
                )
                query_res = lang_server.request_symbol_query(query)
                unified_nodes = lang_server.materialize_symbol_query_result(query_res, include_body=include_body)
                symbols.extend(LanguageServerSymbol(node) for node in unified_nodes)
                coverages.append(query_res.coverage)
            else:
                symbol_roots = lang_server.request_full_symbol_tree(within_relative_path=within_relative_path)
                for root in symbol_roots:
                    symbols.extend(
                        LanguageServerSymbol(root).find(
                            name_path_pattern,
                            include_kinds=include_kinds,
                            exclude_kinds=exclude_kinds,
                            substring_matching=substring_matching,
                        )
                    )
                coverages.append(SymbolQueryCoverage())

        if within_is_file:
            assert within_relative_path is not None
            expected_norm_path = normalize_platform_path(within_relative_path)
            symbols = [s for s in symbols if s.relative_path is not None and normalize_platform_path(s.relative_path) == expected_norm_path]

        return LanguageServerSymbolQueryResult(
            symbols=symbols,
            scope_kind=scope_kind,
            coverage=SymbolQueryCoverage.combine(coverages),
        )

    def find(
        self,
        name_path_pattern: str,
        include_kinds: Sequence[SymbolKind] | None = None,
        exclude_kinds: Sequence[SymbolKind] | None = None,
        substring_matching: bool = False,
        within_relative_path: str | None = None,
    ) -> list[LanguageServerSymbol]:
        """
        Finds all symbols that match the given name path pattern (see class :class:`NamePathMatcher` for details),
        optionally limited to a specific file and filtered by kind.
        """
        return self.find_with_status(
            name_path_pattern,
            include_kinds=include_kinds,
            exclude_kinds=exclude_kinds,
            substring_matching=substring_matching,
            within_relative_path=within_relative_path,
        ).symbols

    def find_unique(
        self,
        name_path_pattern: str,
        include_kinds: Sequence[SymbolKind] | None = None,
        exclude_kinds: Sequence[SymbolKind] | None = None,
        substring_matching: bool = False,
        within_relative_path: str | None = None,
        include_body: bool = False,
    ) -> LanguageServerSymbol:
        query_result = self.find_with_status(
            name_path_pattern,
            include_kinds=include_kinds,
            exclude_kinds=exclude_kinds,
            substring_matching=substring_matching,
            within_relative_path=within_relative_path,
            include_body=include_body,
        )
        if query_result.coverage.status != "complete":
            raise ValueError(
                f"Cannot establish a unique symbol match for '{name_path_pattern}': "
                f"symbol query returned '{query_result.coverage.status}' {query_result.coverage_details()}"
            )

        symbol_candidates = query_result.symbols
        if len(symbol_candidates) == 1:
            return symbol_candidates[0]
        elif len(symbol_candidates) == 0:
            raise ValueError(f"No symbol matching '{name_path_pattern}' found")
        else:
            # There are multiple candidates.
            # If only one of the candidates has the given pattern as its exact name path or qualified name, return that one.
            normalized_pattern = name_path_pattern.lstrip("/") if name_path_pattern.startswith("/") else name_path_pattern
            exact_matches = [
                s
                for s in symbol_candidates
                if s.get_name_path() == name_path_pattern
                or (s.qualified_name is not None and s.qualified_name in (name_path_pattern, normalized_pattern))
            ]
            if len(exact_matches) == 1:
                return exact_matches[0]
            # otherwise, raise an error
            has_qualified_names = any(s.qualified_name is not None for s in symbol_candidates)
            include_rel_path = within_relative_path is not None or has_qualified_names
            raise ValueError(
                f"Found multiple {len(symbol_candidates)} symbols matching '{name_path_pattern}'. "
                "They are: \n"
                + json.dumps(
                    [s.to_dict(kind=True, relative_path=include_rel_path, qualified_name=has_qualified_names) for s in symbol_candidates],
                    indent=2,
                )
            )

    def find_by_location(self, location: LanguageServerSymbolLocation) -> LanguageServerSymbol | None:
        if location.relative_path is None:
            return None
        lang_server = self.get_language_server(location.relative_path)
        document_symbols = lang_server.request_document_symbols(location.relative_path)
        for symbol_dict in document_symbols.iter_symbols():
            symbol = LanguageServerSymbol(symbol_dict)
            if symbol.location == location:
                return symbol
        return None

    @staticmethod
    def _filter_referencing_symbols_result(
        lsp_result: ReferencingSymbolsResult,
        *,
        include_kinds: Sequence[SymbolKind] | None = None,
        exclude_kinds: Sequence[SymbolKind] | None = None,
    ) -> ReferencingLanguageServerSymbolsResult:
        """
        Applies kind filters to confirmed references only while preserving completeness status
        and diagnostic metadata unchanged.
        """
        references = lsp_result.references
        if include_kinds is not None:
            references = [s for s in references if s.symbol["kind"] in include_kinds]
        if exclude_kinds is not None:
            references = [s for s in references if s.symbol["kind"] not in exclude_kinds]
        return ReferencingLanguageServerSymbolsResult(
            references=[ReferenceInLanguageServerSymbol.from_lsp_reference(r) for r in references],
            coverage=lsp_result.coverage,
        )

    def find_referencing_symbols(
        self,
        name_path: str,
        relative_file_path: str,
        include_body: bool = False,
        include_kinds: Sequence[SymbolKind] | None = None,
        exclude_kinds: Sequence[SymbolKind] | None = None,
    ) -> list[ReferenceInLanguageServerSymbol]:
        """
        Find all symbols that reference the specified symbol, which is assumed to be unique.

        :param name_path: the name path of the symbol to find. (While this can be a matching pattern, it should
            usually be the full path to ensure uniqueness.)
        :param relative_file_path: the relative path of the file in which the referenced symbol is defined.
        :param include_body: whether to include the body of all symbols in the result.
            Not recommended, as the referencing symbols will often be files, and thus the bodies will be very long.
        :param include_kinds: which kinds of symbols to include in the result.
        :param exclude_kinds: which kinds of symbols to exclude from the result.
        """
        return self.find_referencing_symbols_with_status(
            name_path,
            relative_file_path,
            include_body=include_body,
            include_kinds=include_kinds,
            exclude_kinds=exclude_kinds,
        ).references

    def find_referencing_symbols_with_status(
        self,
        name_path: str,
        relative_file_path: str,
        include_body: bool = False,
        include_kinds: Sequence[SymbolKind] | None = None,
        exclude_kinds: Sequence[SymbolKind] | None = None,
    ) -> ReferencingLanguageServerSymbolsResult:
        """
        Like :meth:`find_referencing_symbols`, but returns a :class:`ReferencingLanguageServerSymbolsResult`
        preserving tri-state completeness status and diagnostic metadata.
        """
        lang_server = self.get_language_server(relative_file_path)
        nav = lang_server.get_authoritative_navigation()
        if isinstance(nav, AuthoritativeNavigation):
            auth_result = nav.resolve_references(
                nav.bind_name_target(relative_file_path, name_path),
                include_declaration=False,
                include_imports=False,
                include_body=include_body,
            )
            if read := WorkspaceRead.current(self.project):
                read.confirm(lang_server, auth_result)
            return _AuthoritativeReferenceProjector(auth_result).project(
                include_kinds=include_kinds,
                exclude_kinds=exclude_kinds,
            )
        symbol = self.find_unique(name_path, substring_matching=False, within_relative_path=relative_file_path)
        return self.find_referencing_symbols_with_status_by_location(
            symbol.location, include_body=include_body, include_kinds=include_kinds, exclude_kinds=exclude_kinds
        )

    def find_referencing_symbols_by_location(
        self,
        symbol_location: LanguageServerSymbolLocation,
        include_body: bool = False,
        include_kinds: Sequence[SymbolKind] | None = None,
        exclude_kinds: Sequence[SymbolKind] | None = None,
    ) -> list[ReferenceInLanguageServerSymbol]:
        """
        Find all symbols that reference the symbol at the given location.

        :param symbol_location: the location of the symbol for which to find references.
            Does not need to include an end_line, as it is unused in the search.
        :param include_body: whether to include the body of all symbols in the result.
            Not recommended, as the referencing symbols will often be files, and thus the bodies will be very long.
            Note: you can filter out the bodies of the children if you set include_children_body=False
            in the to_dict method.
        :param include_kinds: an optional sequence of ints representing the LSP symbol kind.
            If provided, only symbols of the given kinds will be included in the result.
        :param exclude_kinds: If provided, symbols of the given kinds will be excluded from the result.
            Takes precedence over include_kinds.
        :return: a list of symbols that reference the given symbol
        """
        return self.find_referencing_symbols_with_status_by_location(
            symbol_location,
            include_body=include_body,
            include_kinds=include_kinds,
            exclude_kinds=exclude_kinds,
        ).references

    def find_referencing_symbols_with_status_by_location(
        self,
        symbol_location: LanguageServerSymbolLocation,
        include_body: bool = False,
        include_kinds: Sequence[SymbolKind] | None = None,
        exclude_kinds: Sequence[SymbolKind] | None = None,
    ) -> ReferencingLanguageServerSymbolsResult:
        """
        Like :meth:`find_referencing_symbols_by_location`, but preserves tri-state completeness metadata.
        """
        if not symbol_location.has_position_in_file():
            raise ValueError("Symbol location does not contain a valid position in a file")
        assert symbol_location.relative_path is not None
        assert symbol_location.line is not None
        assert symbol_location.column is not None
        lang_server = self.get_language_server(symbol_location.relative_path)
        nav = lang_server.get_authoritative_navigation()
        if isinstance(nav, AuthoritativeNavigation):
            snapshot, _view = nav.capture_source_view(symbol_location.relative_path)
            auth_result = nav.resolve_references(
                BoundPositionTarget(
                    source=snapshot,
                    position=NavigationPosition(line=symbol_location.line, character=symbol_location.column),
                ),
                include_declaration=False,
                include_imports=False,
                include_body=include_body,
            )
            return _AuthoritativeReferenceProjector(auth_result).project(
                include_kinds=include_kinds,
                exclude_kinds=exclude_kinds,
            )

        lsp_result = lang_server.request_referencing_symbols_with_status(
            relative_file_path=symbol_location.relative_path,
            line=symbol_location.line,
            column=symbol_location.column,
            include_imports=False,
            include_self=False,
            include_body=include_body,
            include_file_symbols=True,
        )
        return self._filter_referencing_symbols_result(
            lsp_result,
            include_kinds=include_kinds,
            exclude_kinds=exclude_kinds,
        )

    @staticmethod
    def _filter_implementing_symbols_result(
        impl_result: ImplementingSymbolsResult,
        *,
        include_kinds: Sequence[SymbolKind] | None = None,
        exclude_kinds: Sequence[SymbolKind] | None = None,
    ) -> ImplementingLanguageServerSymbolsResult:
        """
        Applies kind filters to implementing symbols while preserving source snapshots,
        completeness status, and diagnostic metadata unchanged.
        """
        implementing_symbols = impl_result.symbols
        if include_kinds is not None:
            implementing_symbols = [s for s in implementing_symbols if s["kind"] in include_kinds]
        if exclude_kinds is not None:
            implementing_symbols = [s for s in implementing_symbols if s["kind"] not in exclude_kinds]
        return ImplementingLanguageServerSymbolsResult(
            symbols=[LanguageServerSymbol(s) for s in implementing_symbols],
            coverage=impl_result.coverage,
        )

    def find_implementing_symbols_with_status(
        self,
        name_path: str,
        relative_file_path: str,
        include_body: bool = False,
        include_kinds: Sequence[SymbolKind] | None = None,
        exclude_kinds: Sequence[SymbolKind] | None = None,
    ) -> ImplementingLanguageServerSymbolsResult:
        """
        Like :meth:`find_implementing_symbols`, but returns an
        :class:`ImplementingLanguageServerSymbolsResult` carrying tri-state completeness metadata.
        """
        lang_server = self.get_language_server(relative_file_path)
        nav = lang_server.get_authoritative_navigation()
        if isinstance(nav, AuthoritativeNavigation):
            # authoritative implementation queries own their coverage and never fall back to type hierarchy
            if not lang_server.supports_implementation_request_for_server():
                return ImplementingLanguageServerSymbolsResult(
                    symbols=[],
                    coverage=ImplementationCoverage(unsupported_reason=lang_server.get_unsupported_implementation_reason()),
                )
            auth_result = nav.resolve_implementations(
                nav.bind_name_target(relative_file_path, name_path),
                include_body=include_body,
            )
            lsp_result = lang_server._project_authoritative_implementations_result(auth_result)
            return self._filter_implementing_symbols_result(
                lsp_result,
                include_kinds=include_kinds,
                exclude_kinds=exclude_kinds,
            )

        # gate unsupported non-authoritative servers before resolving or dispatching requests
        supports_impl = lang_server.supports_implementation_request_for_server()
        supports_type_hierarchy = lang_server.supports_type_hierarchy_request_for_server() is True
        if not supports_impl and not supports_type_hierarchy:
            return ImplementingLanguageServerSymbolsResult(
                symbols=[],
                coverage=ImplementationCoverage(unsupported_reason=lang_server.get_unsupported_implementation_reason()),
            )

        symbol = self.find_unique(name_path, substring_matching=False, within_relative_path=relative_file_path)
        if supports_impl:
            result = self.find_implementing_symbols_by_location_with_status(
                symbol.location,
                include_body=include_body,
                include_kinds=include_kinds,
                exclude_kinds=exclude_kinds,
            )
            if (
                not result.symbols
                and result.coverage.status != "unsupported"
                and symbol.symbol_kind in (SymbolKind.Class, SymbolKind.Interface)
                and not lang_server.supports_class_implementation_request()
            ):
                # fall back to direct subtypes for servers that answer textDocument/implementation for methods only
                subtype_result = self._find_subtype_symbols_by_location_with_coverage(
                    symbol.location,
                    include_body=include_body,
                    include_kinds=include_kinds,
                    exclude_kinds=exclude_kinds,
                )
                if subtype_result.coverage.status == "unsupported":
                    return result
                merged_coverage = ImplementationCoverage(
                    partial_reason=result.coverage.partial_reason or subtype_result.coverage.partial_reason,
                    failed_files=tuple(dict.fromkeys((*result.coverage.failed_files, *subtype_result.coverage.failed_files))),
                    skipped_files=tuple(dict.fromkeys((*result.coverage.skipped_files, *subtype_result.coverage.skipped_files))),
                    unresolved_superclasses=(*result.coverage.unresolved_superclasses, *subtype_result.coverage.unresolved_superclasses),
                    cycles=(*result.coverage.cycles, *subtype_result.coverage.cycles),
                    dropped_locations=(*result.coverage.dropped_locations, *subtype_result.coverage.dropped_locations),
                    coverage_causes=(*result.coverage.coverage_causes, *subtype_result.coverage.coverage_causes),
                    dropped_diagnostics=(*result.coverage.dropped_diagnostics, *subtype_result.coverage.dropped_diagnostics),
                    dropped_symbol_locations=(
                        *result.coverage.dropped_symbol_locations,
                        *subtype_result.coverage.dropped_symbol_locations,
                    ),
                )
                return ImplementingLanguageServerSymbolsResult(symbols=subtype_result.symbols, coverage=merged_coverage)
            return result

        # fall back directly to subtypes when only type hierarchy is advertised for a class or interface
        if symbol.symbol_kind in (SymbolKind.Class, SymbolKind.Interface) and supports_type_hierarchy:
            return self._find_subtype_symbols_by_location_with_coverage(
                symbol.location,
                include_body=include_body,
                include_kinds=include_kinds,
                exclude_kinds=exclude_kinds,
            )
        return ImplementingLanguageServerSymbolsResult(
            symbols=[],
            coverage=ImplementationCoverage(unsupported_reason=lang_server.get_unsupported_implementation_reason()),
        )

    def find_implementing_symbols(
        self,
        name_path: str,
        relative_file_path: str,
        include_body: bool = False,
        include_kinds: Sequence[SymbolKind] | None = None,
        exclude_kinds: Sequence[SymbolKind] | None = None,
    ) -> list[LanguageServerSymbol]:
        """
        Find all symbols that implement the specified symbol, which is assumed to be unique.

        :param name_path: the name path of the symbol to find implementations for. While this can be a matching pattern,
            it should usually be the full path to ensure uniqueness.
        :param relative_file_path: the relative path of the file in which the implemented symbol is defined.
        :param include_body: whether to include the body of all symbols in the result.
        :param include_kinds: which kinds of symbols to include in the result.
        :param exclude_kinds: which kinds of symbols to exclude from the result.
        """
        return self.find_implementing_symbols_with_status(
            name_path,
            relative_file_path=relative_file_path,
            include_body=include_body,
            include_kinds=include_kinds,
            exclude_kinds=exclude_kinds,
        ).symbols

    def find_implementing_symbols_by_location_with_status(
        self,
        symbol_location: LanguageServerSymbolLocation,
        include_body: bool = False,
        include_kinds: Sequence[SymbolKind] | None = None,
        exclude_kinds: Sequence[SymbolKind] | None = None,
    ) -> ImplementingLanguageServerSymbolsResult:
        """
        Like :meth:`find_implementing_symbols_by_location`, but returns an
        :class:`ImplementingLanguageServerSymbolsResult` carrying tri-state completeness metadata.
        """
        if not symbol_location.has_position_in_file():
            raise ValueError("Symbol location does not contain a valid position in a file")
        assert symbol_location.relative_path is not None
        assert symbol_location.line is not None
        assert symbol_location.column is not None
        lang_server = self.get_language_server(symbol_location.relative_path)
        if not lang_server.supports_implementation_request_for_server():
            return ImplementingLanguageServerSymbolsResult(
                symbols=[],
                coverage=ImplementationCoverage(unsupported_reason=lang_server.get_unsupported_implementation_reason()),
            )
        impl_result = lang_server.request_implementing_symbols_with_status(
            relative_file_path=symbol_location.relative_path,
            line=symbol_location.line,
            column=symbol_location.column,
            include_body=include_body,
        )
        return self._filter_implementing_symbols_result(
            impl_result,
            include_kinds=include_kinds,
            exclude_kinds=exclude_kinds,
        )

    def find_implementing_symbols_by_location(
        self,
        symbol_location: LanguageServerSymbolLocation,
        include_body: bool = False,
        include_kinds: Sequence[SymbolKind] | None = None,
        exclude_kinds: Sequence[SymbolKind] | None = None,
    ) -> list[LanguageServerSymbol]:
        """
        Find all symbols that implement the symbol at the given location.

        :param symbol_location: the location of the symbol for which to find implementations.
            Does not need to include an end_line, as it is unused in the search.
        :param include_body: whether to include the body of all symbols in the result.
        :param include_kinds: an optional sequence of ints representing the LSP symbol kind.
            If provided, only symbols of the given kinds will be included in the result.
        :param exclude_kinds: If provided, symbols of the given kinds will be excluded from the result.
            Takes precedence over include_kinds.
        :return: a list of symbols that implement the given symbol
        """
        return self.find_implementing_symbols_by_location_with_status(
            symbol_location,
            include_body=include_body,
            include_kinds=include_kinds,
            exclude_kinds=exclude_kinds,
        ).symbols

    def find_declaration_for_bound_target(
        self,
        target: BoundPositionTarget,
        *,
        include_body: bool = False,
    ) -> DefiningLanguageServerSymbolResult:
        """
        Resolves the declaration for a position bound to an exact source snapshot through the
        language server's authoritative navigation provider.

        :param target: bound position target carrying the captured source snapshot
        :param include_body: whether to include the defining symbol's verified body
        :return: structured defining-symbol result
        """
        lang_server = self.get_language_server(target.source.relative_path)
        nav = lang_server.get_authoritative_navigation()
        if not isinstance(nav, AuthoritativeNavigation):
            return self.find_declaration_with_status(
                relative_file_path=target.source.relative_path,
                line=target.position.line,
                column=target.position.character,
                include_body=include_body,
            )
        auth_result = nav.resolve_definition(target, include_body=include_body)
        defining = SolidLanguageServer._defining_symbol_result_from_authoritative(auth_result)
        return DefiningLanguageServerSymbolResult(
            symbol=LanguageServerSymbol(defining.symbol) if defining.symbol is not None else None,
            status=defining.status,
            reason=defining.reason,
            external_target=defining.external_target,
            candidates=list(defining.candidates),
            dropped_locations=list(defining.dropped_locations),
        )

    def find_declaration_with_status(
        self,
        relative_file_path: str,
        line: int,
        column: int,
        include_body: bool = False,
    ) -> DefiningLanguageServerSymbolResult:
        """
        Like :meth:`find_declaration`, but returns a :class:`DefiningLanguageServerSymbolResult`
        preserving structured resolution status and external/ambiguity/unsupported diagnostics.
        """
        lang_server = self.get_language_server(relative_file_path)
        res = lang_server.request_defining_symbol_with_status(
            relative_file_path=relative_file_path,
            line=line,
            column=column,
            include_body=include_body,
        )
        return DefiningLanguageServerSymbolResult(
            symbol=LanguageServerSymbol(res.symbol) if res.symbol is not None else None,
            status=res.status,
            reason=res.reason,
            external_target=res.external_target,
            candidates=list(res.candidates),
            dropped_locations=list(res.dropped_locations),
        )

    def find_subtype_symbols(
        self,
        name_path: str,
        relative_file_path: str,
        include_body: bool = False,
        include_kinds: Sequence[SymbolKind] | None = None,
        exclude_kinds: Sequence[SymbolKind] | None = None,
    ) -> list[LanguageServerSymbol]:
        """
        Find the subtypes of the specified type (the classes extending it, the types implementing it), which is
        assumed to be unique — the direct ones per the LSP specification; some servers (pyrefly) include indirect
        ones too. Empty when the server provides no type hierarchy.

        :param name_path: the name path of the type. While this can be a matching pattern, it should usually be the
            full path to ensure uniqueness.
        :param relative_file_path: the relative path of the file in which the type is defined.
        :param include_body: whether to include the body of the symbols in the result.
        :param include_kinds: which kinds of symbols to include in the result.
        :param exclude_kinds: which kinds of symbols to exclude from the result.
        """
        symbol = self.find_unique(name_path, substring_matching=False, within_relative_path=relative_file_path)
        return self.find_subtype_symbols_by_location(
            symbol.location, include_body=include_body, include_kinds=include_kinds, exclude_kinds=exclude_kinds
        )

    def find_subtype_symbols_by_location(
        self,
        symbol_location: LanguageServerSymbolLocation,
        include_body: bool = False,
        include_kinds: Sequence[SymbolKind] | None = None,
        exclude_kinds: Sequence[SymbolKind] | None = None,
    ) -> list[LanguageServerSymbol]:
        """
        Find the subtypes of the type at the given location (see :meth:`find_subtype_symbols`).
        """
        return self._find_type_hierarchy_symbols_by_location(
            symbol_location, subtypes=True, include_body=include_body, include_kinds=include_kinds, exclude_kinds=exclude_kinds
        )

    def find_supertype_symbols(
        self,
        name_path: str,
        relative_file_path: str,
        include_body: bool = False,
        include_kinds: Sequence[SymbolKind] | None = None,
        exclude_kinds: Sequence[SymbolKind] | None = None,
    ) -> list[LanguageServerSymbol]:
        """
        Find the supertypes of the specified type (the bases it extends, the interfaces it implements) that are
        defined within the project; the type is assumed to be unique. The direct ones per the LSP specification;
        some servers (pyrefly) include indirect ones too. Empty when the server provides no type hierarchy.

        :param name_path: the name path of the type. While this can be a matching pattern, it should usually be the
            full path to ensure uniqueness.
        :param relative_file_path: the relative path of the file in which the type is defined.
        :param include_body: whether to include the body of the symbols in the result.
        :param include_kinds: which kinds of symbols to include in the result.
        :param exclude_kinds: which kinds of symbols to exclude from the result.
        """
        symbol = self.find_unique(name_path, substring_matching=False, within_relative_path=relative_file_path)
        return self.find_supertype_symbols_by_location(
            symbol.location, include_body=include_body, include_kinds=include_kinds, exclude_kinds=exclude_kinds
        )

    def find_supertype_symbols_by_location(
        self,
        symbol_location: LanguageServerSymbolLocation,
        include_body: bool = False,
        include_kinds: Sequence[SymbolKind] | None = None,
        exclude_kinds: Sequence[SymbolKind] | None = None,
    ) -> list[LanguageServerSymbol]:
        """
        Find the supertypes of the type at the given location (see :meth:`find_supertype_symbols`).
        """
        return self._find_type_hierarchy_symbols_by_location(
            symbol_location, subtypes=False, include_body=include_body, include_kinds=include_kinds, exclude_kinds=exclude_kinds
        )

    def find_type_hierarchy_symbols_with_status(
        self,
        name_path: str,
        relative_file_path: str,
        *,
        subtypes: bool,
        include_body: bool = False,
        include_kinds: Sequence[SymbolKind] | None = None,
        exclude_kinds: Sequence[SymbolKind] | None = None,
    ) -> ImplementingLanguageServerSymbolsResult:
        """
        Find the subtypes or supertypes of the specified type (see :meth:`find_subtype_symbols` and
        :meth:`find_supertype_symbols`) together with the coverage of the query, which tells a type without related
        types from a language server without type hierarchy support.

        :param name_path: the name path of the type. While this can be a matching pattern, it should usually be the
            full path to ensure uniqueness.
        :param relative_file_path: the relative path of the file in which the type is defined.
        :param subtypes: whether to find the subtypes; if False, find the supertypes.
        :param include_body: whether to include the body of the symbols in the result.
        :param include_kinds: which kinds of symbols to include in the result.
        :param exclude_kinds: which kinds of symbols to exclude from the result.
        """
        symbol = self.find_unique(name_path, substring_matching=False, within_relative_path=relative_file_path)
        return self._find_type_hierarchy_symbols_by_location_with_coverage(
            symbol.location,
            subtypes=subtypes,
            include_body=include_body,
            include_kinds=include_kinds,
            exclude_kinds=exclude_kinds,
        )

    def _find_subtype_symbols_by_location_with_coverage(
        self,
        symbol_location: LanguageServerSymbolLocation,
        *,
        include_body: bool,
        include_kinds: Sequence[SymbolKind] | None,
        exclude_kinds: Sequence[SymbolKind] | None,
    ) -> ImplementingLanguageServerSymbolsResult:
        return self._find_type_hierarchy_symbols_by_location_with_coverage(
            symbol_location, subtypes=True, include_body=include_body, include_kinds=include_kinds, exclude_kinds=exclude_kinds
        )

    def _find_subtype_symbols_by_location_with_status(
        self,
        symbol_location: LanguageServerSymbolLocation,
        *,
        include_body: bool,
        include_kinds: Sequence[SymbolKind] | None,
        exclude_kinds: Sequence[SymbolKind] | None,
    ) -> tuple[list[LanguageServerSymbol], bool]:
        result = self._find_subtype_symbols_by_location_with_coverage(
            symbol_location,
            include_body=include_body,
            include_kinds=include_kinds,
            exclude_kinds=exclude_kinds,
        )
        return result.symbols, result.coverage.status != "unsupported"

    def _find_type_hierarchy_symbols_by_location(
        self,
        symbol_location: LanguageServerSymbolLocation,
        *,
        subtypes: bool,
        include_body: bool,
        include_kinds: Sequence[SymbolKind] | None,
        exclude_kinds: Sequence[SymbolKind] | None,
    ) -> list[LanguageServerSymbol]:
        return self._find_type_hierarchy_symbols_by_location_with_coverage(
            symbol_location, subtypes=subtypes, include_body=include_body, include_kinds=include_kinds, exclude_kinds=exclude_kinds
        ).symbols

    def _find_type_hierarchy_symbols_by_location_with_coverage(
        self,
        symbol_location: LanguageServerSymbolLocation,
        *,
        subtypes: bool,
        include_body: bool,
        include_kinds: Sequence[SymbolKind] | None,
        exclude_kinds: Sequence[SymbolKind] | None,
    ) -> ImplementingLanguageServerSymbolsResult:
        if not symbol_location.has_position_in_file():
            raise ValueError("Symbol location does not contain a valid position in a file")
        assert symbol_location.relative_path is not None
        assert symbol_location.line is not None
        assert symbol_location.column is not None
        lang_server = self.get_language_server(symbol_location.relative_path)
        if subtypes:
            result = lang_server.request_type_hierarchy_subtypes_with_coverage(
                symbol_location.relative_path, symbol_location.line, symbol_location.column, include_body=include_body
            )
        else:
            result = lang_server.request_type_hierarchy_supertypes_with_coverage(
                symbol_location.relative_path, symbol_location.line, symbol_location.column, include_body=include_body
            )
        related = result.symbols
        if include_kinds is not None:
            related = [s for s in related if s["kind"] in include_kinds]
        if exclude_kinds is not None:
            related = [s for s in related if s["kind"] not in exclude_kinds]
        return ImplementingLanguageServerSymbolsResult(symbols=[LanguageServerSymbol(s) for s in related], coverage=result.coverage)

    def find_declaration(
        self,
        relative_file_path: str,
        line: int,
        column: int,
        include_body: bool = False,
    ) -> LanguageServerSymbol | None:
        """
        Find the declaration/definition of the symbol at the given file position.

        :param relative_file_path: the relative path to the file in which the symbol usage occurs.
        :param line: the 0-based line number of the symbol usage.
        :param column: the 0-based column number of the symbol usage.
        :param include_body: whether to include the body of the defining symbol in the result.
        :return: the defining symbol, or None if no definition could be resolved.
        """
        return self.find_declaration_with_status(
            relative_file_path=relative_file_path,
            line=line,
            column=column,
            include_body=include_body,
        ).symbol

    def find_field_path_usages(self, target: BoundPositionTarget, *, include_snippets: bool = False) -> FieldPathUsagesResult:
        """Find producers, readers and existence checks for the selected field."""
        return self.get_language_server(target.source.relative_path).request_field_path_usages_with_status(
            target, include_snippets=include_snippets
        )

    def get_struct_shape(self, target: BoundPositionTarget, max_depth: int = 4, *, site_mode: StructShapeSiteMode) -> StructShapeResult:
        """Inspect the produced and consumed struct fields at the selected position."""
        return self.get_language_server(target.source.relative_path).request_struct_shape_with_status(
            target, max_depth=max_depth, site_mode=site_mode
        )

    def find_outgoing_calls(
        self,
        relative_file_path: str,
        caller_kind: Literal["name", "script"],
        name_path: str | None = None,
    ) -> AuthoritativeOutgoingResult:
        """
        Find depth-1 outgoing calls (verified resolved sites and unresolved sites) for an explicit
        caller in ``relative_file_path``.

        :param relative_file_path: the relative path to the file containing the caller.
        :param caller_kind: ``"name"`` for a named function/method/constructor caller, or ``"script"``
            for a top-level script file.
        :param name_path: required non-blank name path when ``caller_kind == "name"``; must be ``None``
            when ``caller_kind == "script"``. The legacy ``"<file>"`` sentinel is rejected.
        :return: immutable, source-verified outgoing-calls result with tri-state completeness metadata.
        """
        if caller_kind == "name":
            if not isinstance(name_path, str) or not name_path.strip():
                raise ValueError("name_path must be a non-empty string when caller_kind='name'.")
            if name_path.strip() == "<file>":
                raise ValueError("Legacy '<file>' sentinel is unsupported; pass caller_kind='script' with name_path=None.")
        elif caller_kind == "script":
            if name_path is not None:
                raise ValueError("name_path must be None when caller_kind='script'.")
        else:
            raise ValueError(f"caller_kind must be 'name' or 'script', got {caller_kind!r}.")

        lang_server = self.get_language_server(relative_file_path)
        nav = lang_server.get_authoritative_navigation()
        if isinstance(nav, AuthoritativeNavigation):
            if caller_kind == "script":
                snapshot, _view = nav.capture_source_view(relative_file_path)
                return nav.resolve_outgoing_calls(ScriptTarget(source=snapshot))
            assert name_path is not None
            return nav.resolve_outgoing_calls(nav.bind_name_target(relative_file_path, name_path))

        if caller_kind == "script":
            return AuthoritativeOutgoingResult(
                unsupported_reason=(
                    f"Script-level outgoing-call analysis is only supported by authoritative language servers "
                    f"(not {lang_server.language_id!r}); pass caller_kind='name' with a function or method name_path."
                ),
            )
        assert name_path is not None
        return self._find_outgoing_calls_via_call_hierarchy(lang_server, relative_file_path, name_path)

    @staticmethod
    def _try_lsp_range_to_navigation_range(raw_range: Any) -> NavigationRange | None:
        if not isinstance(raw_range, dict):
            return None
        start = raw_range.get("start")
        end = raw_range.get("end")
        if not isinstance(start, dict) or not isinstance(end, dict):
            return None
        sl, sc = start.get("line"), start.get("character")
        el, ec = end.get("line"), end.get("character")
        if any(not isinstance(v, int) or isinstance(v, bool) for v in (sl, sc, el, ec)):
            return None
        assert isinstance(sl, int) and isinstance(sc, int) and isinstance(el, int) and isinstance(ec, int)
        start_pos = NavigationPosition(line=max(0, sl), character=max(0, sc))
        end_pos = NavigationPosition(line=max(0, el), character=max(0, ec))
        if (start_pos.line, start_pos.character) > (end_pos.line, end_pos.character):
            end_pos = start_pos
        return NavigationRange(start=start_pos, end=end_pos)

    @staticmethod
    def _lsp_range_to_navigation_range(raw_range: lsp_types.Range | ls_types.Range) -> NavigationRange:
        parsed = LanguageServerSymbolRetriever._try_lsp_range_to_navigation_range(raw_range)
        if parsed is None:
            return NavigationRange(start=NavigationPosition(line=0, character=0), end=NavigationPosition(line=0, character=0))
        return parsed

    @staticmethod
    def _parse_symbol_kind_safe(raw_kind: Any) -> SymbolKind:
        if isinstance(raw_kind, int) and not isinstance(raw_kind, bool):
            try:
                return SymbolKind(raw_kind)
            except ValueError:
                return SymbolKind.Unknown
        return SymbolKind.Unknown

    @staticmethod
    def _symbol_kind_to_caller_kind(kind: SymbolKind) -> OutgoingCallerKind:
        if kind == SymbolKind.Constructor:
            return "constructor"
        if kind == SymbolKind.Method:
            return "method"
        return "function"

    @staticmethod
    def _symbol_kind_to_workspace_target_kind(kind: SymbolKind) -> OutgoingCallTargetKind:
        if kind == SymbolKind.Constructor:
            return "constructor"
        if kind == SymbolKind.Method:
            return "method"
        if kind in (SymbolKind.Class, SymbolKind.Interface, SymbolKind.Struct):
            return "class"
        return "function"

    @staticmethod
    def _symbol_kind_to_external_file_kind(kind: SymbolKind) -> ExternalFileTargetKind:
        if kind == SymbolKind.Method or kind == SymbolKind.Constructor:
            return "method"
        if kind in (SymbolKind.Class, SymbolKind.Interface, SymbolKind.Struct):
            return "class"
        if kind in (SymbolKind.Property, SymbolKind.Field):
            return "property"
        return "function"

    def _build_snapshot_for_workspace_file(self, relative_path: str, abs_path: str, uri: str) -> SymbolSourceSnapshot:
        raw_bytes = Path(abs_path).read_bytes() if os.path.isfile(abs_path) else b""
        sha_hex = hashlib.sha256(raw_bytes).hexdigest()
        return SymbolSourceSnapshot(
            uri=uri,
            absolute_path=abs_path,
            relative_path=relative_path,
            evidence=DiskSourceEvidence(raw_byte_sha256=sha_hex),
        )

    def _build_entity_from_call_hierarchy_item(
        self,
        lang_server: SolidLanguageServer,
        item: lsp_types.CallHierarchyItem,
        *,
        relative_path: str,
        abs_path: str,
        fallback_name_path: str | None = None,
    ) -> NavigationEntity | None:
        raw_uri = item.get("uri")
        uri = raw_uri.strip() if isinstance(raw_uri, str) and raw_uri.strip() else Path(abs_path).as_uri()
        nav_range = self._try_lsp_range_to_navigation_range(item.get("range"))
        nav_sel = self._try_lsp_range_to_navigation_range(item.get("selectionRange")) or nav_range
        if nav_range is None:
            nav_range = nav_sel
        if nav_range is None or nav_sel is None:
            return None
        symbol_kind = self._parse_symbol_kind_safe(item.get("kind"))
        raw_name = item.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            return None
        name = raw_name.strip()
        name_path = fallback_name_path or name
        raw_detail = item.get("detail")
        container_name = raw_detail.strip() if isinstance(raw_detail, str) else ""

        # enrich name_path from the server's document symbol when available
        try:
            resolved_sym = lang_server._request_symbol_at_location(
                relative_path,
                nav_sel.start.line,
                nav_sel.start.character,
                include_body=False,
                body_factory=None,
            )
            if resolved_sym is not None:
                wrapped = LanguageServerSymbol(resolved_sym)
                resolved_np = wrapped.get_name_path()
                if resolved_np:
                    name_path = resolved_np
                parent = wrapped.get_parent()
                if parent is not None:
                    container_name = parent.get_name_path()
        except Exception:
            pass

        entity_id = f"ch:{relative_path}:{nav_sel.start.line}:{nav_sel.start.character}:{name}"
        snapshot = self._build_snapshot_for_workspace_file(relative_path, abs_path, uri)
        return NavigationEntity(
            id=entity_id,
            entity_kind="symbol",
            uri=uri,
            relative_path=relative_path,
            absolute_path=abs_path,
            name=name,
            name_path=name_path,
            container_name=container_name,
            symbol_kind=symbol_kind,
            range=nav_range,
            selection_range=nav_sel,
            source_snapshot=snapshot,
            qualified_name=name_path,
        )

    _VIRTUAL_DROPPED_SCHEMES: frozenset[str] = frozenset({"untitled", "vscode-notebook-cell", "rust-analyzer-diagnostics-view", "output"})

    def _classify_call_hierarchy_file_uri(
        self,
        lang_server: SolidLanguageServer,
        target_uri: str,
        workspace_roots_real: list[tuple[Path, str]],
        repo_real: Path,
    ) -> tuple[Literal["workspace", "external", "dropped"], str | None, str | None, str | None]:
        """
        Classify a ``file://`` URI from LSP Call Hierarchy using ``realpath`` and project trust boundaries.

        Returns ``(kind, relative_path, abs_path, drop_reason)``.
        """
        parsed_uri = urlparse(target_uri)
        uri_netloc = parsed_uri.netloc.lower()
        if uri_netloc and uri_netloc != "localhost" and uri_netloc not in lang_server._get_configured_unc_authorities():
            return ("dropped", None, None, "outside_repository")

        try:
            lexical_abs = os.path.abspath(PathUtils.uri_to_path(target_uri))
        except (ValueError, OSError):
            return ("dropped", None, None, "invalid_item")

        lexical_path = Path(lexical_abs)
        real_abs = os.path.realpath(lexical_abs)
        real_path = Path(real_abs)

        # Check lexical containment in repo_root first so symlink escapes inside repo_root are caught cleanly
        repo_lexical = Path(os.path.abspath(lang_server.repository_root_path))
        in_repo_lexically = lexical_path.is_relative_to(repo_lexical) or real_path.is_relative_to(repo_real)

        # Match against realpath-canonicalized primary and additional workspace roots
        matched_root: tuple[Path, str] | None = None
        for root_real, root_base in workspace_roots_real:
            if real_path.is_relative_to(root_real):
                matched_root = (root_real, root_base)
                break

        if in_repo_lexically and matched_root is None:
            # Symlink inside the repository pointing outside the workspace trust boundary
            return ("dropped", None, None, "outside_repository")

        if matched_root is not None:
            root_real, _root_base = matched_root
            if root_real != repo_real:
                # Out-of-repository additional workspace folders cannot be represented as repo-relative paths
                # without colliding with repository files or bypassing project trust checks; classify as external.
                return ("external", None, real_abs, None)
            if not self.project.is_path_in_project(real_abs):
                return ("dropped", None, None, "outside_repository")
            target_rel = os.path.relpath(real_abs, str(repo_real)).replace("\\", "/")
            # Check ignore rules BEFORE os.path.isfile so non-existent ignored paths never leak as external
            is_file_flag = os.path.isfile(real_abs) if os.path.exists(real_abs) else True
            if self.project.is_ignored_path(target_rel, is_file=is_file_flag) or lang_server.is_ignored_path(target_rel):
                return ("dropped", None, None, "ignored_path")
            if not os.path.isfile(real_abs):
                return ("dropped", None, None, "nonexistent_path")
            return ("workspace", target_rel, real_abs, None)

        return ("external", None, lexical_abs, None)

    def _find_outgoing_calls_via_call_hierarchy(
        self,
        lang_server: SolidLanguageServer,
        relative_file_path: str,
        name_path: str,
    ) -> AuthoritativeOutgoingResult:
        """
        Best-effort multi-language depth-1 outgoing calls via LSP 3.17
        ``textDocument/prepareCallHierarchy`` + ``callHierarchy/outgoingCalls``.
        """
        repo_real = Path(os.path.realpath(lang_server.repository_root_path))
        caller_candidate_abs = os.path.abspath(os.path.join(lang_server.repository_root_path, relative_file_path))
        if os.path.isdir(caller_candidate_abs):
            raise ValueError(f"relative_path must be a file, not a directory: {relative_file_path!r}")
        if not os.path.isfile(caller_candidate_abs):
            raise FileNotFoundError(f"File not found: {relative_file_path!r}")
        if self.project.is_ignored_path(relative_file_path, is_file=True) or lang_server.is_ignored_path(relative_file_path):
            raise ValueError(f"Refusing to analyze ignored path: {relative_file_path!r}")

        caller_symbol = self.find_unique(name_path, substring_matching=False, within_relative_path=relative_file_path)
        if not caller_symbol.location.has_position_in_file():
            raise ValueError(f"Symbol {name_path!r} in {relative_file_path!r} lacks a valid file position.")
        assert caller_symbol.location.line is not None
        assert caller_symbol.location.column is not None
        effective_rel_path = caller_symbol.location.relative_path or relative_file_path

        prepared_item, ch_edges, supported = lang_server.request_call_hierarchy_outgoing_calls(
            effective_rel_path,
            caller_symbol.location.line,
            caller_symbol.location.column,
        )
        if not supported:
            return AuthoritativeOutgoingResult(
                unsupported_reason=(
                    f"Language server '{lang_server.language_id}' does not support outgoing-call analysis "
                    "(LSP textDocument/prepareCallHierarchy is unavailable)."
                ),
            )
        if prepared_item is None:
            return AuthoritativeOutgoingResult(
                unsupported_reason=(
                    f"Language server '{lang_server.language_id}' did not prepare a callable call-hierarchy item "
                    f"for {name_path!r} in {effective_rel_path!r}."
                ),
            )

        workspace_roots_real: list[tuple[Path, str]] = [(repo_real, str(repo_real))]
        extra_roots = getattr(lang_server, "_abs_workspace_folders_all", None) or ()
        for extra in extra_roots:
            extra_real = Path(os.path.realpath(str(extra)))
            if extra_real != repo_real and all(r != extra_real for r, _ in workspace_roots_real):
                workspace_roots_real.append((extra_real, str(extra_real)))

        # Resolve caller entity's true path from prepared_item URI (handles cross-file prepared items safely)
        caller_rel = effective_rel_path
        caller_abs = os.path.realpath(os.path.join(lang_server.repository_root_path, effective_rel_path))
        raw_prep_uri = prepared_item.get("uri")
        if isinstance(raw_prep_uri, str) and urlparse(raw_prep_uri.strip()).scheme.lower() == "file":
            cls_kind, prep_rel, prep_abs, _drop = self._classify_call_hierarchy_file_uri(
                lang_server, raw_prep_uri.strip(), workspace_roots_real, repo_real
            )
            if cls_kind == "workspace" and prep_rel is not None and prep_abs is not None:
                caller_rel = prep_rel
                caller_abs = prep_abs

        caller_entity = self._build_entity_from_call_hierarchy_item(
            lang_server,
            prepared_item,
            relative_path=caller_rel,
            abs_path=caller_abs,
            fallback_name_path=caller_symbol.get_name_path(),
        )
        if caller_entity is None:
            return AuthoritativeOutgoingResult(
                unsupported_reason=(
                    f"Language server '{lang_server.language_id}' returned a malformed call-hierarchy item "
                    f"for {name_path!r} in {effective_rel_path!r}."
                ),
            )

        dropped: list[NavigationDroppedLocation] = []
        edges_by_range: OrderedDict[tuple[int, int, int, int], tuple[NavigationRange, str, list[CallEdge]]] = OrderedDict()
        fallback_sites: list[ResolvedCallSite] = []
        seen_site_edges: set[tuple[tuple[int, int, int, int] | None, CallEdge]] = set()

        for ch_edge in ch_edges:
            target_item = ch_edge.item
            if not isinstance(target_item, dict):
                dropped.append(NavigationDroppedLocation(uri="", path=None, reason="invalid_item"))
                continue
            raw_uri = target_item.get("uri")
            if not isinstance(raw_uri, str) or not raw_uri.strip():
                dropped.append(NavigationDroppedLocation(uri="", path=None, reason="invalid_item"))
                continue
            target_uri = raw_uri.strip()
            raw_name = target_item.get("name")
            if not isinstance(raw_name, str) or not raw_name.strip():
                dropped.append(NavigationDroppedLocation(uri=target_uri, path=None, reason="invalid_item"))
                continue
            target_name = raw_name.strip()
            target_kind = self._parse_symbol_kind_safe(target_item.get("kind"))
            scheme = urlparse(target_uri).scheme.lower()

            callee: WorkspaceCallee | ExternalNavigationTarget
            if scheme == "file":
                cls_kind, target_rel, target_abs, drop_reason = self._classify_call_hierarchy_file_uri(
                    lang_server, target_uri, workspace_roots_real, repo_real
                )
                if cls_kind == "dropped":
                    dropped.append(NavigationDroppedLocation(uri=target_uri, path=None, reason=drop_reason or "invalid_item"))
                    continue
                if cls_kind == "workspace" and target_rel is not None and target_abs is not None:
                    entity = self._build_entity_from_call_hierarchy_item(
                        lang_server,
                        target_item,
                        relative_path=target_rel,
                        abs_path=target_abs,
                    )
                    if entity is None:
                        dropped.append(NavigationDroppedLocation(uri=target_uri, path=None, reason="invalid_item"))
                        continue
                    callee = WorkspaceCallee(entity=entity, kind=self._symbol_kind_to_workspace_target_kind(target_kind))
                else:
                    detail = target_item.get("detail")
                    qual = f"{detail.strip()}.{target_name}" if isinstance(detail, str) and detail.strip() else target_name
                    norm_file_uri = "file://" + target_uri[7:] if target_uri[:7].lower() == "file://" else target_uri
                    callee = FileExternalTarget(
                        qualified_name=qual,
                        kind=self._symbol_kind_to_external_file_kind(target_kind),
                        uri=norm_file_uri,
                    )
            else:
                if scheme in self._VIRTUAL_DROPPED_SCHEMES:
                    dropped.append(NavigationDroppedLocation(uri=target_uri, path=None, reason="outside_repository"))
                    continue
                detail = target_item.get("detail")
                base_qual = f"{detail.strip()}.{target_name}" if isinstance(detail, str) and detail.strip() else target_name
                qual = f"{base_qual} ({target_uri})"
                meta_kind: Literal["class", "method", "property"] = (
                    "class"
                    if target_kind in (SymbolKind.Class, SymbolKind.Interface, SymbolKind.Struct)
                    else "property"
                    if target_kind in (SymbolKind.Property, SymbolKind.Field)
                    else "method"
                )
                callee = MetadataExternalTarget(qualified_name=qual, kind=meta_kind)

            call_edge = CallEdge(
                callee=callee,
                edge_kind="constructor" if target_kind == SymbolKind.Constructor else "direct_call",
                is_virtual_dispatch=False,
            )
            valid_ranges = [r for raw in ch_edge.from_ranges if (r := self._try_lsp_range_to_navigation_range(raw)) is not None]
            if not valid_ranges:
                # Keep empty-fromRanges callees in separate sites so their expressions never overwrite one another
                dedup_key = (None, call_edge)
                if dedup_key not in seen_site_edges:
                    seen_site_edges.add(dedup_key)
                    fallback_sites.append(ResolvedCallSite(range=caller_entity.selection_range, expression=target_name, edges=(call_edge,)))
                continue

            for nav_r in valid_ranges:
                r_key = (nav_r.start.line, nav_r.start.character, nav_r.end.line, nav_r.end.character)
                dedup_key = (r_key, call_edge)
                if dedup_key in seen_site_edges:
                    continue
                seen_site_edges.add(dedup_key)
                if r_key not in edges_by_range:
                    edges_by_range[r_key] = (nav_r, target_name, [call_edge])
                else:
                    edges_by_range[r_key][2].append(call_edge)

        resolved_sites = (
            *(ResolvedCallSite(range=nav_r, expression=expr, edges=tuple(edge_list)) for nav_r, expr, edge_list in edges_by_range.values()),
            *fallback_sites,
        )
        return AuthoritativeOutgoingResult(
            caller=caller_entity,
            caller_kind=self._symbol_kind_to_caller_kind(caller_entity.symbol_kind),
            sites=resolved_sites,
            dropped_locations=tuple(dropped),
            best_effort_note=(
                "Best-effort LSP 3.17 callHierarchy/outgoingCalls result; "
                "dynamic, reflective, or indirect calls may be omitted by the language server."
            ),
        )

    def get_file_diagnostics(
        self,
        relative_file_path: str,
        start_line: int = 0,
        end_line: int = -1,
        min_severity: int = 4,
    ) -> list[ls_types.Diagnostic]:
        """
        Get diagnostics for a file, optionally restricted to a line range and minimum severity.

        :param relative_file_path: the relative path to the file.
        :param start_line: the first 0-based line to include.
        :param end_line: the last 0-based line to include. `-1` means until end of file.
        :param min_severity: minimum LSP severity to include, where 1=Error, 2=Warning, 3=Information, 4=Hint.
        :return: the diagnostics matching the requested constraints.
        """
        return self.get_file_diagnostics_with_status(relative_file_path, start_line, end_line, min_severity).diagnostics

    def get_file_diagnostics_with_status(
        self,
        relative_file_path: str,
        start_line: int = 0,
        end_line: int = -1,
        min_severity: int = 4,
    ) -> DocumentDiagnosticsResult:
        """
        Like :meth:`get_file_diagnostics`, but telling a file without diagnostics from one on which the language
        server has not reported.

        :param relative_file_path: the relative path to the file.
        :param start_line: the first 0-based line to include.
        :param end_line: the last 0-based line to include. `-1` means until end of file.
        :param min_severity: minimum LSP severity to include, where 1=Error, 2=Warning, 3=Information, 4=Hint.
        :return: the diagnostics matching the requested constraints and whether they rest on a report of the server.
        """
        lang_server = self.get_language_server(relative_file_path)
        return lang_server.request_text_document_diagnostics_with_status(
            relative_file_path=relative_file_path,
            start_line=start_line,
            end_line=end_line,
            min_severity=min_severity,
        )

    @staticmethod
    def _symbol_identity(symbol: LanguageServerSymbol) -> tuple[str | None, int | None, int | None, str]:
        return (symbol.relative_path, symbol.line, symbol.column, symbol.get_name_path())

    @staticmethod
    def _normalize_symbol_for_diagnostics(symbol: LanguageServerSymbol) -> LanguageServerSymbol:
        current_symbol = symbol
        while current_symbol.is_low_level():
            parent_symbol = current_symbol.get_parent()
            if parent_symbol is None:
                break
            current_symbol = parent_symbol
        return current_symbol

    def find_diagnostic_owner_symbol(self, relative_file_path: str, line: int, column: int) -> LanguageServerSymbol | None:
        """
        Find the symbol that should own a diagnostic at the given position.

        This prefers the structural container of the diagnostic over low-level symbols such as
        local variables, because diagnostics are typically more meaningful when grouped by the
        surrounding function, method, class, or analogous construct.

        :param relative_file_path: the relative path to the file containing the diagnostic.
        :param line: the 0-based line of the diagnostic.
        :param column: the 0-based column of the diagnostic.
        :return: the owning symbol, or None if no symbol could be resolved.
        """
        lang_server = self.get_language_server(relative_file_path)
        symbol_dict = lang_server.request_symbol_at_location(
            relative_file_path=relative_file_path,
            line=line,
            column=column,
        )
        if symbol_dict is None:
            return None
        return self._normalize_symbol_for_diagnostics(LanguageServerSymbol(symbol_dict))

    def _verify_symbol_source_if_present(self, symbol: LanguageServerSymbol) -> None:
        snapshot = symbol.source_snapshot
        relative_path = symbol.relative_path
        if not isinstance(snapshot, SymbolSourceSnapshot) or relative_path is None:
            return
        lang_server = self.get_language_server(relative_path)
        open_buf = lang_server.find_open_buffer_for_path(snapshot.absolute_path)
        SymbolSourceVerifier.read_verified_source(snapshot, open_buffer=open_buf)

    @staticmethod
    def _diagnostic_line_numbers(symbol: LanguageServerSymbol) -> tuple[int, int] | None:
        start_line, end_line = symbol.get_body_line_numbers()
        if start_line is None:
            if symbol.line is None:
                return None
            start_line = symbol.line
        if end_line is None:
            end_line = start_line
        return start_line, end_line

    def _get_diagnostics_for_symbol(self, symbol: LanguageServerSymbol, min_severity: int) -> DocumentDiagnosticsResult:
        relative_path = symbol.relative_path
        if relative_path is None:
            return DocumentDiagnosticsResult(diagnostics=[])

        self._verify_symbol_source_if_present(symbol)
        line_numbers = self._diagnostic_line_numbers(symbol)
        if line_numbers is None:
            return DocumentDiagnosticsResult(diagnostics=[])
        start_line, end_line = line_numbers
        result = self.get_file_diagnostics_with_status(
            relative_file_path=relative_path,
            start_line=start_line,
            end_line=end_line,
            min_severity=min_severity,
        )
        self._verify_symbol_source_if_present(symbol)
        return result

    @staticmethod
    def _reference_diagnostics_error(coverage: ReferenceCoverage) -> ValueError:
        """Explain why the reference search cannot support a complete diagnostic check."""
        return ValueError(
            f"Cannot verify symbol references for check_symbol_references=True: "
            f"reference lookup returned status '{coverage.status}'{format_navigation_coverage(coverage)}"
        )

    def _collect_authoritative_symbol_diagnostics(
        self,
        auth_refs: AuthoritativeReferencesResult,
        *,
        min_severity: int,
    ) -> SymbolDiagnosticsResult:
        if auth_refs.target is None or auth_refs.coverage.status != "complete":
            raise self._reference_diagnostics_error(auth_refs.coverage)

        # select the target and distinct physical owners before retrieving any document
        projector = _AuthoritativeReferenceProjector(auth_refs)
        target = projector.symbol_for(auth_refs.target)
        assert target.relative_path is not None
        lang_server = self.get_language_server(target.relative_path)
        exclude_kinds = (
            [SymbolKind.Package, SymbolKind.Namespace]
            if lang_server.include_file_and_section_reference_diagnostics()
            else [SymbolKind.File, SymbolKind.Module, SymbolKind.Package, SymbolKind.Namespace]
        )
        symbols_to_check: "OrderedDict[tuple[str | None, int | None, int | None, str], LanguageServerSymbol]" = OrderedDict()
        symbols_to_check[self._symbol_identity(target)] = target
        for occurrence in auth_refs.iter_owned_occurrences(include_file_symbols=True, exclude_kinds=exclude_kinds):
            assert occurrence.owner is not None
            owner = projector.symbol_for(occurrence.owner)
            symbols_to_check.setdefault(self._symbol_identity(owner), owner)

        # share one authoritative full report within each source revision
        groups: "OrderedDict[tuple[SolidLanguageServer, SymbolSourceSnapshot], list[tuple[int, LanguageServerSymbol]]]" = OrderedDict()
        for index, current_symbol in enumerate(symbols_to_check.values()):
            snapshot = current_symbol.source_snapshot
            relative_path = current_symbol.relative_path
            assert isinstance(snapshot, SymbolSourceSnapshot) and relative_path is not None
            current_ls = self.get_language_server(relative_path)
            groups.setdefault((current_ls, snapshot), []).append((index, current_symbol))

        diagnostics_by_position: dict[int, list[ls_types.Diagnostic]] = {}
        for (current_ls, _snapshot), grouped_symbols in groups.items():
            first_symbol = grouped_symbols[0][1]
            relative_path = first_symbol.relative_path
            assert relative_path is not None
            self._verify_symbol_source_if_present(first_symbol)
            report = current_ls.request_text_document_diagnostic_report(relative_path)
            self._verify_symbol_source_if_present(first_symbol)

            # apply the existing owner range and severity rules independently
            ranges = [self._diagnostic_line_numbers(current_symbol) for _, current_symbol in grouped_symbols]
            filtered = current_ls.filter_diagnostic_report_for_ranges(report, ranges, min_severity)
            for (index, _current_symbol), diagnostics in zip(grouped_symbols, filtered, strict=True):
                diagnostics_by_position[index] = diagnostics

        return SymbolDiagnosticsResult(
            diagnostics_by_symbol={
                current_symbol: diagnostics_by_position[index]
                for index, current_symbol in enumerate(symbols_to_check.values())
                if diagnostics_by_position.get(index)
            }
        )

    def _collect_symbol_diagnostics(
        self,
        symbol: LanguageServerSymbol,
        *,
        check_symbol_references: bool,
        min_severity: int,
    ) -> SymbolDiagnosticsResult:
        self._verify_symbol_source_if_present(symbol)
        symbols_to_check: "OrderedDict[tuple[str | None, int | None, int | None, str], LanguageServerSymbol]" = OrderedDict()
        symbols_to_check[self._symbol_identity(symbol)] = symbol

        if check_symbol_references:
            assert symbol.location.relative_path is not None
            lang_server = self.get_language_server(symbol.location.relative_path)
            if not lang_server.supports_reference_diagnostics():
                raise ValueError(
                    f"Language server '{lang_server.language_id}' does not support complete cross-file references "
                    "required for check_symbol_references=True."
                )
            exclude_kinds = (
                [SymbolKind.Package, SymbolKind.Namespace]
                if lang_server.include_file_and_section_reference_diagnostics()
                else [SymbolKind.File, SymbolKind.Module, SymbolKind.Package, SymbolKind.Namespace]
            )
            nav = lang_server.get_authoritative_navigation()
            if isinstance(nav, AuthoritativeNavigation):
                assert symbol.location.line is not None
                assert symbol.location.column is not None
                snap = symbol.source_snapshot
                if not isinstance(snap, SymbolSourceSnapshot):
                    snap, _view = nav.capture_source_view(symbol.location.relative_path)
                auth_refs = nav.resolve_references(
                    BoundPositionTarget(
                        source=snap,
                        position=NavigationPosition(line=symbol.location.line, character=symbol.location.column),
                    ),
                    include_declaration=False,
                    include_imports=False,
                    include_body=False,
                )
                return self._collect_authoritative_symbol_diagnostics(auth_refs, min_severity=min_severity)

            reference_result = self.find_referencing_symbols_with_status_by_location(
                symbol.location,
                include_body=False,
                exclude_kinds=exclude_kinds,
            )
            if reference_result.coverage.status != "complete":
                raise self._reference_diagnostics_error(reference_result.coverage)

            for reference in reference_result.references:
                reference_relative_path = reference.get_relative_path()
                normalized_reference_symbol = None
                if reference_relative_path is not None:
                    normalized_reference_symbol = self.find_diagnostic_owner_symbol(
                        relative_file_path=reference_relative_path,
                        line=reference.line,
                        column=reference.character,
                    )
                if normalized_reference_symbol is None:
                    normalized_reference_symbol = self._normalize_symbol_for_diagnostics(reference.symbol)
                symbols_to_check.setdefault(self._symbol_identity(normalized_reference_symbol), normalized_reference_symbol)

        result = SymbolDiagnosticsResult(diagnostics_by_symbol={})
        for current_symbol in symbols_to_check.values():
            file_result = self._get_diagnostics_for_symbol(current_symbol, min_severity=min_severity)
            if file_result.diagnostics:
                result.diagnostics_by_symbol[current_symbol] = file_result.diagnostics
            relative_path = current_symbol.relative_path
            if not file_result.is_reported and relative_path is not None and relative_path not in result.unreported_files:
                result.unreported_files.append(relative_path)
        return result

    def get_symbol_diagnostics(
        self,
        name_path: str,
        reference_file: str | None = None,
        check_symbol_references: bool = False,
        min_severity: int = 4,
    ) -> dict[LanguageServerSymbol, list[ls_types.Diagnostic]]:
        """
        Get diagnostics for the specified symbol and, optionally, for all symbols that reference it.

        :param name_path: the name path of the symbol to find. It should usually be unique.
        :param reference_file: optional file path used to disambiguate the symbol search.
        :param check_symbol_references: whether to additionally collect diagnostics for referencing symbols.
        :param min_severity: minimum LSP severity to include, where 1=Error, 2=Warning, 3=Information, 4=Hint.
        :return: a mapping from symbols to the diagnostics that overlap their body ranges.
        """
        return self.get_symbol_diagnostics_with_status(
            name_path, reference_file, check_symbol_references, min_severity
        ).diagnostics_by_symbol

    def get_symbol_diagnostics_with_status(
        self,
        name_path: str,
        reference_file: str | None = None,
        check_symbol_references: bool = False,
        min_severity: int = 4,
    ) -> SymbolDiagnosticsResult:
        """
        Like :meth:`get_symbol_diagnostics`, but also telling on which files the language server has not reported.

        :param name_path: the name path of the symbol to find. It should usually be unique.
        :param reference_file: optional file path used to disambiguate the symbol search.
        :param check_symbol_references: whether to additionally collect diagnostics for referencing symbols.
        :param min_severity: minimum LSP severity to include, where 1=Error, 2=Warning, 3=Information, 4=Hint.
        :return: the diagnostics by symbol and the files on which the server has not reported.
        """
        if reference_file and check_symbol_references:
            lang_server = self.get_language_server(reference_file)
            nav = lang_server.get_authoritative_navigation()
            if isinstance(nav, AuthoritativeNavigation):
                if not lang_server.supports_reference_diagnostics():
                    raise ValueError(
                        f"Language server '{lang_server.language_id}' does not support complete cross-file references "
                        "required for check_symbol_references=True."
                    )
                auth_refs = nav.resolve_references(
                    nav.bind_name_target(reference_file, name_path),
                    include_declaration=False,
                    include_imports=False,
                    include_body=False,
                )
                return self._collect_authoritative_symbol_diagnostics(auth_refs, min_severity=min_severity)

        symbol = self.find_unique(name_path, substring_matching=False, within_relative_path=reference_file or None)
        return self._collect_symbol_diagnostics(
            symbol,
            check_symbol_references=check_symbol_references,
            min_severity=min_severity,
        )

    def get_symbol_diagnostics_by_location(
        self,
        symbol_location: LanguageServerSymbolLocation,
        check_symbol_references: bool = False,
        min_severity: int = 4,
    ) -> dict[LanguageServerSymbol, list[ls_types.Diagnostic]]:
        """
        Get diagnostics for the symbol at the given location and, optionally, for all referencing symbols.

        :param symbol_location: location of the symbol to inspect.
        :param check_symbol_references: whether to additionally collect diagnostics for referencing symbols.
        :param min_severity: minimum LSP severity to include, where 1=Error, 2=Warning, 3=Information, 4=Hint.
        :return: an ordered mapping from symbols to the diagnostics that overlap their body ranges.
        """
        if not symbol_location.has_position_in_file():
            raise ValueError("Symbol location does not contain a valid position in a file")
        assert symbol_location.relative_path is not None
        assert symbol_location.line is not None
        assert symbol_location.column is not None

        lang_server = self.get_language_server(symbol_location.relative_path)
        nav = lang_server.get_authoritative_navigation()
        if isinstance(nav, AuthoritativeNavigation) and check_symbol_references:
            if not lang_server.supports_reference_diagnostics():
                raise ValueError(
                    f"Language server '{lang_server.language_id}' does not support complete cross-file references "
                    "required for check_symbol_references=True."
                )
            snap, _view = nav.capture_source_view(symbol_location.relative_path)
            auth_refs = nav.resolve_references(
                BoundPositionTarget(
                    source=snap,
                    position=NavigationPosition(line=symbol_location.line, character=symbol_location.column),
                ),
                include_declaration=False,
                include_imports=False,
                include_body=False,
            )
            return self._collect_authoritative_symbol_diagnostics(auth_refs, min_severity=min_severity).diagnostics_by_symbol

        symbol = self.find_by_location(symbol_location)
        if symbol is None:
            symbol_dict = lang_server.request_symbol_at_location(
                relative_file_path=symbol_location.relative_path,
                line=symbol_location.line,
                column=symbol_location.column,
            )
            if symbol_dict is None:
                return {}
            symbol = LanguageServerSymbol(symbol_dict)

        return self._collect_symbol_diagnostics(
            symbol,
            check_symbol_references=check_symbol_references,
            min_severity=min_severity,
        ).diagnostics_by_symbol

    def get_symbol_overview_with_status(
        self,
        relative_path: str,
        depth: int = 0,
    ) -> LanguageServerSymbolQueryResult:
        """
        Retrieve the top-level symbol overview for a single file together with completeness metadata.

        For language servers supporting authoritative symbol queries, requests a file-scoped query
        directly (using logical ownership expansion when ``depth > 0``).
        """
        lang_server = self.get_language_server(relative_path)
        if lang_server.supports_authoritative_symbol_query():
            effective_depth = max(0, depth)
            query = SymbolQuery(
                scope_kind="file",
                scope_relative_path=relative_path,
                selector=SymbolQueryAllSelector(top_level_only=True),
                view="logical" if effective_depth > 0 else "physical",
                depth=effective_depth,
            )
            query_res = lang_server.request_symbol_query(query)
            unified_nodes = lang_server.materialize_symbol_query_result(query_res, include_body=False)
            if read := WorkspaceRead.current(self.project):
                read.confirm(lang_server, query_res)
            return LanguageServerSymbolQueryResult(
                symbols=[LanguageServerSymbol(node) for node in unified_nodes],
                coverage=query_res.coverage,
                scope_kind="file",
            )

        path_to_unified_symbols = lang_server.request_overview(relative_path)
        symbols = [LanguageServerSymbol(us) for us in path_to_unified_symbols.get(relative_path, [])]
        return LanguageServerSymbolQueryResult(
            symbols=symbols,
            scope_kind="file",
        )

    def get_symbol_overview(self, relative_path: str) -> dict[str, list[LanguageServerSymbol]]:
        """
        :param relative_path: the path of the file for which to get the symbol overview
        :return: a mapping from file paths to lists of symbols.
            For the case where a file is passed, the mapping will contain a single entry.
        """
        lang_server = self.get_language_server(relative_path)
        abs_path = os.path.join(self.project.project_root, relative_path)
        if os.path.isfile(abs_path) and lang_server.supports_authoritative_symbol_query():
            return {relative_path: self.get_symbol_overview_with_status(relative_path, depth=0).symbols}
        path_to_unified_symbols = lang_server.request_overview(relative_path)
        return {k: [LanguageServerSymbol(us) for us in v] for k, v in path_to_unified_symbols.items()}


class JetBrainsSymbol(Symbol):
    def __init__(self, symbol_dict: jb.SymbolDTO, project: Project) -> None:
        """
        :param symbol_dict: dictionary as returned by the JetBrains plugin client.
        """
        self._project = project
        self._dict = symbol_dict
        self._cached_file_content: str | None = None
        self._cached_body_start_position: PositionInFile | None = None
        self._cached_body_end_position: PositionInFile | None = None
        self._cached_body = symbol_dict.get("body")

    def _tostring_includes(self) -> list[str]:
        return []

    def _tostring_additional_entries(self) -> dict[str, Any]:
        return dict(name_path=self.get_name_path(), relative_path=self.get_relative_path(), type=self._dict["type"])

    def get_name_path(self) -> str:
        return self._dict["name_path"]

    def get_relative_path(self) -> str:
        return self._dict["relative_path"]

    def get_file_content(self) -> str:
        if self._cached_file_content is None:
            rel_path = self.get_relative_path()
            self._project.validate_relative_path(rel_path, allow_external=True)
            self._cached_file_content = self._project.read_file(rel_path)
        return self._cached_file_content

    def is_position_in_file_available(self) -> bool:
        return "text_range" in self._dict

    def get_body_start_position(self) -> PositionInFile | None:
        if not self.is_position_in_file_available():
            return None
        if self._cached_body_start_position is None:
            pos = self._dict["text_range"]["start_pos"]
            line, col = pos["line"], pos["col"]
            self._cached_body_start_position = PositionInFile(line=line, col=col)
        return self._cached_body_start_position

    def get_body_end_position(self) -> PositionInFile | None:
        if not self.is_position_in_file_available():
            return None
        if self._cached_body_end_position is None:
            pos = self._dict["text_range"]["end_pos"]
            line, col = pos["line"], pos["col"]
            self._cached_body_end_position = PositionInFile(line=line, col=col)
        return self._cached_body_end_position

    @property
    def body(self) -> str | None:
        if self._cached_body is not None:
            return self._cached_body
        start_position = self.get_body_start_position()
        if start_position is None:
            return None
        end_position = self.get_body_end_position()
        assert end_position is not None, "If start position is available, end position should also be available. Symbol: {self}"
        file_content = self.get_file_content()
        self._cached_body = TextUtils.get_text_in_range(
            file_content, start_position.line, start_position.col, end_position.line, end_position.col
        )
        return self._cached_body

    @property
    def name(self) -> str:
        return self._dict["name_path"].split("/")[-1]

    def is_neighbouring_definition_separated_by_empty_line(self) -> bool:
        # NOTE: Symbol types cannot really be differentiated, because types are not handled in a language-agnostic way.
        return False


TSymbolDict = TypeVar("TSymbolDict")
GroupedSymbolDict = dict[str, list[dict] | dict[str, dict]]


class SymbolDictGrouper(Generic[TSymbolDict], ABC):
    """
    A utility class for grouping a list of symbol dictionaries by one or more specified keys.

    If an instance is statically initialised (upon module import), then this establishes a guarantee
    that the specified keys are defined in the symbol dictionary type, ensuring at least basic type safety.
    The respective ValueError will immediately be apparent.
    """

    def __init__(
        self,
        symbol_dict_type: type[TSymbolDict],
        children_key: Any,
        group_keys: list[Any],
        group_children_keys: list[Any],
        collapse_singleton: bool,
    ) -> None:
        """
        :param symbol_dict_type: the TypedDict type that represents the type of the symbol dictionaries to be grouped
        :param children_key: the key in the symbol dictionaries that contains the list of child symbols (for recursive grouping).
        :param group_keys: keys by which to group the symbol dictionaries. Must be a subset of the keys of `symbol_dict_type`.
        :param group_children_keys: keys by which to group the child symbol dictionaries. Must be a subset of the keys of `symbol_dict_type`.
        :param collapse_singleton: whether to collapse dictionaries containing a single entry after regrouping to just the entry's value
        """
        # check whether the type contains all the keys specified in `keys` and raise an error if not.
        if not hasattr(symbol_dict_type, "__annotations__"):
            raise ValueError(f"symbol_dict_type must be a TypedDict type, got {symbol_dict_type}")
        symbol_dict_keys = set(symbol_dict_type.__annotations__.keys())
        for key in group_keys + [children_key] + group_children_keys:
            if key not in symbol_dict_keys:
                raise ValueError(f"symbol_dict_type {symbol_dict_type} does not contain key '{key}'")

        self._children_key = children_key
        self._group_keys = group_keys
        self._group_children_keys = group_children_keys
        self._collapse_singleton = collapse_singleton
        self._is_enabled = True

    def _group_by(self, l: list[dict], keys: list[str], children_keys: list[str], is_children: bool) -> dict[str, Any] | list[Any]:
        """
        :param l: the list of symbol dictionaries to group
        :param keys: the keys to group by
        :param children_keys: the keys to group the children by
        :param is_children: whether this is a children grouping operation
        :return: the (grouped) symbols
        """
        if len(keys) > 0:
            # group by the first key
            grouped: dict[str, Any] = {}
            for item in l:
                key_value = item.pop(keys[0], "unknown")
                if key_value not in grouped:
                    grouped[key_value] = []
                grouped[key_value].append(item)
            # continue grouping by the remaining keys
            for k, group in grouped.items():
                grouped[k] = self._group_by(group, keys[1:], children_keys, is_children=is_children)
            return grouped
        else:
            # grouping is complete; now group the children if necessary
            for item in l:
                if self._children_key in item:
                    children = item[self._children_key]
                    item[self._children_key] = self._group_by(children, children_keys, children_keys, is_children=True)
            # post-process final items
            return [self._transform_item(item, is_children) for item in l]

    def _transform_item(self, item: dict, is_child: bool) -> dict:
        """
        Post-processes a final group item (which has been regrouped, i.e. some keys may have been removed),
        collapsing singleton items (and items containing only a single non-children key)

        :param item: the item to post-process
        :param is_child: whether the item is a child item
        """
        if self._collapse_singleton:
            if len(item) == 1:
                # {"name": "foo"} -> "foo"
                # if there is only a single entry, collapse the dictionary to just the value of that entry
                return next(iter(item.values()))
            elif len(item) == 2 and self._children_key in item:
                # {"name": "foo", "children": {...}} -> {"foo": {...}}
                # if there are exactly two entries and one of them is the children key,
                # convert to {other_value: children}
                other_key = next(k for k in item.keys() if k != self._children_key)
                new_item = {item[other_key]: item[self._children_key]}
                return new_item
        return item

    @property
    def is_enabled(self) -> bool:
        return self._is_enabled

    @property
    def groups_by_file(self) -> bool:
        return self._is_enabled and self._group_keys[:1] == ["relative_path"]

    def group(self, symbols: list[TSymbolDict]) -> GroupedSymbolDict | list:
        """
        :param symbols: the symbols to group
        :return: dictionary with the symbols grouped as defined at construction if at least one key was used for grouping,
            otherwise the list of symbols (potentially transformed)
        """
        # avoid side effects by working on a deep-copy
        symbols_copy = copy.deepcopy(symbols)

        if not self._is_enabled:
            return symbols_copy

        return self._group_by(symbols_copy, self._group_keys, self._group_children_keys, is_children=False)

    @contextmanager
    def disabled_context(self) -> Iterator[None]:
        """
        A context manager that temporarily disables grouping.
        """
        original_state = self._is_enabled
        self._is_enabled = False
        try:
            yield
        finally:
            self._is_enabled = original_state


class LanguageServerSymbolDictGrouper(SymbolDictGrouper[LanguageServerSymbol.OutputDict]):
    def __init__(
        self,
        group_keys: list[LanguageServerSymbol.OutputDictKey],
        group_children_keys: list[LanguageServerSymbol.OutputDictKey],
        collapse_singleton: bool = False,
    ) -> None:
        super().__init__(LanguageServerSymbol.OutputDict, "children", group_keys, group_children_keys, collapse_singleton)


class JetBrainsSymbolDictGrouper(SymbolDictGrouper[jb.SymbolDTO]):
    def __init__(
        self,
        group_keys: list[jb.SymbolDTOKey],
        group_children_keys: list[jb.SymbolDTOKey],
        collapse_singleton: bool = False,
        map_name_path_to_name: bool = False,
    ) -> None:
        """
        :param group_keys: keys to group main symbols by
        :param group_children_keys: keys to group child symbols by
        :param collapse_singleton: whether to collapse singleton symbol dictionaries
        :param map_name_path_to_name: whether to transform the "name_path" key of child symbols to the bare "name"
        """
        super().__init__(jb.SymbolDTO, "children", group_keys, group_children_keys, collapse_singleton)
        self._map_name_path_to_name = map_name_path_to_name

    def _transform_item(self, item: dict, is_child: bool) -> dict:
        if self._map_name_path_to_name and is_child:
            # {"name_path: "Class/myMethod"} -> {"name: "myMethod"}
            new_item = dict(item)
            if "name_path" in item:
                name_path = new_item.pop("name_path")
                new_item["name"] = name_path.split("/")[-1]
            return super()._transform_item(new_item, is_child)
        else:
            return super()._transform_item(item, is_child)
