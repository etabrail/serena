# SPDX-License-Identifier: GPL-3.0-or-later
"""
MATLAB package-qualification, pattern-matching, and @Class prototype-deduplication utilities.

All MATLAB symbol matching is strictly case-sensitive, while filesystem path identity
follows the host platform's canonical path semantics (`os.path.normcase(os.path.normpath(...))`).
"""

from __future__ import annotations

import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from solidlsp.ls_types import SymbolKind

if TYPE_CHECKING:
    from serena.symbol import LanguageServerSymbol

_PATH_SPLIT_RE = re.compile(r"[/\\]+")

# Symbol kinds that belong directly to a classdef via dot-qualification (pkg.Class.member).
_CLASS_MEMBER_KINDS: frozenset[SymbolKind] = frozenset(
    {
        SymbolKind.Method,
        SymbolKind.Constructor,
        SymbolKind.Property,
        SymbolKind.Field,
        SymbolKind.Event,
        SymbolKind.EnumMember,
        SymbolKind.Constant,
    }
)

# Symbol kinds that represent callable definitions (functions / methods / constructors).
_CALLABLE_KINDS: frozenset[SymbolKind] = frozenset(
    {
        SymbolKind.Function,
        SymbolKind.Method,
        SymbolKind.Constructor,
    }
)

# Symbol kinds that never receive a MATLAB qualified name.
_UNQUALIFIED_KINDS: frozenset[SymbolKind] = frozenset(
    {
        SymbolKind.File,
        SymbolKind.Package,
        SymbolKind.Namespace,
        SymbolKind.Module,
    }
)


def normalize_platform_path(path: str) -> str:
    """Return a platform-normalized canonical path string for identity comparisons.

    Normalizes path separators and collapses redundant segments on all platforms, and
    applies case-folding on Windows (`os.path.normcase`) while preserving case on POSIX.
    """
    normalized_seps = path.replace("\\", os.sep).replace("/", os.sep)
    return os.path.normcase(os.path.normpath(normalized_seps))


def is_matlab_file_path(relative_path: str | None) -> bool:
    """Return True if `relative_path` refers to a MATLAB `.m` source file.

    Aligns with Serena's MATLAB source matcher (`.m` case-sensitively on POSIX;
    case-insensitively on Windows where filesystem paths are case-insensitive).
    """
    if not relative_path:
        return False
    _, ext = os.path.splitext(relative_path)
    if ext == ".m":
        return True
    return os.name == "nt" and ext.lower() == ".m"


@dataclass(frozen=True)
class MatlabFileContext:
    """Namespace and `@Class` folder context derived from a MATLAB `.m` file's path."""

    package_parts: tuple[str, ...]
    """Contiguous `+pkg` package names above the file/class folder, outermost first."""
    class_folder: str | None
    """Class name if the file lives directly inside an `@ClassName` directory (or `@ClassName/private`)."""
    file_stem: str
    """File basename without the `.m` extension (case preserved)."""
    is_classdef_file: bool
    """True if the file is `@ClassName/ClassName.m` (exact case-sensitive match, not inside `private/`)."""
    is_private: bool
    """True if the file is inside a MATLAB `private/` folder (`private/`, `+pkg/private/`, `@Class/private/`, etc.)."""


def parse_matlab_file_context(relative_path: str) -> MatlabFileContext:
    """Parse MATLAB `+package`, `@Class`, and `private/` folder context from a relative file path."""
    parts = [p for p in _PATH_SPLIT_RE.split(relative_path) if p and p != "."]
    if not parts:
        return MatlabFileContext(
            package_parts=(),
            class_folder=None,
            file_stem="",
            is_classdef_file=False,
            is_private=False,
        )

    filename = parts[-1]
    file_stem, _ = os.path.splitext(filename)
    dir_parts = parts[:-1]

    is_private = False
    class_folder: str | None = None
    package_parts_rev: list[str] = []

    idx = len(dir_parts) - 1
    if idx >= 0 and dir_parts[idx] == "private":
        is_private = True
        idx -= 1

    if idx >= 0 and dir_parts[idx].startswith("@") and len(dir_parts[idx]) > 1:
        class_folder = dir_parts[idx][1:]
        idx -= 1

    while idx >= 0 and dir_parts[idx].startswith("+") and len(dir_parts[idx]) > 1:
        package_parts_rev.append(dir_parts[idx][1:])
        idx -= 1

    if idx >= 0 and dir_parts[idx] == "private":
        is_private = True

    package_parts = tuple(reversed(package_parts_rev))
    is_classdef_file = (not is_private) and class_folder is not None and file_stem == class_folder
    return MatlabFileContext(
        package_parts=package_parts,
        class_folder=class_folder,
        file_stem=file_stem,
        is_classdef_file=is_classdef_file,
        is_private=is_private,
    )


@dataclass(frozen=True)
class _QualifiedComponent:
    name: str
    overload_idx: int | None = None


@dataclass(frozen=True)
class MatlabQualifiedSegments:
    """Structured MATLAB symbol identity split into dot-accessible and slash-separated local parts.

    - `dot_components`: public/member MATLAB path segments separated by `.`, e.g.
      `("aa", "internal", "validate", "finiteRealScalar")` or `("pkg", "Widget", "get.Prop")`.
    - `slash_components`: file-local or nested function segments separated by `/`, e.g.
      `("buildResult",)` for `aa.scenario.compile/buildResult` or `("outer", "inner")`.
    """

    dot_components: tuple[_QualifiedComponent, ...]
    slash_components: tuple[_QualifiedComponent, ...]

    def to_qualified_name(self) -> str:
        dot_part = ".".join(c.name for c in self.dot_components)
        if not self.slash_components:
            return dot_part
        slash_part = "/".join(c.name for c in self.slash_components)
        return f"{dot_part}/{slash_part}"


def _extract_symbol_chain(symbol: LanguageServerSymbol) -> list[LanguageServerSymbol]:
    """Return `[top_level_symbol, ..., symbol]` within the containing file (stopping before `SymbolKind.File`)."""
    chain = [symbol]
    chain.extend(symbol.iter_ancestors(up_to_symbol_kind=SymbolKind.File))
    chain.reverse()
    return chain


def get_matlab_qualified_segments(symbol: LanguageServerSymbol) -> MatlabQualifiedSegments | None:
    """Compute structured `(dot_components, slash_components)` for a MATLAB symbol, or `None` if unqualified."""
    rel_path = symbol.relative_path
    if not is_matlab_file_path(rel_path):
        return None
    if symbol.symbol_kind in _UNQUALIFIED_KINDS:
        return None

    assert rel_path is not None
    ctx = parse_matlab_file_context(rel_path)
    if ctx.is_private:
        return None

    chain = _extract_symbol_chain(symbol)
    if not chain:
        return None

    top = chain[0]
    pkg_comps = tuple(_QualifiedComponent(p) for p in ctx.package_parts)

    # Case 1: Top-level symbol is a classdef (`SymbolKind.Class`)
    if top.symbol_kind == SymbolKind.Class:
        class_dot = pkg_comps + (_QualifiedComponent(top.name, top.overload_idx),)
        if len(chain) == 1:
            return MatlabQualifiedSegments(dot_components=class_dot, slash_components=())

        member = chain[1]
        if member.symbol_kind in _CLASS_MEMBER_KINDS:
            member_dot = class_dot + (_QualifiedComponent(member.name, member.overload_idx),)
            if len(chain) == 2:
                return MatlabQualifiedSegments(dot_components=member_dot, slash_components=())
            # Nested function(s) inside a class method
            nested_slash = tuple(_QualifiedComponent(c.name, c.overload_idx) for c in chain[2:])
            return MatlabQualifiedSegments(dot_components=member_dot, slash_components=nested_slash)

        # Fallback for any unexpected non-member child of a classdef
        nested_slash = tuple(_QualifiedComponent(c.name, c.overload_idx) for c in chain[1:])
        return MatlabQualifiedSegments(dot_components=class_dot, slash_components=nested_slash)

    # Case 2: External `@Class/method.m` file (not `Class.m` itself)
    if ctx.class_folder is not None and not ctx.is_classdef_file:
        class_dot = pkg_comps + (_QualifiedComponent(ctx.class_folder),)
        if top.symbol_kind in _CALLABLE_KINDS and top.name == ctx.file_stem:
            method_dot = class_dot + (_QualifiedComponent(top.name, top.overload_idx),)
            if len(chain) == 1:
                return MatlabQualifiedSegments(dot_components=method_dot, slash_components=())
            nested_slash = tuple(_QualifiedComponent(c.name, c.overload_idx) for c in chain[1:])
            return MatlabQualifiedSegments(dot_components=method_dot, slash_components=nested_slash)

        if top.symbol_kind in _CALLABLE_KINDS:
            # File-local helper function defined inside `@Class/method.m`
            method_dot = class_dot + (_QualifiedComponent(ctx.file_stem),)
            local_slash = tuple(_QualifiedComponent(c.name, c.overload_idx) for c in chain)
            return MatlabQualifiedSegments(dot_components=method_dot, slash_components=local_slash)

        return None

    # Case 3: Top-level callable (primary function or file-local helper outside classdef/primary)
    if top.symbol_kind in _CALLABLE_KINDS:
        has_namespace = bool(ctx.package_parts) or ctx.class_folder is not None

        if top.name == ctx.file_stem:
            # Primary public function matching the `.m` file stem
            if not has_namespace:
                # Root-level non-packaged function: no package/class qualification needed
                return None
            primary_dot = pkg_comps + (_QualifiedComponent(top.name, top.overload_idx),)
            if len(chain) == 1:
                return MatlabQualifiedSegments(dot_components=primary_dot, slash_components=())
            nested_slash = tuple(_QualifiedComponent(c.name, c.overload_idx) for c in chain[1:])
            return MatlabQualifiedSegments(dot_components=primary_dot, slash_components=nested_slash)

        # File-local helper function (in a packaged function file, packaged classdef file, or `@Class/Class.m`)
        if not has_namespace:
            return None
        owner_stem = ctx.class_folder if ctx.is_classdef_file and ctx.class_folder is not None else ctx.file_stem
        owner_dot = pkg_comps + (_QualifiedComponent(owner_stem),)
        local_slash = tuple(_QualifiedComponent(c.name, c.overload_idx) for c in chain)
        return MatlabQualifiedSegments(dot_components=owner_dot, slash_components=local_slash)

    # Plain script variables, top-level non-callables, etc.
    return None


def compute_matlab_qualified_name(symbol: LanguageServerSymbol) -> str | None:
    """Compute the idiomatic MATLAB qualified name for `symbol`, or `None` when none applies.

    Examples:
      - `+aa/+scenario/compile.m` (`compile`) -> `"aa.scenario.compile"`
      - `+aa/+scenario/compile.m` (`buildResult`) -> `"aa.scenario.compile/buildResult"`
      - `+aa/+internal/validate.m` (`validate/finiteRealScalar`) -> `"aa.internal.validate.finiteRealScalar"`
      - `+testutil/typedJsonCodec.m` (`typedJsonCodec/encode`) -> `"testutil.typedJsonCodec.encode"`
      - `+testutil/typedJsonCodec.m` (`encodeStruct` outside classdef) -> `"testutil.typedJsonCodec/encodeStruct"`
      - `+pkg/@Widget/helper.m` (`helper`) -> `"pkg.Widget.helper"`
      - `+pkg/@Widget/helper.m` (`localHelper`) -> `"pkg.Widget.helper/localHelper"`
      - `+pkg/@Widget/Widget.m` (`get.Prop`) -> `"pkg.Widget.get.Prop"`
      - `+pkg/private/secret.m` (`secret`) -> `None`

    """
    segments = get_matlab_qualified_segments(symbol)
    if segments is None:
        return None
    return segments.to_qualified_name()


def _parse_pattern_component(component_str: str) -> _QualifiedComponent:
    overload_idx: int | None = None
    if component_str.endswith("]") and "[" in component_str:
        bracket_idx = component_str.rfind("[")
        index_part = component_str[bracket_idx + 1 : -1]
        if index_part.isdigit():
            component_str = component_str[:bracket_idx]
            overload_idx = int(index_part)
    return _QualifiedComponent(name=component_str, overload_idx=overload_idx)


def _component_matches(pattern_comp: _QualifiedComponent, sym_comp: _QualifiedComponent, *, substring_matching: bool) -> bool:
    if substring_matching:
        if pattern_comp.name not in sym_comp.name:
            return False
    else:
        if pattern_comp.name != sym_comp.name:
            return False
    if pattern_comp.overload_idx is not None and pattern_comp.overload_idx != sym_comp.overload_idx:
        return False
    return True


def _dot_query_matches_dot_components(
    dot_query: _QualifiedComponent,
    dot_components: Sequence[_QualifiedComponent],
    *,
    is_absolute: bool,
    substring_matching: bool,
) -> bool:
    """Match a single (possibly dot-containing) query component against `dot_components`.

    Preserves opaque dotted symbol names such as `get.Prop`, `set.Prop`, and converter
    methods (`pkg.Type`) by matching joined suffixes of `dot_components` rather than
    naively splitting the query on `.`.
    """
    if not dot_components:
        return False

    last_comp = dot_components[-1]
    if dot_query.overload_idx is not None and dot_query.overload_idx != last_comp.overload_idx:
        return False

    query_str = dot_query.name
    if not query_str:
        return False

    start_indices = (0,) if is_absolute else range(len(dot_components))
    num_comps = len(dot_components)

    for start in start_indices:
        if not substring_matching:
            candidate = ".".join(c.name for c in dot_components[start:])
            if query_str == candidate:
                return True
        else:
            if start == num_comps - 1:
                if query_str in last_comp.name:
                    return True
            else:
                prefix = ".".join(c.name for c in dot_components[start : num_comps - 1]) + "."
                if query_str.startswith(prefix):
                    remainder = query_str[len(prefix) :]
                    if remainder and remainder in last_comp.name:
                        return True

    return False


def _match_parts_against_dot_components(
    parts: Sequence[_QualifiedComponent],
    dot_components: Sequence[_QualifiedComponent],
    *,
    is_absolute: bool,
    substring_matching: bool,
) -> bool:
    """Match one or more slash-separated query parts against `dot_components`.

    Allows dot-qualified prefixes combined with slash-separated suffixes, e.g.:
      - `["aa.internal.validate", "finiteRealScalar"]` against `("aa", "internal", "validate", "finiteRealScalar")`
      - `["Widget", "helper"]` against `("pkg", "Widget", "helper")`
      - `["aa", "scenario", "compile"]` against `("aa", "scenario", "compile")`
      - `["pkg.Widget.get.Prop"]` against `("pkg", "Widget", "get.Prop")`
    """
    if not parts or not dot_components:
        return False

    tail_count = len(parts) - 1
    if tail_count == 0:
        return _dot_query_matches_dot_components(
            parts[0],
            dot_components,
            is_absolute=is_absolute,
            substring_matching=substring_matching,
        )

    if len(dot_components) <= tail_count:
        return False

    prefix_dot = dot_components[: len(dot_components) - tail_count]
    tail_dot = dot_components[len(dot_components) - tail_count :]

    # Match the slash-separated tail components strictly (substring only on the very last component)
    for i, (pat_comp, sym_comp) in enumerate(zip(parts[1:], tail_dot, strict=True)):
        use_sub = substring_matching and (i == tail_count - 1)
        if not _component_matches(pat_comp, sym_comp, substring_matching=use_sub):
            return False

    # Match the leading part against the remaining prefix of `dot_components` (never substring)
    return _dot_query_matches_dot_components(
        parts[0],
        prefix_dot,
        is_absolute=is_absolute,
        substring_matching=False,
    )


class MatlabQualifiedPatternMatcher:
    """Matches MATLAB package-qualified, `@Class`-qualified, and mixed dot/slash symbol patterns.

    Complements Serena's file-internal `NamePathMatcher`:
      - Case-sensitive matching on all package, class, method, and function segments.
      - Respects the `/` boundary between dot-accessible public/member names and file-local/nested helpers:
        `aa.scenario.compile/buildResult` matches `buildResult`, whereas `aa.scenario.buildResult` does not;
        `testutil.typedJsonCodec.encode` matches the static class method, whereas `testutil.typedJsonCodec/encodeStruct`
        matches the file-local helper and `testutil.typedJsonCodec.encodeStruct` does not.
      - Preserves opaque dotted method names (`get.Prop`, `set.Prop`, dotted converter names).
      - Preserves overload indices (`[i]`) and final-segment-only `substring_matching`.
      - Never matches `private/` files via qualified names.
    """

    def __init__(self, name_path_pattern: str, substring_matching: bool = False) -> None:
        if not name_path_pattern:
            raise ValueError("name_path_pattern must not be empty")
        self._expr = name_path_pattern
        self._substring_matching = substring_matching
        self._is_absolute = name_path_pattern.startswith("/")
        stripped = name_path_pattern.lstrip("/").rstrip("/")
        self._parts: tuple[_QualifiedComponent, ...] = (
            tuple(_parse_pattern_component(seg) for seg in stripped.split("/")) if stripped else ()
        )

    def matches_ls_symbol(self, symbol: LanguageServerSymbol) -> bool:
        if not self._parts:
            return False

        segments = get_matlab_qualified_segments(symbol)
        if segments is None:
            return False

        if not segments.slash_components:
            return _match_parts_against_dot_components(
                self._parts,
                segments.dot_components,
                is_absolute=self._is_absolute,
                substring_matching=self._substring_matching,
            )

        # Symbol has file-local or nested slash components: pattern must cross the `/` boundary
        # (bare/file-internal patterns like `buildResult` or `outer/inner` are handled by NamePathMatcher).
        slash_len = len(segments.slash_components)
        if len(self._parts) <= slash_len:
            return False

        dot_query_parts = self._parts[:-slash_len]
        slash_query_parts = self._parts[-slash_len:]

        for i, (pat_comp, sym_comp) in enumerate(zip(slash_query_parts, segments.slash_components, strict=True)):
            use_sub = self._substring_matching and (i == slash_len - 1)
            if not _component_matches(pat_comp, sym_comp, substring_matching=use_sub):
                return False

        return _match_parts_against_dot_components(
            dot_query_parts,
            segments.dot_components,
            is_absolute=self._is_absolute,
            substring_matching=False,
        )


def is_concrete_at_class_method(symbol: LanguageServerSymbol) -> bool:
    """Return True if `symbol` is the primary concrete method defined in `@ClassName/method.m`."""
    rel_path = symbol.relative_path
    if not is_matlab_file_path(rel_path):
        return False
    assert rel_path is not None
    ctx = parse_matlab_file_context(rel_path)
    if ctx.is_private or ctx.class_folder is None or ctx.is_classdef_file:
        return False
    if symbol.symbol_kind not in _CALLABLE_KINDS:
        return False
    if symbol.name != ctx.file_stem:
        return False
    parent = symbol.get_parent()
    return parent is None or parent.symbol_kind == SymbolKind.File


def is_at_class_classdef_method(symbol: LanguageServerSymbol) -> bool:
    """Return True if `symbol` is a method declared inside `@ClassName/ClassName.m` under `classdef ClassName`."""
    rel_path = symbol.relative_path
    if not is_matlab_file_path(rel_path):
        return False
    assert rel_path is not None
    ctx = parse_matlab_file_context(rel_path)
    if ctx.is_private or ctx.class_folder is None or not ctx.is_classdef_file:
        return False
    if symbol.symbol_kind not in (SymbolKind.Method, SymbolKind.Constructor):
        return False
    parent = symbol.get_parent()
    return parent is not None and parent.symbol_kind == SymbolKind.Class and parent.name == ctx.class_folder


def _at_class_method_key(symbol: LanguageServerSymbol) -> tuple[str, str] | None:
    """Return `(normalized_at_class_dir, case_sensitive_method_name)` for `@Class` prototype deduplication."""
    rel_path = symbol.relative_path
    if not rel_path:
        return None
    at_class_dir = normalize_platform_path(os.path.dirname(rel_path))
    return (at_class_dir, symbol.name)


def is_matlab_at_class_classdef_symbol(symbol: LanguageServerSymbol) -> bool:
    """Return True if `symbol` is the top-level `classdef` in a MATLAB `@ClassName/ClassName.m` file."""
    rel_path = symbol.relative_path
    if symbol.symbol_kind != SymbolKind.Class or not is_matlab_file_path(rel_path):
        return False
    assert rel_path is not None
    ctx = parse_matlab_file_context(rel_path)
    return ctx.is_classdef_file and symbol.name == ctx.class_folder


def has_matlab_at_class_classdef_symbol(symbols: Sequence[LanguageServerSymbol]) -> bool:
    """Return True if any symbol in `symbols` is eligible for `@Class` sibling method projection."""
    return any(is_matlab_at_class_classdef_symbol(sym) for sym in symbols)


def deduplicate_matlab_at_class_prototypes(
    symbols: list[LanguageServerSymbol],
    *,
    within_relative_path: str | None,
    within_is_file: bool = False,
) -> list[LanguageServerSymbol]:
    """Prefer concrete `@Class/method.m` methods over prototype stubs in `@Class/Class.m`.

    - Only deduplicates pairs in the exact same `@Class` directory with the exact same
      case-sensitive method name.
    - Disabled when `within_is_file` is True (e.g., explicitly scoped to `@Class/Class.m`),
      retaining the prototype stub in `Class.m`.
    """
    if within_is_file or len(symbols) < 2:
        return symbols

    concrete_keys: set[tuple[str, str]] = set()
    for sym in symbols:
        if is_concrete_at_class_method(sym):
            key = _at_class_method_key(sym)
            if key is not None:
                concrete_keys.add(key)

    if not concrete_keys:
        return symbols

    deduplicated: list[LanguageServerSymbol] = []
    for sym in symbols:
        if is_at_class_classdef_method(sym):
            key = _at_class_method_key(sym)
            if key is not None and key in concrete_keys:
                continue
        deduplicated.append(sym)
    return deduplicated
