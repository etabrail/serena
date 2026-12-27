"""Admit source files and bind the locations in one MATLAB field analysis response."""

# SPDX-License-Identifier: MIT

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, NoReturn, TypeVar, cast

from solidlsp import ls_types
from solidlsp.field_analysis import FieldSite, FieldSiteContext
from solidlsp.language_servers.matlab_navigation_files import validate_lsp_range
from solidlsp.language_servers.matlab_sources import MatlabSourceTable
from solidlsp.ls_exceptions import InvalidTextLocationError, SolidLSPException, StaleSymbolSourceError
from solidlsp.navigation import DroppedReferenceLocation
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


class MatlabFieldSources:
    """Share source admission and range verification across usage and shape sites."""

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

    def __init__(self, language_server: MatlabLanguageServer, method: str, target: SymbolSourceSnapshot, sources: object) -> None:
        self._ls = language_server
        self._method = method
        self._sources = MatlabSourceTable(sources, method, target)
        self._uris = tuple(self._sources.uris)
        self._contexts: list[_BoundContext | DroppedReferenceLocation] = []
        self.dropped_locations: list[DroppedReferenceLocation] = []
        self._source_cache: dict[int, _FieldFile | DroppedReferenceLocation] = {}
        self._next_context_id = 0

    def _fail(self, message: str) -> NoReturn:
        raise SolidLSPException(f"Invalid {self._method} response: {message}")

    def _source(self, source_id: object) -> _FieldFile | DroppedReferenceLocation:
        """Cache one admission decision per referenced source ID."""
        if type(source_id) is not int or not 0 <= source_id < len(self._uris):
            self._fail("invalid sourceId.")
        if source_id not in self._source_cache:
            uri = self._uris[source_id]
            absolute, relative, reason = self._ls._normalize_workspace_file_uri(uri, require_exists=False)
            if reason is not None or absolute is None or relative is None:
                self._source_cache[source_id] = DroppedReferenceLocation(uri="", reason=reason or "invalid_item")
            else:
                self._source_cache[source_id] = _FieldFile(snapshot=self._sources.admit(uri, absolute, relative))
        return self._source_cache[source_id]

    def location(self, source_id: object, location: ls_types.Range) -> SymbolSourceSnapshot | None:
        source = self._source(source_id)
        if isinstance(source, DroppedReferenceLocation):
            self.dropped_locations.append(source)
            return None
        source.ranges.append(location)
        return source.snapshot

    def check_coverage(self) -> None:
        """Check all references, including locations excluded by project policy."""
        if len(self._source_cache) != len(self._uris) or self._next_context_id != len(self._contexts):
            self._fail("unreferenced source or site context.")

    def bind_contexts(self, raw: object) -> None:
        """Bind each distinct context to its source without counting it as an occurrence."""
        if not isinstance(raw, list):
            self._fail("siteContexts must be a list.")

        # validate the complete context identity even for files excluded by project policy
        required = {"sourceId", "expression", "enclosingScope", "syntaxKind", "conditional"}
        seen: set[tuple[int, str, str, str, bool, str | None]] = set()
        contexts: list[_BoundContext | DroppedReferenceLocation] = []
        for index, raw_item in enumerate(raw):
            if not isinstance(raw_item, dict) or raw_item.keys() not in (required, required | {"viaHelper"}):
                self._fail(f"unexpected keys in siteContexts[{index}].")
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
                self._fail(f"malformed siteContexts[{index}].")
            key = (source_id, expression, scope, syntax, conditional, helper)
            if key in seen:
                self._fail(f"duplicate context at siteContexts[{index}].")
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
        self._contexts = contexts

    def resolve_site(
        self,
        item: dict[str, Any],
        label: str,
        create: Callable[[FieldSiteContext, ls_types.Range], _SiteResult],
    ) -> _SiteResult | None:
        context_id = item["contextId"]
        if type(context_id) is not int or not 0 <= context_id < len(self._contexts) or context_id > self._next_context_id:
            self._fail(f"invalid contextId in {label}.")
        if context_id == self._next_context_id:
            self._next_context_id += 1

        bound = self._contexts[context_id]
        location = validate_lsp_range(item["range"], self._method, label, exact_keys=True)
        if isinstance(bound, DroppedReferenceLocation):
            self.dropped_locations.append(bound)
            return None
        bound.source.ranges.append(location)
        return create(bound.context, location)

    def admit_shape_source(self, source_id: int) -> bool:
        """Register a contributing revision even when it has no sampled sites."""
        return isinstance(self._source(source_id), _FieldFile)

    def read_shape_site(self, raw: object, label: str) -> FieldSite | None:
        """Resolve one sampled shape site or account for its exclusion."""
        if not isinstance(raw, dict) or raw.keys() != {"contextId", "range"}:
            self._fail(f"malformed site in {label}.")
        return self.resolve_site(
            cast(dict[str, Any], raw),
            label,
            lambda context, location: FieldSite(context=context, range=location),
        )

    def verify(self, *, include_snippets: bool = False) -> dict[str, dict[int, str]]:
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
