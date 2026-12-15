"""MATLAB selectors for symbol queries and source-bound actions."""

# SPDX-License-Identifier: MIT

from __future__ import annotations

from typing import Literal, NotRequired, TypedDict

from solidlsp.ls import (
    SymbolQueryAllSelector,
    SymbolQueryNamePathSelector,
    SymbolQueryPathSegment,
    SymbolQueryQualifiedNameSelector,
    SymbolQuerySelector,
)
from solidlsp.navigation import NamedNavigationSelector, NavigationNamePathSelector, NavigationPathSegment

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
