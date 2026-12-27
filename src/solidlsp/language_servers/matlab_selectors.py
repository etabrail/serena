"""MATLAB selectors for symbol queries and source-bound actions."""

# SPDX-License-Identifier: MIT

from __future__ import annotations

import re
from typing import ClassVar, Literal, NotRequired, TypedDict

from solidlsp.ls import (
    SymbolMatchMode,
    SymbolQueryAllSelector,
    SymbolQueryNamePathSelector,
    SymbolQueryPathSegment,
    SymbolQueryQualifiedNameSelector,
    SymbolQuerySelector,
)
from solidlsp.navigation import NamedNavigationSelector, NavigationNamePathSelector, NavigationPathSegment, NavigationQualifiedNameSelector

_WireMatchMode = Literal["exact", "suffix", "substring", "anchoredSubstring"]


class _All(TypedDict):
    kind: Literal["all"]
    topLevelOnly: NotRequired[Literal[True]]


class _Segment(TypedDict):
    name: str
    overloadIndex: NotRequired[int]


class _NamePath(TypedDict):
    kind: Literal["namePath"]
    segments: list[_Segment]
    matchMode: _WireMatchMode


class _QualifiedName(TypedDict):
    kind: Literal["qualifiedName"]
    qualifiedPath: str
    matchMode: _WireMatchMode
    overloadIndex: NotRequired[int]
    localSegments: NotRequired[list[_Segment]]


class MatlabSelectorParser:
    """Parse MATLAB name paths for catalog queries and source-bound actions."""

    _SYMBOL_SEGMENT_OVERLOAD_RE: ClassVar[re.Pattern[str]] = re.compile(r"^(.*)\[(\d+)\]$")

    @classmethod
    def _parse_selector_segment(cls, raw_segment: str, *, full_pattern: str) -> SymbolQueryPathSegment:
        if not raw_segment:
            raise ValueError(f"Invalid symbol pattern with empty segment: {full_pattern!r}")
        match = cls._SYMBOL_SEGMENT_OVERLOAD_RE.match(raw_segment)
        if match is not None:
            name, idx_str = match.group(1), match.group(2)
            if not name:
                raise ValueError(f"Invalid symbol pattern with empty name before overload index: {full_pattern!r}")
            return SymbolQueryPathSegment(name=name, overload_index=int(idx_str))
        return SymbolQueryPathSegment(name=raw_segment)

    @classmethod
    def parse_query(
        cls, name_path_pattern: str, *, substring_matching: bool = False
    ) -> SymbolQueryNamePathSelector | SymbolQueryQualifiedNameSelector:
        """
        Parse a MATLAB symbol query pattern into a typed :data:`SymbolQuerySelector`.

        Single canonical grammar:
        - Optional leading ``/`` anchors the match to the start of the qualified path or file-local path.
        - Optional trailing ``/`` is stripped.
        - If the first ``/``-delimited component contains ``.``, it is parsed as a
          :class:`SymbolQueryQualifiedNameSelector` (dotted namespace/class/member path,
          preserving opaque dotted names like ``get.Prop`` and converter methods, plus any
          subsequent ``/``-delimited local/nested segments).
        - Otherwise, all ``/``-delimited components are parsed as a
          :class:`SymbolQueryNamePathSelector`.
        """
        if not isinstance(name_path_pattern, str) or not name_path_pattern.strip():
            raise ValueError("name_path_pattern must be a non-empty string.")

        anchored = name_path_pattern.startswith("/")
        trimmed = name_path_pattern[1:] if anchored else name_path_pattern
        if trimmed.endswith("/"):
            trimmed = trimmed[:-1]
        if not trimmed:
            raise ValueError(f"Invalid empty symbol pattern: {name_path_pattern!r}")

        parts = trimmed.split("/")
        if any(not part for part in parts):
            raise ValueError(f"Invalid symbol pattern with empty segment: {name_path_pattern!r}")

        match_mode: SymbolMatchMode
        if anchored:
            match_mode = "anchored_substring" if substring_matching else "exact"
        else:
            match_mode = "substring" if substring_matching else "suffix"

        if "." in parts[0]:
            head_seg = cls._parse_selector_segment(parts[0], full_pattern=name_path_pattern)
            if head_seg.name.startswith(".") or ".." in head_seg.name:
                raise ValueError(f"Invalid dotted qualified symbol pattern: {name_path_pattern!r}")
            local_segments = tuple(cls._parse_selector_segment(p, full_pattern=name_path_pattern) for p in parts[1:])
            return SymbolQueryQualifiedNameSelector(
                qualified_path=head_seg.name,
                overload_index=head_seg.overload_index,
                local_segments=local_segments,
                match_mode=match_mode,
            )

        segments = tuple(cls._parse_selector_segment(p, full_pattern=name_path_pattern) for p in parts)
        return SymbolQueryNamePathSelector(segments=segments, match_mode=match_mode)

    @classmethod
    def parse_action(cls, name_path: str) -> NamedNavigationSelector:
        """Select one exact or suffix path for a source-bound action."""
        parsed = cls.parse_query(name_path)
        match_mode: Literal["exact", "suffix"] = "exact" if parsed.match_mode == "exact" else "suffix"
        if isinstance(parsed, SymbolQueryNamePathSelector):
            return NavigationNamePathSelector(
                segments=tuple(NavigationPathSegment(name=seg.name, overload_index=seg.overload_index) for seg in parsed.segments),
                match_mode=match_mode,
            )
        return NavigationQualifiedNameSelector(
            qualified_path=parsed.qualified_path,
            overload_index=parsed.overload_index,
            local_segments=tuple(NavigationPathSegment(name=seg.name, overload_index=seg.overload_index) for seg in parsed.local_segments),
            match_mode=match_mode,
        )


class MatlabSelectorEncoder:
    """Validate typed selectors before sending them to MATLAB."""

    @classmethod
    def encode_query(cls, selector: SymbolQuerySelector) -> _All | _NamePath | _QualifiedName:
        """Encode a catalog query, including enumeration and substring searches."""
        if isinstance(selector, SymbolQueryAllSelector):
            if type(selector.top_level_only) is not bool:
                raise ValueError("top_level_only must be a boolean.")
            return {"kind": "all", "topLevelOnly": True} if selector.top_level_only else {"kind": "all"}
        if not isinstance(selector, SymbolQueryNamePathSelector | SymbolQueryQualifiedNameSelector):
            raise ValueError(f"Unsupported symbol query selector type: {type(selector).__name__}")
        return cls._encode_named(selector)

    @classmethod
    def encode_action(cls, selector: NamedNavigationSelector) -> _NamePath | _QualifiedName:
        """Restrict source-bound operations to exact or suffix selections."""
        if not isinstance(selector, NamedNavigationSelector) or selector.match_mode not in ("exact", "suffix"):
            raise ValueError("A MATLAB action requires an exact or suffix navigation selector.")
        return cls._encode_named(selector)

    @staticmethod
    def _overload_index(index: int) -> int:
        if type(index) is not int or index < 0:
            raise ValueError("overload_index must be a non-negative integer.")
        return index

    @classmethod
    def _encode_segment(cls, segment: SymbolQueryPathSegment | NavigationPathSegment) -> _Segment:
        if not isinstance(segment, SymbolQueryPathSegment | NavigationPathSegment) or not isinstance(segment.name, str) or not segment.name:
            raise ValueError("A MATLAB selector segment requires a non-empty name.")
        item: _Segment = {"name": segment.name}
        if segment.overload_index is not None:
            item["overloadIndex"] = cls._overload_index(segment.overload_index)
        return item

    @classmethod
    def _encode_named(
        cls, selector: SymbolQueryNamePathSelector | SymbolQueryQualifiedNameSelector | NamedNavigationSelector
    ) -> _NamePath | _QualifiedName:
        # translate the query-only anchored match mode to its protocol spelling
        if selector.match_mode not in ("exact", "suffix", "substring", "anchored_substring"):
            raise ValueError(f"Unsupported MATLAB selector match mode: {selector.match_mode!r}.")
        mode: _WireMatchMode = "anchoredSubstring" if selector.match_mode == "anchored_substring" else selector.match_mode

        if isinstance(selector, SymbolQueryNamePathSelector | NavigationNamePathSelector):
            if not isinstance(selector.segments, tuple) or not selector.segments:
                raise ValueError("A MATLAB name path requires at least one segment.")
            return {"kind": "namePath", "segments": [cls._encode_segment(s) for s in selector.segments], "matchMode": mode}

        if not isinstance(selector.qualified_path, str) or not selector.qualified_path:
            raise ValueError("A MATLAB qualified name requires a non-empty qualified_path.")
        if not isinstance(selector.local_segments, tuple):
            raise ValueError("local_segments must be a tuple of path segments.")
        encoded: _QualifiedName = {"kind": "qualifiedName", "qualifiedPath": selector.qualified_path, "matchMode": mode}
        if selector.overload_index is not None:
            encoded["overloadIndex"] = cls._overload_index(selector.overload_index)
        if selector.local_segments:
            encoded["localSegments"] = [cls._encode_segment(s) for s in selector.local_segments]
        return encoded
