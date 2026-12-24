# SPDX-License-Identifier: GPL-3.0-or-later

import json
import os
import re
import shlex
import subprocess
from abc import ABC, abstractmethod
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Literal
from urllib.parse import urlparse

from sensai.util import logging

from solidlsp.ls_types import SymbolKind

if TYPE_CHECKING:
    from serena.project import Project
    from serena.symbol import LanguageServerSymbol, LanguageServerSymbolRetriever
    from solidlsp.ls import SolidLanguageServer
    from solidlsp.lsp_protocol_handler import lsp_types

log = logging.getLogger(__name__)

TestKind = Literal["unittest_method", "unittest_class", "function_test", "test_file"]
TestImpactStatus = Literal["complete", "partial", "unsupported"]
TestImpactGapKind = Literal[
    "best_effort_backend",
    "untraceable_git_change",
    "partial_references",
    "partial_implementations",
    "unsupported_symbol",
    "max_depth_reached",
    "max_nodes_reached",
    "no_symbols_in_file",
    "unresolved_seed",
]

_SEEDABLE_SYMBOL_KINDS: frozenset[SymbolKind] = frozenset(
    {
        SymbolKind.Class,
        SymbolKind.Interface,
        SymbolKind.Struct,
        SymbolKind.Enum,
        SymbolKind.EnumMember,
        SymbolKind.Function,
        SymbolKind.Method,
        SymbolKind.Constructor,
        SymbolKind.Property,
        SymbolKind.Field,
        SymbolKind.Constant,
        SymbolKind.Variable,
    }
)
_DESCENDABLE_CONTAINER_KINDS: frozenset[SymbolKind] = frozenset(
    {
        SymbolKind.Class,
        SymbolKind.Interface,
        SymbolKind.Struct,
        SymbolKind.Module,
        SymbolKind.Namespace,
        SymbolKind.Package,
        SymbolKind.Enum,
    }
)
_EXPANDABLE_SUBTYPE_KINDS: frozenset[SymbolKind] = frozenset(
    {
        SymbolKind.Class,
        SymbolKind.Interface,
        SymbolKind.Method,
    }
)
_CALL_HIERARCHY_KINDS: frozenset[SymbolKind] = frozenset(
    {
        SymbolKind.Function,
        SymbolKind.Method,
        SymbolKind.Constructor,
    }
)

_MATLAB_CLASSDEF_MEMBER_BLOCKS = frozenset({"methods", "properties", "events", "enumeration"})
_MATLAB_ALWAYS_BLOCK_OPENERS = frozenset({"classdef", "function", "arguments", "if", "for", "parfor", "while", "switch", "try", "spmd"})
_MATLAB_FUNCTIONTESTS_RE = re.compile(r"\bfunctiontests\s*\(")
_MATLAB_FUNCTIONTESTS_HOOKS = frozenset({"setuponce", "teardownonce", "setup", "teardown"})
_MATLAB_TEST_NAME_RE = re.compile(r"^(?:test[A-Za-z0-9_]*|[A-Za-z0-9_]*Test)$", re.IGNORECASE)
_MATLAB_TESTCASE_SUPER_RE = re.compile(r"(?:^|\.)TestCase$", re.IGNORECASE)
_MATLAB_SETUP_TEARDOWN_ATTRS = frozenset(
    {
        "testmethodsetup",
        "testclasssetup",
        "testmethodteardown",
        "testclassteardown",
    }
)
_MATLAB_PARAM_PROP_ATTRS = frozenset(
    {
        "testparameter",
        "classsetupparameter",
        "methodsetupparameter",
    }
)
_UNSAFE_BATCH_CHARS_RE = re.compile(r'["$`\r\n\x00]')
_PYTHON_LIFECYCLE_HOOKS = frozenset(
    {
        "setUp",
        "tearDown",
        "setUpClass",
        "tearDownClass",
        "setUpModule",
        "tearDownModule",
        "setup_method",
        "teardown_method",
        "setup_class",
        "teardown_class",
        "setup_function",
        "teardown_function",
        "setup_module",
        "teardown_module",
    }
)
_OVERLOAD_SUFFIX_RE = re.compile(r"\[\d+\]$")


def _to_posix_rel_path(relative_path: str) -> str:
    """Normalize path separators to ``/`` and strip only leading ``./`` prefixes without corrupting dot-paths."""
    p = relative_path.replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p


def _symbol_label(relative_path: str, name_path: str) -> str:
    return f"{_to_posix_rel_path(relative_path)}::{name_path}"


def _read_text_cached(project_root: str, relative_path: str, cache: dict[str, str], encoding: str = "utf-8") -> str:
    key = _to_posix_rel_path(relative_path)
    if key not in cache:
        abs_path = os.path.join(project_root, relative_path)
        try:
            with open(abs_path, encoding=encoding, errors="replace") as f:
                cache[key] = f.read()
        except OSError:
            cache[key] = ""
    return cache[key]


def _quote_cli_arg(value: str) -> str:
    if os.name == "nt":
        if not value or any(ch in value for ch in ' \t"&|<>^()%!'):
            escaped = value.replace('"', '\\"')
            return f'"{escaped}"'
        return value
    return shlex.quote(value)


@dataclass(frozen=True, kw_only=True)
class TestClassification:
    """Result of classifying a symbol or file as a test target."""

    __test__ = False
    kind: TestKind
    test_symbol: str | None


@dataclass(frozen=True, kw_only=True)
class ImpactedTestTarget:
    """One statically impacted test target discovered by reverse traversal."""

    relative_path: str
    test_symbol: str | None
    test_kind: TestKind
    distance: int
    call_chain: tuple[str, ...]


@dataclass(frozen=True, kw_only=True)
class TestImpactGap:
    """An epistemic completeness gap encountered during reverse test-impact traversal."""

    __test__ = False
    kind: TestImpactGapKind
    symbol: str
    relative_path: str
    reason: str


@dataclass(frozen=True, kw_only=True)
class ImpactedTestsResult:
    """Tri-state static test-impact analysis result (picklable across REPL/project-server boundaries)."""

    status: TestImpactStatus
    seed_symbols: tuple[str, ...]
    impacted_tests: tuple[ImpactedTestTarget, ...]
    frontier_gaps: tuple[TestImpactGap, ...]
    visited_symbol_count: int
    suggested_command: str | None
    unsupported_reason: str | None = None


class TestClassifier(ABC):
    """Language-specific strategy for identifying test targets and formatting isolated test commands."""

    __test__ = False

    @abstractmethod
    def supports_path(self, relative_path: str) -> bool:
        """Return True if this classifier applies to ``relative_path``."""

    @abstractmethod
    def classify_symbol(
        self,
        symbol: "LanguageServerSymbol",
        relative_path: str,
        project_root: str,
        retriever: "LanguageServerSymbolRetriever",
        file_cache: dict[str, str],
        encoding: str = "utf-8",
    ) -> TestClassification | None:
        """Classify ``symbol`` as a test target, or return None if it is not a test entry point."""

    @abstractmethod
    def classify_file(
        self,
        relative_path: str,
        project_root: str,
        file_cache: dict[str, str],
        encoding: str = "utf-8",
    ) -> TestClassification | None:
        """Classify a file/module/script-level reference or seed as a test target."""

    @abstractmethod
    def format_suggested_command(self, targets: Sequence[ImpactedTestTarget], project_root: str) -> str | None:
        """Format a process-isolated CLI command to run ``targets``, or None if none applies."""


class _MatlabScanner:
    """
    Quote-, comment-, continuation-, and parenthesis-aware MATLAB block scanner.

    Handles nested ``%{ ... %}`` block comments, ``...`` continuation comments, single/double quotes
    with ``''`` / ``""`` escapes vs transpose ``'``, balanced attribute parentheses ``(...)``,
    case-sensitive block keywords including ``arguments``, and classdef-level-only member blocks
    (``methods``, ``properties``, ``events``, ``enumeration``).
    """

    @staticmethod
    def strip_comments_and_strings(text: str, *, preserve_strings: bool = False) -> list[tuple[str, bool]]:
        """
        Return per-line ``(code_text, continues_to_next)`` pairs, preserving line indices.

        Comments (``%``, nested ``%{ ... %}``, and trailing ``...`` comments) are removed.
        When ``preserve_strings`` is False, string literal interiors are replaced with spaces so
        keywords like ``end`` inside ``TestTags = {'front end'}`` never confuse block tracking.
        """
        raw_lines = text.splitlines()
        out: list[tuple[str, bool]] = []
        block_comment_depth = 0

        for line in raw_lines:
            stripped = line.strip()
            if stripped == "%{":
                block_comment_depth += 1
                out.append(("", False))
                continue
            if block_comment_depth > 0:
                if stripped == "%}":
                    block_comment_depth -= 1
                out.append(("", False))
                continue

            buf: list[str] = []
            i = 0
            n = len(line)
            in_sq = False
            in_dq = False
            continues = False
            while i < n:
                ch = line[i]
                if in_sq:
                    if ch == "'":
                        if i + 1 < n and line[i + 1] == "'":
                            buf.append("''" if preserve_strings else "  ")
                            i += 2
                            continue
                        in_sq = False
                        buf.append("'")
                    else:
                        buf.append(ch if preserve_strings else " ")
                    i += 1
                    continue
                if in_dq:
                    if ch == '"':
                        if i + 1 < n and line[i + 1] == '"':
                            buf.append('""' if preserve_strings else "  ")
                            i += 2
                            continue
                        in_dq = False
                        buf.append('"')
                    else:
                        buf.append(ch if preserve_strings else " ")
                    i += 1
                    continue

                if ch == "%":
                    break
                if ch == "." and line[i : i + 3] == "...":
                    continues = True
                    break
                if ch == "'":
                    # Transpose follows identifier/digit/closing delimiter/quote; otherwise opens char vector
                    prev = line[i - 1] if i > 0 else ""
                    if prev.isalnum() or prev in "_)]}.'":
                        buf.append(ch)
                    else:
                        in_sq = True
                        buf.append("'")
                    i += 1
                    continue
                if ch == '"':
                    in_dq = True
                    buf.append('"')
                    i += 1
                    continue
                buf.append(ch)
                i += 1
            out.append(("".join(buf), continues))
        return out

    @classmethod
    def logical_statements(cls, text: str, *, preserve_strings: bool = False) -> list[tuple[int, int, str]]:
        """Join ``...``-continued lines into ``(start_line, end_line, text)`` tuples."""
        stripped_lines = cls.strip_comments_and_strings(text, preserve_strings=preserve_strings)
        result: list[tuple[int, int, str]] = []
        idx = 0
        total = len(stripped_lines)
        while idx < total:
            start = idx
            acc, cont = stripped_lines[idx]
            parts = [acc]
            while cont and idx + 1 < total:
                idx += 1
                nxt, cont = stripped_lines[idx]
                parts.append(nxt)
            result.append((start, idx, " ".join(parts)))
            idx += 1
        return result

    @staticmethod
    def _extract_balanced_parens(text: str, open_idx: int) -> tuple[str, int] | None:
        if open_idx >= len(text) or text[open_idx] != "(":
            return None
        depth = 0
        in_sq = False
        in_dq = False
        i = open_idx
        while i < len(text):
            ch = text[i]
            if in_sq:
                if ch == "'":
                    if i + 1 < len(text) and text[i + 1] == "'":
                        i += 2
                        continue
                    in_sq = False
            elif in_dq:
                if ch == '"':
                    if i + 1 < len(text) and text[i + 1] == '"':
                        i += 2
                        continue
                    in_dq = False
            else:
                if ch == "'":
                    prev = text[i - 1] if i > 0 else ""
                    if not (prev.isalnum() or prev in "_)]}.'"):
                        in_sq = True
                elif ch == '"':
                    in_dq = True
                elif ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        return text[open_idx + 1 : i], i + 1
            i += 1
        return None

    @staticmethod
    def _split_top_level_commas(text: str) -> list[str]:
        parts: list[str] = []
        cur: list[str] = []
        depth = 0
        in_sq = False
        in_dq = False
        i = 0
        while i < len(text):
            ch = text[i]
            if in_sq:
                cur.append(ch)
                if ch == "'":
                    if i + 1 < len(text) and text[i + 1] == "'":
                        cur.append("'")
                        i += 2
                        continue
                    in_sq = False
            elif in_dq:
                cur.append(ch)
                if ch == '"':
                    if i + 1 < len(text) and text[i + 1] == '"':
                        cur.append('"')
                        i += 2
                        continue
                    in_dq = False
            else:
                if ch == "'":
                    prev = text[i - 1] if i > 0 else ""
                    if not (prev.isalnum() or prev in "_)]}.'"):
                        in_sq = True
                    cur.append(ch)
                elif ch == '"':
                    in_dq = True
                    cur.append(ch)
                elif ch in "([{":
                    depth += 1
                    cur.append(ch)
                elif ch in ")]}":
                    depth = max(0, depth - 1)
                    cur.append(ch)
                elif ch == "," and depth == 0:
                    parts.append("".join(cur).strip())
                    cur = []
                else:
                    cur.append(ch)
            i += 1
        tail = "".join(cur).strip()
        if tail:
            parts.append(tail)
        return parts

    @classmethod
    def extract_classdef_header(cls, text: str) -> tuple[str | None, list[str]]:
        for _start, _end, stmt in cls.logical_statements(text, preserve_strings=True):
            s = stmt.strip()
            if not s:
                continue
            m = re.match(r"^classdef\b", s)
            if not m:
                # First non-empty code statement wasn't classdef -> not a classdef file
                return None, []
            pos = m.end()
            while pos < len(s) and s[pos].isspace():
                pos += 1
            if pos < len(s) and s[pos] == "(":
                bal = cls._extract_balanced_parens(s, pos)
                if bal is None:
                    return None, []
                _attrs, pos = bal
            rest = s[pos:].strip()
            name_m = re.match(r"^([A-Za-z]\w*)", rest)
            if not name_m:
                return None, []
            class_name = name_m.group(1)
            after_name = rest[name_m.end() :].strip()
            if not after_name.startswith("<"):
                return class_name, []
            # Strip trailing `;` or `,` or subsequent statements after `< supers`
            supers_raw = re.split(r"[;,\r\n]", after_name[1:], maxsplit=1)[0]
            supers = [part.strip() for part in supers_raw.split("&") if part.strip()]
            return class_name, supers
        return None, []

    @classmethod
    def is_abstract_classdef(cls, text: str) -> bool:
        """Return True if ``text`` declares ``classdef (Abstract)`` (and not ``Abstract = false``)."""
        for _start, _end, stmt in cls.logical_statements(text, preserve_strings=True):
            s = stmt.strip()
            if not s:
                continue
            m = re.match(r"^classdef\b", s)
            if not m:
                return False
            pos = m.end()
            while pos < len(s) and s[pos].isspace():
                pos += 1
            if pos >= len(s) or s[pos] != "(":
                return False
            bal = cls._extract_balanced_parens(s, pos)
            if bal is None:
                return False
            attrs, _next = bal
            for part in cls._split_top_level_commas(attrs):
                if "=" in part:
                    key, val = part.split("=", 1)
                    if key.strip().lower() == "abstract":
                        return val.strip().lower() in ("true", "1")
                elif part.strip().lower() == "abstract":
                    return True
            return False
        return False

    @classmethod
    def is_script_file(cls, text: str) -> bool:
        """Return True if the first executable statement in ``text`` is neither ``function`` nor ``classdef``."""
        for _start, _end, stmt in cls.logical_statements(text, preserve_strings=False):
            s = stmt.strip()
            if not s:
                continue
            return not bool(re.match(r"^(?:function|classdef)\b", s))
        return False

    @classmethod
    def enclosing_class_member_block(
        cls,
        text: str,
        target_line: int,
    ) -> tuple[Literal["methods", "properties", "events", "enumeration"] | None, str]:
        """
        Return ``(block_kind, raw_attrs)`` for the classdef-level member block enclosing 0-based ``target_line``.
        """
        raw_stmts = cls.logical_statements(text, preserve_strings=True)
        masked_stmts = cls.logical_statements(text, preserve_strings=False)
        stack: list[tuple[str, str]] = []  # (block_kind, raw_attrs)

        for (start_ln, end_ln, masked), (_rs, _re, raw) in zip(masked_stmts, raw_stmts, strict=True):
            if start_ln <= target_line <= end_ln:
                break
            if start_ln > target_line:
                break
            cls._advance_stack_for_statement(stack, masked, raw)

        for block_kind, raw_attrs in reversed(stack):
            if block_kind in _MATLAB_CLASSDEF_MEMBER_BLOCKS:
                return block_kind, raw_attrs  # type: ignore[return-value]
        return None, ""

    @classmethod
    def find_prototype_methods_block(
        cls,
        classdef_text: str,
        method_name: str,
    ) -> tuple[Literal["methods"] | None, str]:
        """Locate the ``methods (...)`` block declaring external method prototype ``method_name`` in ``Class.m``."""
        raw_stmts = cls.logical_statements(classdef_text, preserve_strings=True)
        masked_stmts = cls.logical_statements(classdef_text, preserve_strings=False)
        stack: list[tuple[str, str]] = []
        proto_re = re.compile(rf"(?:^|[=\s,\]])(?:{re.escape(method_name)})\s*(?:\(|$|;|,)")

        for (_s, _e, masked), (_rs, _re, raw) in zip(masked_stmts, raw_stmts, strict=True):
            if stack and stack[-1][0] == "methods":
                trimmed = masked.strip()
                if trimmed and not trimmed.startswith(("function ", "end")) and proto_re.search(trimmed):
                    return "methods", stack[-1][1]
            cls._advance_stack_for_statement(stack, masked, raw)
        return None, ""

    @classmethod
    def _advance_stack_for_statement(cls, stack: list[tuple[str, str]], masked: str, raw: str) -> None:
        # Walk top-level tokens outside `(...)`, `[...]`, `{...}` so `x(1:end)` never pops a block
        paren_depth = 0
        bracket_depth = 0
        brace_depth = 0
        at_stmt_start = True
        i = 0
        n = len(masked)
        while i < n:
            ch = masked[i]
            if ch == "(":
                paren_depth += 1
                at_stmt_start = False
                i += 1
                continue
            if ch == ")":
                paren_depth = max(0, paren_depth - 1)
                at_stmt_start = False
                i += 1
                continue
            if ch == "[":
                bracket_depth += 1
                at_stmt_start = False
                i += 1
                continue
            if ch == "]":
                bracket_depth = max(0, bracket_depth - 1)
                at_stmt_start = False
                i += 1
                continue
            if ch == "{":
                brace_depth += 1
                at_stmt_start = False
                i += 1
                continue
            if ch == "}":
                brace_depth = max(0, brace_depth - 1)
                at_stmt_start = False
                i += 1
                continue

            if paren_depth > 0 or bracket_depth > 0 or brace_depth > 0:
                i += 1
                continue

            if ch in ";,":
                at_stmt_start = True
                i += 1
                continue
            if ch.isspace():
                i += 1
                continue

            if ch.isalpha() or ch == "_":
                j = i + 1
                while j < n and (masked[j].isalnum() or masked[j] == "_"):
                    j += 1
                word = masked[i:j]
                if at_stmt_start:
                    if word == "end":
                        if stack:
                            stack.pop()
                    elif word in _MATLAB_ALWAYS_BLOCK_OPENERS:
                        stack.append((word, ""))
                    elif word in _MATLAB_CLASSDEF_MEMBER_BLOCKS and stack and stack[-1][0] == "classdef":
                        # Only open classdef member block if directly inside classdef (never `methods(obj)` inside a method!)
                        attrs = ""
                        k = j
                        while k < n and raw[k].isspace():
                            k += 1
                        if k < n and raw[k] == "(":
                            bal = cls._extract_balanced_parens(raw, k)
                            if bal is not None:
                                attrs, next_pos = bal
                                j = next_pos
                        stack.append((word, attrs))
                    at_stmt_start = False
                else:
                    # Inline `end` after statement without `;` or `,` (rare, e.g. `if x y = 1 end` or `else y = 2 end`)
                    if word == "end":
                        if stack:
                            stack.pop()
                i = j
                continue

            at_stmt_start = False
            i += 1


class MatlabTestClassifier(TestClassifier):
    """Detects ``matlab.unittest.TestCase`` classes/methods/parameters and ``functiontests`` files."""

    def __init__(self) -> None:
        self._testcase_cache: dict[str, bool] = {}

    def supports_path(self, relative_path: str) -> bool:
        lower = _to_posix_rel_path(relative_path).lower()
        return lower.endswith((".m", ".mlx"))

    @classmethod
    def _resolve_classdef_rel_path(cls, relative_path: str, project_root: str) -> str:
        posix = _to_posix_rel_path(relative_path)
        p = PurePosixPath(posix)
        if p.parent.name.startswith("@"):
            class_name = p.parent.name[1:]
            candidate = str(p.parent / f"{class_name}.m")
            if os.path.isfile(os.path.join(project_root, candidate)):
                return candidate
        return posix

    def _is_testcase_class_file(
        self,
        relative_path: str,
        project_root: str,
        retriever: "LanguageServerSymbolRetriever",
        file_cache: dict[str, str],
        encoding: str = "utf-8",
        class_symbol: "LanguageServerSymbol | None" = None,
        _visiting: frozenset[str] = frozenset(),
    ) -> bool:
        classdef_rel = self._resolve_classdef_rel_path(relative_path, project_root)
        if classdef_rel in self._testcase_cache:
            return self._testcase_cache[classdef_rel]
        if classdef_rel in _visiting:
            return False

        text = _read_text_cached(project_root, classdef_rel, file_cache, encoding)
        class_name, supers = _MatlabScanner.extract_classdef_header(text)
        if class_name is None:
            self._testcase_cache[classdef_rel] = False
            return False

        for sup in supers:
            if _MATLAB_TESTCASE_SUPER_RE.search(sup):
                self._testcase_cache[classdef_rel] = True
                return True

        next_visiting = _visiting | {classdef_rel}
        target_sym = class_symbol
        if target_sym is None or target_sym.symbol_kind != SymbolKind.Class:
            try:
                found = retriever.find(class_name, substring_matching=False, within_relative_path=classdef_rel)
                target_sym = next((s for s in found if s.symbol_kind == SymbolKind.Class), None)
            except Exception:
                target_sym = None

        if target_sym is not None and target_sym.location.has_position_in_file():
            try:
                supertypes = retriever.find_supertype_symbols_by_location(target_sym.location)
            except Exception:
                supertypes = []
            for st in supertypes:
                st_name = st.qualified_name or st.name
                if _MATLAB_TESTCASE_SUPER_RE.search(st_name):
                    self._testcase_cache[classdef_rel] = True
                    return True
                if st.relative_path and self._is_testcase_class_file(
                    st.relative_path,
                    project_root,
                    retriever,
                    file_cache,
                    encoding=encoding,
                    class_symbol=st,
                    _visiting=next_visiting,
                ):
                    self._testcase_cache[classdef_rel] = True
                    return True

        self._testcase_cache[classdef_rel] = False
        return False

    @staticmethod
    def _classify_methods_attrs(raw_attrs: str) -> Literal["test", "setup_teardown", "other"]:
        if not raw_attrs.strip():
            return "other"
        has_test = False
        has_setup_teardown = False
        for token in _MatlabScanner._split_top_level_commas(raw_attrs):
            if not token:
                continue
            if "=" in token:
                key, val = [p.strip() for p in token.split("=", 1)]
                key_l = key.lower()
                val_l = val.lower()
                is_true = val_l in {"true", "1"}
                if key_l == "test" and is_true:
                    has_test = True
                elif key_l in _MATLAB_SETUP_TEARDOWN_ATTRS and is_true:
                    has_setup_teardown = True
            else:
                key_l = token.lower()
                if key_l == "test":
                    has_test = True
                elif key_l in _MATLAB_SETUP_TEARDOWN_ATTRS:
                    has_setup_teardown = True
        if has_setup_teardown:
            return "setup_teardown"
        if has_test:
            return "test"
        return "other"

    @staticmethod
    def _is_test_parameter_properties_attrs(raw_attrs: str) -> bool:
        if not raw_attrs.strip():
            return False
        for token in _MatlabScanner._split_top_level_commas(raw_attrs):
            if not token:
                continue
            if "=" in token:
                key, val = [p.strip() for p in token.split("=", 1)]
                if key.lower() in _MATLAB_PARAM_PROP_ATTRS and val.lower() in {"true", "1"}:
                    return True
            elif token.lower() in _MATLAB_PARAM_PROP_ATTRS:
                return True
        return False

    @classmethod
    def _is_functiontests_file(cls, text: str) -> bool:
        code = "\n".join(line for line, _cont in _MatlabScanner.strip_comments_and_strings(text, preserve_strings=False))
        return _MATLAB_FUNCTIONTESTS_RE.search(code) is not None

    @staticmethod
    def _is_test_named_script(relative_path: str) -> bool:
        stem = PurePosixPath(_to_posix_rel_path(relative_path)).stem
        return bool(stem.startswith(("Test", "test_")) or stem.endswith(("Test", "Tests", "_test")) or stem.lower().endswith("tests"))

    def classify_symbol(
        self,
        symbol: "LanguageServerSymbol",
        relative_path: str,
        project_root: str,
        retriever: "LanguageServerSymbolRetriever",
        file_cache: dict[str, str],
        encoding: str = "utf-8",
    ) -> TestClassification | None:
        posix_rel = _to_posix_rel_path(relative_path)
        name_path = symbol.get_name_path()
        parts = [p for p in name_path.split("/") if p]

        if symbol.symbol_kind == SymbolKind.Class:
            if self._is_testcase_class_file(posix_rel, project_root, retriever, file_cache, encoding=encoding, class_symbol=symbol):
                return TestClassification(kind="unittest_class", test_symbol=name_path)
            return None

        if symbol.symbol_kind == SymbolKind.Constructor:
            if self._is_testcase_class_file(posix_rel, project_root, retriever, file_cache, encoding=encoding):
                classdef_rel = self._resolve_classdef_rel_path(posix_rel, project_root)
                class_text = _read_text_cached(project_root, classdef_rel, file_cache, encoding)
                class_name = parts[0] if len(parts) >= 2 else (_MatlabScanner.extract_classdef_header(class_text)[0] or parts[0])
                return TestClassification(kind="unittest_class", test_symbol=class_name)
            return None

        if symbol.symbol_kind == SymbolKind.Property:
            if self._is_testcase_class_file(posix_rel, project_root, retriever, file_cache, encoding=encoding):
                classdef_rel = self._resolve_classdef_rel_path(posix_rel, project_root)
                class_text = _read_text_cached(project_root, classdef_rel, file_cache, encoding)
                class_name = parts[0] if len(parts) >= 2 else (_MatlabScanner.extract_classdef_header(class_text)[0] or parts[0])
                if classdef_rel == posix_rel and symbol.location.line is not None:
                    blk_kind, attrs = _MatlabScanner.enclosing_class_member_block(class_text, symbol.location.line)
                    if blk_kind == "properties" and self._is_test_parameter_properties_attrs(attrs):
                        return TestClassification(kind="unittest_class", test_symbol=class_name)
            return None

        if symbol.symbol_kind in (SymbolKind.Method, SymbolKind.Function):
            if self._is_testcase_class_file(posix_rel, project_root, retriever, file_cache, encoding=encoding):
                classdef_rel = self._resolve_classdef_rel_path(posix_rel, project_root)
                class_text = _read_text_cached(project_root, classdef_rel, file_cache, encoding)
                class_name = parts[0] if len(parts) >= 2 else (_MatlabScanner.extract_classdef_header(class_text)[0] or parts[0])
                if classdef_rel == posix_rel and symbol.location.line is not None:
                    blk_kind, attrs = _MatlabScanner.enclosing_class_member_block(class_text, symbol.location.line)
                    if blk_kind == "methods":
                        attr_kind = self._classify_methods_attrs(attrs)
                        if attr_kind == "test":
                            # Normalize nested function inside a (Test) method to the enclosing test method name
                            direct_method = f"{parts[0]}/{parts[1]}" if len(parts) >= 2 else name_path
                            return TestClassification(kind="unittest_method", test_symbol=direct_method)
                        if attr_kind == "setup_teardown":
                            return TestClassification(kind="unittest_class", test_symbol=class_name)
                    return None
                # External @Class/method.m: inspect prototype declaration in @Class/Class.m
                proto_blk, proto_attrs = _MatlabScanner.find_prototype_methods_block(class_text, symbol.name)
                if proto_blk == "methods":
                    attr_kind = self._classify_methods_attrs(proto_attrs)
                    if attr_kind == "test":
                        return TestClassification(kind="unittest_method", test_symbol=f"{class_name}/{symbol.name}")
                    if attr_kind == "setup_teardown":
                        return TestClassification(kind="unittest_class", test_symbol=class_name)
                return None

            text = _read_text_cached(project_root, posix_rel, file_cache, encoding)
            if self._is_functiontests_file(text):
                if len(parts) == 1 or _MATLAB_TEST_NAME_RE.match(symbol.name) or symbol.name.lower() in _MATLAB_FUNCTIONTESTS_HOOKS:
                    return TestClassification(kind="function_test", test_symbol=name_path)
                return None
            return None

        if symbol.symbol_kind in (SymbolKind.File, SymbolKind.Module):
            return self.classify_file(posix_rel, project_root, file_cache, encoding=encoding)
        return None

    def classify_file(
        self,
        relative_path: str,
        project_root: str,
        file_cache: dict[str, str],
        encoding: str = "utf-8",
    ) -> TestClassification | None:
        posix_rel = _to_posix_rel_path(relative_path)
        text = _read_text_cached(project_root, posix_rel, file_cache, encoding)
        class_name, supers = _MatlabScanner.extract_classdef_header(text)
        if class_name is not None and any(_MATLAB_TESTCASE_SUPER_RE.search(s) for s in supers):
            return TestClassification(kind="unittest_class", test_symbol=class_name)
        if self._is_functiontests_file(text):
            return TestClassification(kind="function_test", test_symbol=None)
        if _MatlabScanner.is_script_file(text) and self._is_test_named_script(posix_rel):
            return TestClassification(kind="test_file", test_symbol=None)
        return None

    @staticmethod
    def _matlab_quote(value: str) -> str | None:
        if _UNSAFE_BATCH_CHARS_RE.search(value):
            return None
        return "'" + value.replace("'", "''") + "'"

    def format_suggested_command(self, targets: Sequence[ImpactedTestTarget], project_root: str) -> str | None:
        if not targets:
            return None
        per_file_whole: dict[str, bool] = {}
        per_file_procs: dict[str, list[str]] = {}
        file_order: list[str] = []
        abstract_cache: dict[str, bool] = {}

        for target in targets:
            rel = self._resolve_classdef_rel_path(target.relative_path, project_root)
            if rel not in abstract_cache:
                abs_path = os.path.join(project_root, rel)
                if os.path.isfile(abs_path):
                    try:
                        with open(abs_path, encoding="utf-8", errors="replace") as f:
                            abstract_cache[rel] = _MatlabScanner.is_abstract_classdef(f.read())
                    except OSError:
                        abstract_cache[rel] = False
                else:
                    abstract_cache[rel] = False
            if abstract_cache[rel]:
                # Skip Abstract TestCase base classes (cannot be instantiated directly by runtests)
                continue
            if rel not in per_file_whole:
                per_file_whole[rel] = False
                per_file_procs[rel] = []
                file_order.append(rel)
            if target.test_kind == "unittest_method" and target.test_symbol:
                proc = target.test_symbol.split("/")[-1]
                if proc not in per_file_procs[rel]:
                    per_file_procs[rel].append(proc)
            else:
                per_file_whole[rel] = True

        if not file_order:
            return None

        # Single file case
        if len(file_order) == 1:
            f0 = file_order[0]
            q_file = self._matlab_quote(f0)
            if q_file is None:
                return None
            if not per_file_whole[f0] and per_file_procs[f0]:
                q_procs = [self._matlab_quote(p) for p in per_file_procs[f0]]
                if any(p is None for p in q_procs):
                    return None
                proc_list = [p for p in q_procs if p is not None]
                proc_expr = proc_list[0] if len(proc_list) == 1 else "{" + ", ".join(proc_list) + "}"
                return f"matlab -batch \"assertSuccess(runtests({q_file}, 'ProcedureName', {proc_expr}))\""
            return f'matlab -batch "assertSuccess(runtests({q_file}))"'

        # Multiple files: all whole-file/whole-class -> simple runtests({...})
        if all(per_file_whole[f] or not per_file_procs[f] for f in file_order):
            q_files = [self._matlab_quote(f) for f in file_order]
            if any(q is None for q in q_files):
                return None
            files_expr = "{" + ", ".join(q for q in q_files if q is not None) + "}"
            return f'matlab -batch "assertSuccess(runtests({files_expr}))"'

        # Multiple files with isolated procedures -> exact per-file TestSuite.fromFile array (no ProcedureName cross-product!)
        suite_parts: list[str] = []
        for f in file_order:
            q_file = self._matlab_quote(f)
            if q_file is None:
                return None
            if per_file_whole[f] or not per_file_procs[f]:
                suite_parts.append(f"matlab.unittest.TestSuite.fromFile({q_file})")
            else:
                q_procs = [self._matlab_quote(p) for p in per_file_procs[f]]
                if any(p is None for p in q_procs):
                    return None
                proc_list = [p for p in q_procs if p is not None]
                proc_expr = proc_list[0] if len(proc_list) == 1 else "{" + ", ".join(proc_list) + "}"
                suite_parts.append(f"matlab.unittest.TestSuite.fromFile({q_file}, 'ProcedureName', {proc_expr})")
        return f'matlab -batch "assertSuccess(runtests([{", ".join(suite_parts)}]))"'


class PythonTestClassifier(TestClassifier):
    """Detects pytest/unittest test files, classes, lifecycle hooks, ``conftest.py``, and test functions."""

    def supports_path(self, relative_path: str) -> bool:
        return _to_posix_rel_path(relative_path).lower().endswith(".py")

    @staticmethod
    def _is_test_file(relative_path: str) -> bool:
        p = PurePosixPath(_to_posix_rel_path(relative_path))
        name = p.name
        return name.startswith("test_") or name.endswith("_test.py")

    @staticmethod
    def _is_conftest(relative_path: str) -> bool:
        return PurePosixPath(_to_posix_rel_path(relative_path)).name == "conftest.py"

    def classify_symbol(
        self,
        symbol: "LanguageServerSymbol",
        relative_path: str,
        project_root: str,
        retriever: "LanguageServerSymbolRetriever",
        file_cache: dict[str, str],
        encoding: str = "utf-8",
    ) -> TestClassification | None:
        del project_root, retriever, file_cache, encoding
        posix_rel = _to_posix_rel_path(relative_path)
        if self._is_conftest(posix_rel):
            return TestClassification(kind="test_file", test_symbol=None)
        if not self._is_test_file(posix_rel):
            return None
        name_path = symbol.get_name_path()
        parts = [_OVERLOAD_SUFFIX_RE.sub("", p) for p in name_path.split("/") if p]
        if symbol.symbol_kind == SymbolKind.Class and symbol.name.startswith("Test"):
            return TestClassification(kind="unittest_class", test_symbol="/".join(parts))
        if symbol.symbol_kind in (SymbolKind.Function, SymbolKind.Method):
            if symbol.name in _PYTHON_LIFECYCLE_HOOKS:
                if len(parts) >= 2 and parts[0].startswith("Test"):
                    return TestClassification(kind="unittest_class", test_symbol=parts[0])
                return TestClassification(kind="test_file", test_symbol=None)
            if symbol.name.startswith("test_"):
                if len(parts) == 1:
                    return TestClassification(kind="function_test", test_symbol=parts[0])
                # Only treat as pytest method if enclosing container is a Test* class (not a nested helper function)
                if len(parts) == 2 and parts[0].startswith("Test"):
                    return TestClassification(kind="unittest_method", test_symbol=f"{parts[0]}/{parts[1]}")
                return None
        if symbol.symbol_kind in (SymbolKind.File, SymbolKind.Module):
            return TestClassification(kind="test_file", test_symbol=None)
        return None

    def classify_file(
        self,
        relative_path: str,
        project_root: str,
        file_cache: dict[str, str],
        encoding: str = "utf-8",
    ) -> TestClassification | None:
        del project_root, file_cache, encoding
        if self._is_test_file(relative_path) or self._is_conftest(relative_path):
            return TestClassification(kind="test_file", test_symbol=None)
        return None

    def format_suggested_command(self, targets: Sequence[ImpactedTestTarget], project_root: str) -> str | None:
        del project_root
        if not targets:
            return None
        raw_nodes: list[str] = []
        for target in targets:
            rel = _to_posix_rel_path(target.relative_path)
            if PurePosixPath(rel).name == "conftest.py":
                parent = str(PurePosixPath(rel).parent)
                raw_nodes.append("." if parent == "." else parent)
                continue
            if target.test_symbol:
                clean_sym = "::".join(_OVERLOAD_SUFFIX_RE.sub("", p) for p in target.test_symbol.split("/") if p)
                raw_nodes.append(f"{rel}::{clean_sym}")
            else:
                raw_nodes.append(rel)

        # Deduplicate and remove node IDs subsumed by a broader file/class target in the same list
        unique = list(dict.fromkeys(raw_nodes))
        filtered = [nid for nid in unique if not any(other != nid and nid.startswith(f"{other}::") for other in unique)]
        return "pytest " + " ".join(_quote_cli_arg(n) for n in filtered)


class JsTsTestClassifier(TestClassifier):
    """Detects JS/TS ``*.test.*`` and ``*.spec.*`` test files."""

    _EXTS = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts")

    def supports_path(self, relative_path: str) -> bool:
        return _to_posix_rel_path(relative_path).lower().endswith(self._EXTS)

    @staticmethod
    def _is_test_file(relative_path: str) -> bool:
        p = PurePosixPath(_to_posix_rel_path(relative_path))
        lower_name = p.name.lower()
        return ".test." in lower_name or ".spec." in lower_name

    def classify_symbol(
        self,
        symbol: "LanguageServerSymbol",
        relative_path: str,
        project_root: str,
        retriever: "LanguageServerSymbolRetriever",
        file_cache: dict[str, str],
        encoding: str = "utf-8",
    ) -> TestClassification | None:
        del symbol, project_root, retriever, file_cache, encoding
        if self._is_test_file(relative_path):
            return TestClassification(kind="test_file", test_symbol=None)
        return None

    def classify_file(
        self,
        relative_path: str,
        project_root: str,
        file_cache: dict[str, str],
        encoding: str = "utf-8",
    ) -> TestClassification | None:
        del project_root, file_cache, encoding
        if self._is_test_file(relative_path):
            return TestClassification(kind="test_file", test_symbol=None)
        return None

    def format_suggested_command(self, targets: Sequence[ImpactedTestTarget], project_root: str) -> str | None:
        if not targets:
            return None
        files = list(dict.fromkeys(_to_posix_rel_path(t.relative_path) for t in targets))
        quoted = " ".join(_quote_cli_arg(f) for f in files)
        pkg_json = os.path.join(project_root, "package.json")
        if os.path.isfile(pkg_json):
            try:
                data = json.loads(Path(pkg_json).read_text(encoding="utf-8", errors="replace"))
            except (OSError, json.JSONDecodeError):
                data = None
            if isinstance(data, dict):
                deps = set((data.get("dependencies") or {}).keys()) | set((data.get("devDependencies") or {}).keys())
                test_script = str((data.get("scripts") or {}).get("test") or "")
                if "vitest" in deps or "vitest" in test_script:
                    return f"npx vitest run {quoted}"
                if "jest" in deps or "jest" in test_script:
                    return f"npx jest {quoted}"
                if "mocha" in deps or "mocha" in test_script:
                    return f"npx mocha {quoted}"
        return None


class DefaultTestClassifier(TestClassifier):
    """Fallback classifier for Go, Rust, Java, Kotlin, C#, and generic ``*Test.*`` files."""

    _RUST_TEST_ATTR_RE = re.compile(r"#\[\s*(?:[A-Za-z_]\w*::)*(?:test|rstest|wasm_bindgen_test)\b")
    _RUST_CFG_TEST_RE = re.compile(r"#\[\s*cfg\s*\([^)]*\btest\b[^)]*\)\s*\]")

    def supports_path(self, relative_path: str) -> bool:
        del relative_path
        return True

    @staticmethod
    def _is_rust_integration_helper(relative_path: str) -> bool:
        p = PurePosixPath(_to_posix_rel_path(relative_path))
        return p.suffix == ".rs" and "tests" in p.parts and ("common" in p.parts or p.name == "mod.rs")

    @staticmethod
    def _rust_preceding_attrs(text: str, line: int) -> list[str]:
        lines = text.splitlines()
        if line <= 0 or line > len(lines):
            return []
        attrs: list[str] = []
        idx = line - 1
        while idx >= 0:
            stripped = lines[idx].strip()
            if not stripped or stripped.startswith("//"):
                idx -= 1
                continue
            if stripped.startswith("#[") or (stripped.endswith("]") and any("#[" in lines[j] for j in range(max(0, idx - 3), idx + 1))):
                attrs.append(stripped)
                idx -= 1
                continue
            break
        return attrs

    @staticmethod
    def _is_test_file(relative_path: str) -> bool:
        p = PurePosixPath(_to_posix_rel_path(relative_path))
        name = p.name
        stem = p.stem
        if name.endswith(("_test.go", "_test.rs")):
            return True
        if p.suffix == ".rs" and "tests" in p.parts:
            # Skip shared Rust integration test helpers (`tests/common/...`)
            if "common" in p.parts or name == "mod.rs":
                return False
            return True
        return stem.endswith(("Test", "Tests", "Spec")) or stem.startswith("Test")

    def classify_symbol(
        self,
        symbol: "LanguageServerSymbol",
        relative_path: str,
        project_root: str,
        retriever: "LanguageServerSymbolRetriever",
        file_cache: dict[str, str],
        encoding: str = "utf-8",
    ) -> TestClassification | None:
        del retriever
        posix_rel = _to_posix_rel_path(relative_path)
        name_path = symbol.get_name_path()

        # Rust: support inline `#[cfg(test)]` modules and `#[test]` / `#[tokio::test]` functions inside `src/*.rs`
        if posix_rel.endswith(".rs"):
            if self._is_rust_integration_helper(posix_rel):
                return None
            if symbol.location.line is not None:
                text = _read_text_cached(project_root, posix_rel, file_cache, encoding)
                attrs = self._rust_preceding_attrs(text, symbol.location.line)
                if symbol.symbol_kind in (SymbolKind.Function, SymbolKind.Method) and any(self._RUST_TEST_ATTR_RE.search(a) for a in attrs):
                    kind: TestKind = "unittest_method" if "/" in name_path else "function_test"
                    return TestClassification(kind=kind, test_symbol=name_path)
                if symbol.symbol_kind in (SymbolKind.Module, SymbolKind.Namespace) and any(self._RUST_CFG_TEST_RE.search(a) for a in attrs):
                    return TestClassification(kind="unittest_class", test_symbol=name_path)
            if not self._is_test_file(posix_rel):
                return None
            if symbol.symbol_kind in (SymbolKind.File, SymbolKind.Module):
                return TestClassification(kind="test_file", test_symbol=None)
            return None

        if not self._is_test_file(posix_rel):
            return None
        if posix_rel.endswith("_test.go") and symbol.symbol_kind == SymbolKind.Function and symbol.name.startswith("Test"):
            return TestClassification(kind="function_test", test_symbol=name_path)
        if symbol.symbol_kind == SymbolKind.Class:
            return TestClassification(kind="unittest_class", test_symbol=name_path)
        if symbol.symbol_kind in (SymbolKind.Method, SymbolKind.Function) and symbol.name.lower().startswith("test"):
            kind_gen: TestKind = "unittest_method" if "/" in name_path else "function_test"
            return TestClassification(kind=kind_gen, test_symbol=name_path)
        if symbol.symbol_kind in (SymbolKind.File, SymbolKind.Module):
            return TestClassification(kind="test_file", test_symbol=None)
        return None

    def classify_file(
        self,
        relative_path: str,
        project_root: str,
        file_cache: dict[str, str],
        encoding: str = "utf-8",
    ) -> TestClassification | None:
        del project_root, file_cache, encoding
        if self._is_test_file(relative_path):
            return TestClassification(kind="test_file", test_symbol=None)
        return None

    def format_suggested_command(self, targets: Sequence[ImpactedTestTarget], project_root: str) -> str | None:
        del project_root
        if not targets:
            return None
        if all(t.relative_path.endswith("_test.go") for t in targets):
            pkgs: list[str] = []
            for t in targets:
                parent_str = str(PurePosixPath(_to_posix_rel_path(t.relative_path)).parent)
                pkg = "./" if parent_str == "." else f"./{parent_str}"
                if pkg not in pkgs:
                    pkgs.append(pkg)
            return "go test " + " ".join(_quote_cli_arg(p) for p in pkgs)
        if all(t.relative_path.endswith(".rs") for t in targets):
            if len(targets) == 1:
                t0 = targets[0]
                p0 = PurePosixPath(_to_posix_rel_path(t0.relative_path))
                is_int_test = "tests" in p0.parts and p0.parent.name == "tests"
                flt = "::".join(part for part in (t0.test_symbol or "").split("/") if part)
                if is_int_test and flt:
                    return f"cargo test --test {_quote_cli_arg(p0.stem)} {_quote_cli_arg(flt)}"
                if is_int_test:
                    return f"cargo test --test {_quote_cli_arg(p0.stem)}"
                if flt:
                    return f"cargo test {_quote_cli_arg(flt)}"
            return "cargo test"
        return None


class TestClassifierRegistry:
    """Routes paths to language-specific ``TestClassifier`` strategies."""

    __test__ = False

    def __init__(self, classifiers: Sequence[TestClassifier] | None = None) -> None:
        self._classifiers: tuple[TestClassifier, ...] = (
            tuple(classifiers)
            if classifiers is not None
            else (
                MatlabTestClassifier(),
                PythonTestClassifier(),
                JsTsTestClassifier(),
                DefaultTestClassifier(),
            )
        )

    def for_path(self, relative_path: str) -> TestClassifier:
        for classifier in self._classifiers:
            if classifier.supports_path(relative_path):
                return classifier
        return self._classifiers[-1]

    def format_suggested_command(self, targets: Sequence[ImpactedTestTarget], project_root: str) -> str | None:
        if not targets:
            return None
        grouped: dict[TestClassifier, list[ImpactedTestTarget]] = {}
        for target in targets:
            clf = self.for_path(target.relative_path)
            grouped.setdefault(clf, []).append(target)
        commands: list[str] = []
        for clf, group_targets in grouped.items():
            cmd = clf.format_suggested_command(group_targets, project_root)
            if cmd:
                commands.append(cmd)
        return " && ".join(commands) if commands else None


class TestImpactAnalyzer:
    """
    Computes statically impacted tests via bounded reverse caller/subtype BFS with strict
    tri-state epistemic completeness reporting. Never executes user tests.

    On non-authoritative LSP backends, reports ``status="partial"`` with a ``best_effort_backend``
    frontier gap so ``require_complete=True`` fails closed consistently with ``find_outgoing_calls``.
    """

    __test__ = False
    DEFAULT_MAX_DEPTH = 4
    DEFAULT_MAX_NODES = 128
    MAX_ALLOWED_DEPTH = 12
    MAX_ALLOWED_NODES = 1024

    def __init__(
        self,
        project: "Project",
        symbol_retriever: "LanguageServerSymbolRetriever",
        classifiers: TestClassifierRegistry | None = None,
    ) -> None:
        self._project = project
        self._retriever = symbol_retriever
        self._classifiers = classifiers or TestClassifierRegistry()

    @staticmethod
    def _validate_str_sequence(param_name: str, value: Sequence[str] | None, *, allow_empty: bool = True) -> list[str] | None:
        if value is None:
            return None
        if isinstance(value, str):
            raise ValueError(f"{param_name} must be a list/sequence of strings, not a single string.")
        items = list(value)
        if not allow_empty and not items:
            raise ValueError(f"{param_name} must be non-empty when provided.")
        for item in items:
            if not isinstance(item, str) or not item.strip():
                raise ValueError(f"Each entry in {param_name} must be a non-empty string.")
        return items

    def _discover_git_modified_paths(self) -> tuple[list[str], list[TestImpactGap]]:
        """
        Discover uncommitted working-tree/staged changes within ``project_root``.

        Returns ``(analyzable_paths, untraceable_gaps)`` so deletions, rename origins, untracked files,
        and non-analyzable config/fixture edits are surfaced as explicit completeness gaps rather than
        silently producing a false ``status="complete"``.
        """
        try:
            top_proc = subprocess.run(
                ["git", "-C", self._project.project_root, "rev-parse", "--show-toplevel"],
                capture_output=True,
                check=False,
                timeout=15,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ValueError(f"Failed to invoke git for from_git_diff=True: {exc}") from exc
        if top_proc.returncode != 0:
            err = top_proc.stderr.decode("utf-8", errors="replace").strip()
            raise ValueError(f"git rev-parse failed for from_git_diff=True: {err or f'exit code {top_proc.returncode}'}")
        git_root = Path(os.path.realpath(top_proc.stdout.decode("utf-8", errors="replace").strip()))
        proj_root = Path(os.path.realpath(self._project.project_root))

        try:
            proc = subprocess.run(
                ["git", "-C", str(git_root), "status", "--porcelain", "--untracked-files=normal", "-z"],
                capture_output=True,
                check=False,
                timeout=15,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ValueError(f"Failed to invoke git status for from_git_diff=True: {exc}") from exc
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise ValueError(f"git status failed for from_git_diff=True: {err or f'exit code {proc.returncode}'}")

        def _remap_to_project(git_rel: str) -> str | None:
            abs_p = Path(os.path.normpath(os.path.join(str(git_root), git_rel)))
            try:
                rel = abs_p.relative_to(proj_root)
            except ValueError:
                return None
            return _to_posix_rel_path(rel.as_posix())

        raw = proc.stdout.decode("utf-8", errors="replace")
        entries = raw.split("\0")
        paths: list[str] = []
        gaps: list[TestImpactGap] = []
        idx = 0
        while idx < len(entries):
            entry = entries[idx]
            idx += 1
            if len(entry) < 4:
                continue
            status_xy = entry[:2]
            git_rel = entry[3:]
            orig_git_rel: str | None = None
            if status_xy[0] in ("R", "C") or status_xy[1] in ("R", "C"):
                if idx < len(entries):
                    orig_git_rel = entries[idx]
                idx += 1

            # Record rename/copy source path as untraceable (callers may still reference old path/symbol)
            if orig_git_rel:
                old_rel = _remap_to_project(orig_git_rel)
                if old_rel is not None and not self._project.is_ignored_path(old_rel, is_file=True):
                    gaps.append(
                        TestImpactGap(
                            kind="untraceable_git_change",
                            symbol=_symbol_label(old_rel, "<renamed-from>"),
                            relative_path=old_rel,
                            reason=f"Renamed/copied source path '{old_rel}' cannot be statically traced after move.",
                        )
                    )

            posix_rel = _remap_to_project(git_rel)
            if posix_rel is None:
                continue

            # Untracked files/dirs (ignore Serena's own .serena metadata directory)
            if status_xy == "??":
                clean_rel = posix_rel.rstrip("/")
                if clean_rel == ".serena" or clean_rel.startswith(".serena/"):
                    continue
                abs_p = os.path.join(self._project.project_root, posix_rel)
                is_file_flag = not os.path.isdir(abs_p) if os.path.exists(abs_p) else True
                if self._project.is_ignored_path(posix_rel, is_file=is_file_flag):
                    continue
                gaps.append(
                    TestImpactGap(
                        kind="untraceable_git_change",
                        symbol=_symbol_label(posix_rel, "<untracked>"),
                        relative_path=posix_rel,
                        reason=f"Untracked path '{posix_rel}' may shadow symbols or affect test discovery.",
                    )
                )
                continue

            # Pure deletions
            if status_xy[0] == "D" or status_xy[1] == "D":
                if not self._project.is_ignored_path(posix_rel, is_file=True):
                    gaps.append(
                        TestImpactGap(
                            kind="untraceable_git_change",
                            symbol=_symbol_label(posix_rel, "<deleted>"),
                            relative_path=posix_rel,
                            reason=f"Deleted tracked file '{posix_rel}' cannot be statically traced for broken callers.",
                        )
                    )
                continue

            abs_path = os.path.join(self._project.project_root, posix_rel)
            if not os.path.isfile(abs_path):
                continue
            if self._project.is_ignored_path(posix_rel, is_file=True):
                gaps.append(
                    TestImpactGap(
                        kind="untraceable_git_change",
                        symbol=_symbol_label(posix_rel, "<ignored>"),
                        relative_path=posix_rel,
                        reason=f"Modified tracked file '{posix_rel}' is ignored by project rules and not analyzed.",
                    )
                )
                continue
            if not self._retriever.can_analyze_file(posix_rel):
                gaps.append(
                    TestImpactGap(
                        kind="untraceable_git_change",
                        symbol=_symbol_label(posix_rel, "<non-code>"),
                        relative_path=posix_rel,
                        reason=f"Modified tracked file '{posix_rel}' (config/fixture/data) has no configured language server.",
                    )
                )
                continue
            if posix_rel not in paths:
                paths.append(posix_rel)
        return paths, gaps

    def _validate_explicit_path(self, relative_path: str) -> str:
        self._project.validate_relative_path(relative_path, require_not_ignored=True)
        abs_path = os.path.abspath(os.path.join(self._project.project_root, relative_path))
        if not os.path.isfile(abs_path):
            raise FileNotFoundError(f"File not found: {relative_path}")
        rel = os.path.relpath(abs_path, os.path.abspath(self._project.project_root))
        posix_rel = _to_posix_rel_path(rel)
        if not self._retriever.can_analyze_file(posix_rel):
            raise ValueError(f"No configured language server supports this file: {posix_rel}")
        return posix_rel

    @staticmethod
    def _collect_file_seed_symbols(top_level_symbols: Iterable["LanguageServerSymbol"]) -> list["LanguageServerSymbol"]:
        seeds: list[LanguageServerSymbol] = []
        seen_keys: set[tuple[str, int | None, int | None]] = set()
        for sym in top_level_symbols:
            stack = [sym]
            while stack:
                current = stack.pop(0)
                if current.symbol_kind in _SEEDABLE_SYMBOL_KINDS:
                    key = (current.get_name_path(), current.location.line, current.location.column)
                    if key not in seen_keys:
                        seen_keys.add(key)
                        seeds.append(current)
                if current.symbol_kind in _DESCENDABLE_CONTAINER_KINDS:
                    stack.extend(current.iter_children())
        return seeds

    @staticmethod
    def _symbol_key(symbol: "LanguageServerSymbol", relative_path: str) -> tuple[str, str, int | None, int | None]:
        return (_to_posix_rel_path(relative_path), symbol.get_name_path(), symbol.location.line, symbol.location.column)

    @staticmethod
    def _format_ref_coverage_reason(coverage: object) -> str:
        from serena.symbol import format_navigation_coverage

        for attr in ("unsupported_reason", "partial_reason", "reason"):
            val = getattr(coverage, attr, None)
            if val:
                return str(val)
        try:
            formatted = format_navigation_coverage(coverage)  # type: ignore[arg-type]
            if formatted:
                return formatted
        except Exception:
            pass
        return "Reference/implementation analysis reported partial coverage."

    def _record_impacted(
        self,
        impacted_by_key: dict[tuple[str, str | None], ImpactedTestTarget],
        *,
        relative_path: str,
        classification: TestClassification,
        distance: int,
        call_chain: tuple[str, ...],
    ) -> None:
        posix_rel = _to_posix_rel_path(relative_path)
        key = (posix_rel, classification.test_symbol)
        existing = impacted_by_key.get(key)
        if existing is None or distance < existing.distance:
            impacted_by_key[key] = ImpactedTestTarget(
                relative_path=posix_rel,
                test_symbol=classification.test_symbol,
                test_kind=classification.kind,
                distance=distance,
                call_chain=call_chain,
            )

    def analyze(
        self,
        relative_paths: Sequence[str] | None = None,
        name_paths: Sequence[str] | None = None,
        *,
        from_git_diff: bool = False,
        max_depth: int = DEFAULT_MAX_DEPTH,
        max_nodes: int = DEFAULT_MAX_NODES,
    ) -> ImpactedTestsResult:
        """
        Compute statically impacted tests for the specified source files/symbols (or git-modified files).

        :param relative_paths: repository-relative file paths that changed.
        :param name_paths: optional symbol name paths within ``relative_paths`` (single file for multiple
            ``name_paths``, or 1:1 paired with ``relative_paths``).
        :param from_git_diff: if True and ``relative_paths`` is omitted, discover uncommitted changes via ``git status``.
        :param max_depth: maximum reverse BFS hops from seed symbols (0..12).
        :param max_nodes: maximum distinct symbols visited during BFS (1..1024).
        :return: tri-state :class:`ImpactedTestsResult`.
        """
        if type(max_depth) is not int or max_depth < 0 or max_depth > self.MAX_ALLOWED_DEPTH:
            raise ValueError(f"max_depth must be an integer between 0 and {self.MAX_ALLOWED_DEPTH}, got {max_depth!r}.")
        if type(max_nodes) is not int or max_nodes < 1 or max_nodes > self.MAX_ALLOWED_NODES:
            raise ValueError(f"max_nodes must be an integer between 1 and {self.MAX_ALLOWED_NODES}, got {max_nodes!r}.")

        validated_paths = self._validate_str_sequence("relative_paths", relative_paths)
        validated_names = self._validate_str_sequence("name_paths", name_paths, allow_empty=False)

        git_gaps: list[TestImpactGap] = []
        if from_git_diff:
            if validated_paths:
                raise ValueError("Pass either relative_paths or from_git_diff=True, not both.")
            if validated_names:
                raise ValueError("name_paths cannot be combined with from_git_diff=True; pass explicit relative_paths.")
            target_paths, git_gaps = self._discover_git_modified_paths()
            if not target_paths:
                return ImpactedTestsResult(
                    status="complete" if not git_gaps else "partial",
                    seed_symbols=(),
                    impacted_tests=(),
                    frontier_gaps=tuple(git_gaps),
                    visited_symbol_count=0,
                    suggested_command=None,
                )
        else:
            if not validated_paths:
                raise ValueError("Provide at least one relative_path or set from_git_diff=True.")
            target_paths = [self._validate_explicit_path(p) for p in validated_paths]

        if validated_names is not None:
            if len(target_paths) == 1:
                seed_specs: list[tuple[str, str | None]] = [(target_paths[0], np) for np in validated_names]
            elif len(target_paths) == len(validated_names):
                seed_specs = list(zip(target_paths, validated_names, strict=True))
            else:
                raise ValueError(
                    "When name_paths is provided, pass either a single relative_path or the same number of relative_paths and name_paths."
                )
        else:
            seed_specs = [(p, None) for p in target_paths]

        encoding = self._project.project_config.encoding
        file_cache: dict[str, str] = {}
        frontier_gaps: list[TestImpactGap] = []
        seen_gaps: set[tuple[TestImpactGapKind, str, str, str]] = set()
        noted_best_effort_backends: set[str] = set()
        impacted_by_key: dict[tuple[str, str | None], ImpactedTestTarget] = {}
        seed_labels: list[str] = []
        queue: deque[tuple[LanguageServerSymbol, str, int, tuple[str, ...]]] = deque()
        visited: set[tuple[str, str, int | None, int | None]] = set()

        def add_gap(kind: TestImpactGapKind, symbol_label: str, rel_path: str, reason: str) -> None:
            key = (kind, symbol_label, _to_posix_rel_path(rel_path), reason)
            if key not in seen_gaps:
                seen_gaps.add(key)
                frontier_gaps.append(
                    TestImpactGap(kind=kind, symbol=symbol_label, relative_path=_to_posix_rel_path(rel_path), reason=reason)
                )

        for gg in git_gaps:
            add_gap(gg.kind, gg.symbol, gg.relative_path, gg.reason)

        def note_if_non_authoritative(lang_server: "SolidLanguageServer", sym_label: str, rel_path: str) -> None:
            if lang_server.get_authoritative_navigation() is None:
                ls_key = str(getattr(lang_server, "language_id", None) or getattr(lang_server, "ls_id", "lsp"))
                if ls_key not in noted_best_effort_backends:
                    noted_best_effort_backends.add(ls_key)
                    add_gap(
                        "best_effort_backend",
                        sym_label,
                        rel_path,
                        f"Language server '{ls_key}' is non-authoritative; static references, call hierarchy, and heuristic "
                        "test classifiers cannot prove closed-world absence of dynamic, fixture, or reflective test dependencies.",
                    )

        # 1. Resolve initial seed symbols
        hit_seed_node_cap = False
        all_seed_queries_unsupported = True
        saw_any_seed_query = False

        for rel_path, maybe_name_path in seed_specs:
            if hit_seed_node_cap:
                add_gap(
                    "max_nodes_reached",
                    _symbol_label(rel_path, maybe_name_path or "<file>"),
                    rel_path,
                    f"Reached max_nodes={max_nodes} while seeding symbols.",
                )
                break

            saw_any_seed_query = True
            if maybe_name_path is not None:
                find_res = self._retriever.find_with_status(maybe_name_path, substring_matching=False, within_relative_path=rel_path)
                if find_res.coverage is not None and find_res.coverage.status == "unsupported":
                    add_gap(
                        "unsupported_symbol",
                        _symbol_label(rel_path, maybe_name_path),
                        rel_path,
                        self._format_ref_coverage_reason(find_res.coverage),
                    )
                    continue
                all_seed_queries_unsupported = False
                if find_res.coverage is not None and find_res.coverage.status == "partial":
                    add_gap(
                        "partial_references",
                        _symbol_label(rel_path, maybe_name_path),
                        rel_path,
                        self._format_ref_coverage_reason(find_res.coverage),
                    )
                if not find_res.symbols:
                    add_gap(
                        "unresolved_seed",
                        _symbol_label(rel_path, maybe_name_path),
                        rel_path,
                        f"No symbol matching {maybe_name_path!r} found in {rel_path}.",
                    )
                    continue
                resolved_symbols = find_res.symbols
            else:
                overview = self._retriever.get_symbol_overview_with_status(rel_path, depth=2)
                if overview.coverage is not None and overview.coverage.status == "unsupported":
                    add_gap(
                        "unsupported_symbol",
                        _symbol_label(rel_path, "<file>"),
                        rel_path,
                        self._format_ref_coverage_reason(overview.coverage),
                    )
                    continue
                all_seed_queries_unsupported = False
                if overview.coverage is not None and overview.coverage.status == "partial":
                    add_gap(
                        "partial_references",
                        _symbol_label(rel_path, "<file>"),
                        rel_path,
                        self._format_ref_coverage_reason(overview.coverage),
                    )
                resolved_symbols = self._collect_file_seed_symbols(overview.symbols)
                # Flag script-level statements when seeding a MATLAB script (even if it also has local functions)
                clf = self._classifiers.for_path(rel_path)
                if isinstance(clf, MatlabTestClassifier):
                    src_text = _read_text_cached(self._project.project_root, rel_path, file_cache, encoding)
                    if _MatlabScanner.is_script_file(src_text):
                        file_cls = clf.classify_file(rel_path, self._project.project_root, file_cache, encoding)
                        if file_cls is not None:
                            label = _symbol_label(rel_path, "<file>")
                            seed_labels.append(label)
                            self._record_impacted(
                                impacted_by_key,
                                relative_path=rel_path,
                                classification=file_cls,
                                distance=0,
                                call_chain=(label,),
                            )
                        else:
                            add_gap(
                                "unsupported_symbol",
                                _symbol_label(rel_path, "<script>"),
                                rel_path,
                                f"MATLAB script '{rel_path}' cannot be statically traced for top-level script callers.",
                            )
                        if not resolved_symbols:
                            continue

                if not resolved_symbols:
                    file_cls = clf.classify_file(rel_path, self._project.project_root, file_cache, encoding)
                    if file_cls is not None:
                        label = _symbol_label(rel_path, "<file>")
                        seed_labels.append(label)
                        note_if_non_authoritative(self._retriever.get_language_server(rel_path), label, rel_path)
                        self._record_impacted(
                            impacted_by_key,
                            relative_path=rel_path,
                            classification=file_cls,
                            distance=0,
                            call_chain=(label,),
                        )
                    else:
                        add_gap(
                            "no_symbols_in_file",
                            _symbol_label(rel_path, "<file>"),
                            rel_path,
                            f"No named symbols found in {rel_path}; cannot statically trace callers.",
                        )
                    continue

            for sym in resolved_symbols:
                sym_rel = _to_posix_rel_path(sym.relative_path or rel_path)
                sym_key = self._symbol_key(sym, sym_rel)
                if sym_key in visited:
                    continue
                if len(visited) >= max_nodes:
                    add_gap(
                        "max_nodes_reached",
                        _symbol_label(sym_rel, sym.get_name_path()),
                        sym_rel,
                        f"Reached max_nodes={max_nodes} while seeding symbols.",
                    )
                    hit_seed_node_cap = True
                    break
                visited.add(sym_key)
                label = _symbol_label(sym_rel, sym.get_name_path())
                seed_labels.append(label)
                queue.append((sym, sym_rel, 0, (label,)))

        if (saw_any_seed_query and all_seed_queries_unsupported) or (not seed_labels and not impacted_by_key):
            reason = frontier_gaps[0].reason if frontier_gaps else "No analyzable symbols could be resolved from the requested targets."
            return ImpactedTestsResult(
                status="unsupported",
                seed_symbols=(),
                impacted_tests=(),
                frontier_gaps=tuple(frontier_gaps),
                visited_symbol_count=0,
                suggested_command=None,
                unsupported_reason=reason,
            )

        # 2. Bounded reverse BFS
        analyzed_any_non_test = False
        all_non_test_unsupported = True

        def enqueue_caller(
            caller_sym: "LanguageServerSymbol",
            parent_chain: tuple[str, ...],
            next_depth: int,
            source_label: str,
            source_rel: str,
        ) -> None:
            raw_rel = caller_sym.relative_path
            if not raw_rel:
                add_gap(
                    "partial_references",
                    source_label,
                    source_rel,
                    "A referencing symbol lacked a repository-relative path and could not be traversed.",
                )
                return
            caller_rel = _to_posix_rel_path(raw_rel)
            if self._project.is_ignored_path(caller_rel, is_file=True):
                add_gap(
                    "partial_references",
                    source_label,
                    source_rel,
                    "Referencing symbol inside ignored path was skipped during reverse traversal.",
                )
                return
            caller_key = self._symbol_key(caller_sym, caller_rel)
            if caller_key in visited:
                return
            if len(visited) >= max_nodes:
                add_gap(
                    "max_nodes_reached",
                    source_label,
                    source_rel,
                    f"Stopped reverse traversal at max_nodes={max_nodes}.",
                )
                return
            visited.add(caller_key)
            caller_label = _symbol_label(caller_rel, caller_sym.get_name_path())
            queue.append((caller_sym, caller_rel, next_depth, (*parent_chain, caller_label)))

        while queue:
            sym, sym_rel, depth, chain = queue.popleft()
            sym_label = _symbol_label(sym_rel, sym.get_name_path())
            clf = self._classifiers.for_path(sym_rel)
            lang_server = self._retriever.get_language_server(sym_rel)
            note_if_non_authoritative(lang_server, sym_label, sym_rel)

            classification = clf.classify_symbol(sym, sym_rel, self._project.project_root, self._retriever, file_cache, encoding)
            if classification is not None:
                self._record_impacted(
                    impacted_by_key,
                    relative_path=sym_rel,
                    classification=classification,
                    distance=depth,
                    call_chain=chain,
                )
                # Propagate to concrete subclasses for BOTH unittest_class and unittest_method on TestCase classes
                # (handles Abstract/base TestCase classes with inherited methods (Test) or setup methods!)
                if classification.kind in ("unittest_class", "unittest_method"):
                    class_sym: LanguageServerSymbol | None = sym if sym.symbol_kind == SymbolKind.Class else None
                    class_rel = sym_rel
                    if class_sym is None and classification.test_symbol:
                        class_name = classification.test_symbol.split("/")[0]
                        if isinstance(clf, MatlabTestClassifier):
                            class_rel = clf._resolve_classdef_rel_path(sym_rel, self._project.project_root)
                        matched_res = self._retriever.find_with_status(class_name, substring_matching=False, within_relative_path=class_rel)
                        if matched_res.coverage.status != "complete":
                            add_gap(
                                "partial_references",
                                _symbol_label(class_rel, class_name),
                                class_rel,
                                self._format_ref_coverage_reason(matched_res.coverage),
                            )
                        class_sym = next((c for c in matched_res.symbols if c.symbol_kind == SymbolKind.Class), None)
                    if class_sym is not None:
                        if depth >= max_depth:
                            add_gap(
                                "max_depth_reached",
                                _symbol_label(class_rel, class_sym.get_name_path()),
                                class_rel,
                                f"Stopped TestCase subclass propagation at max_depth={max_depth}.",
                            )
                        else:
                            self._expand_subtypes_or_implementations(
                                class_sym, class_rel, sym_label, chain, depth, add_gap, enqueue_caller, subclasses_only=True
                            )
                continue

            if depth >= max_depth:
                add_gap(
                    "max_depth_reached",
                    sym_label,
                    sym_rel,
                    f"Stopped reverse traversal at max_depth={max_depth}; callers beyond this depth were not inspected.",
                )
                continue

            # Never query references at (0, 0) on non-test scripts, modules, or MATLAB %% sections
            if sym.symbol_kind in (SymbolKind.File, SymbolKind.Module):
                analyzed_any_non_test = True
                add_gap(
                    "unsupported_symbol",
                    sym_label,
                    sym_rel,
                    f"Non-test script/module symbol '{sym_label}' cannot be traced further by symbol position.",
                )
                continue

            if not sym.location.has_position_in_file():
                analyzed_any_non_test = True
                add_gap(
                    "unsupported_symbol",
                    sym_label,
                    sym_rel,
                    "Symbol does not expose a file position for reference resolution.",
                )
                continue

            analyzed_any_non_test = True

            # 2a. Reverse references
            ref_res = self._retriever.find_referencing_symbols_with_status_by_location(sym.location, include_body=False)
            if ref_res.coverage.status == "unsupported":
                add_gap(
                    "unsupported_symbol",
                    sym_label,
                    sym_rel,
                    self._format_ref_coverage_reason(ref_res.coverage),
                )
            else:
                all_non_test_unsupported = False
                if ref_res.coverage.status == "partial":
                    add_gap(
                        "partial_references",
                        sym_label,
                        sym_rel,
                        self._format_ref_coverage_reason(ref_res.coverage),
                    )
                for ref in ref_res.references:
                    ref_sym = ref.symbol
                    if ref_sym.relative_path and self._symbol_key(ref_sym, ref_sym.relative_path) == self._symbol_key(sym, sym_rel):
                        continue
                    enqueue_caller(ref_sym, chain, depth + 1, sym_label, sym_rel)

            # 2b. Implementations / subclasses for classes, interfaces, and methods
            if sym.symbol_kind in _EXPANDABLE_SUBTYPE_KINDS:
                self._expand_subtypes_or_implementations(
                    sym, sym_rel, sym_label, chain, depth, add_gap, enqueue_caller, subclasses_only=False
                )

            # 2c. Non-authoritative LSP 3.17 incoming calls enrichment when supported
            if (
                lang_server.get_authoritative_navigation() is None
                and sym.symbol_kind in _CALL_HIERARCHY_KINDS
                and lang_server.supports_call_hierarchy() is not False
                and sym.location.line is not None
                and sym.location.column is not None
            ):
                _root, in_edges, supported = lang_server.request_call_hierarchy_incoming_calls(
                    sym_rel, sym.location.line, sym.location.column
                )
                if supported:
                    all_non_test_unsupported = False
                    for edge in in_edges:
                        caller_sym = self._resolve_call_hierarchy_item(lang_server, edge.item)
                        if caller_sym is not None:
                            enqueue_caller(caller_sym, chain, depth + 1, sym_label, sym_rel)
                        else:
                            add_gap(
                                "partial_references",
                                sym_label,
                                sym_rel,
                                "An incoming call-hierarchy caller could not be resolved to an admitted workspace symbol.",
                            )

        sorted_tests = tuple(
            sorted(
                impacted_by_key.values(),
                key=lambda t: (t.distance, t.relative_path, t.test_symbol or ""),
            )
        )
        suggested_command = self._classifiers.format_suggested_command(sorted_tests, self._project.project_root)

        if analyzed_any_non_test and all_non_test_unsupported and not sorted_tests:
            return ImpactedTestsResult(
                status="unsupported",
                seed_symbols=tuple(seed_labels),
                impacted_tests=(),
                frontier_gaps=tuple(frontier_gaps),
                visited_symbol_count=len(visited),
                suggested_command=None,
                unsupported_reason=frontier_gaps[0].reason if frontier_gaps else "Reference analysis is unsupported for these seeds.",
            )

        status: TestImpactStatus = "complete" if not frontier_gaps else "partial"
        return ImpactedTestsResult(
            status=status,
            seed_symbols=tuple(seed_labels),
            impacted_tests=sorted_tests,
            frontier_gaps=tuple(frontier_gaps),
            visited_symbol_count=len(visited),
            suggested_command=suggested_command,
        )

    def _expand_subtypes_or_implementations(
        self,
        sym: "LanguageServerSymbol",
        sym_rel: str,
        sym_label: str,
        chain: tuple[str, ...],
        depth: int,
        add_gap: Callable[[TestImpactGapKind, str, str, str], None],
        enqueue_caller: Callable[["LanguageServerSymbol", tuple[str, ...], int, str, str], None],
        *,
        subclasses_only: bool,
    ) -> None:
        if not sym.location.has_position_in_file():
            return
        lang_server = self._retriever.get_language_server(sym_rel)
        if lang_server.supports_implementation_request_for_server():
            impl_res = self._retriever.find_implementing_symbols_by_location_with_status(sym.location, include_body=False)
            if impl_res.coverage.status == "partial":
                add_gap(
                    "partial_implementations",
                    sym_label,
                    sym_rel,
                    self._format_ref_coverage_reason(impl_res.coverage),
                )
            elif impl_res.coverage.status == "unsupported":
                # Private-folder classes/members in MATLAB cannot be subclassed; otherwise record unsupported gap
                reason = self._format_ref_coverage_reason(impl_res.coverage)
                if "private/" not in reason:
                    add_gap("unsupported_symbol", sym_label, sym_rel, reason)
            if (
                not impl_res.symbols
                and impl_res.coverage.status != "unsupported"
                and (subclasses_only or sym.symbol_kind in (SymbolKind.Class, SymbolKind.Interface))
                and not lang_server.supports_class_implementation_request()
                and lang_server.supports_type_hierarchy_request_for_server() is not False
            ):
                subtypes, th_supported = self._retriever._find_subtype_symbols_by_location_with_status(
                    sym.location, include_body=False, include_kinds=None, exclude_kinds=None
                )
                if th_supported:
                    for sub_sym in subtypes:
                        enqueue_caller(sub_sym, chain, depth + 1, sym_label, sym_rel)
                else:
                    add_gap(
                        "partial_implementations",
                        sym_label,
                        sym_rel,
                        f"Subtype hierarchy is unavailable for '{sym_label}'.",
                    )
            else:
                for impl_sym in impl_res.symbols:
                    enqueue_caller(impl_sym, chain, depth + 1, sym_label, sym_rel)
        elif (
            subclasses_only or sym.symbol_kind in (SymbolKind.Class, SymbolKind.Interface)
        ) and lang_server.supports_type_hierarchy_request_for_server() is not False:
            subtypes, th_supported = self._retriever._find_subtype_symbols_by_location_with_status(
                sym.location, include_body=False, include_kinds=None, exclude_kinds=None
            )
            if th_supported:
                for sub_sym in subtypes:
                    enqueue_caller(sub_sym, chain, depth + 1, sym_label, sym_rel)
            else:
                add_gap(
                    "partial_implementations",
                    sym_label,
                    sym_rel,
                    f"Subtype hierarchy is unavailable for '{sym_label}'.",
                )
        elif not subclasses_only:
            add_gap(
                "partial_implementations",
                sym_label,
                sym_rel,
                f"Neither implementations nor type hierarchy is supported to trace overrides/subclasses of '{sym_label}'.",
            )

    def _resolve_call_hierarchy_item(
        self,
        lang_server: "SolidLanguageServer",
        item: "lsp_types.CallHierarchyItem",
    ) -> "LanguageServerSymbol | None":
        from serena.symbol import LanguageServerSymbol
        from solidlsp.ls_utils import PathUtils

        uri = item.get("uri")
        sel = item.get("selectionRange") or item.get("range")
        if not isinstance(uri, str) or not isinstance(sel, dict):
            return None
        if urlparse(uri.strip()).scheme.lower() != "file":
            return None
        try:
            abs_path = os.path.realpath(PathUtils.uri_to_path(uri.strip()))
            repo_real = os.path.realpath(lang_server.repository_root_path)
            rel_path = os.path.relpath(abs_path, repo_real)
        except (ValueError, OSError):
            return None
        if rel_path.startswith("..") or os.path.isabs(rel_path):
            return None
        if not self._project.is_path_in_project(abs_path):
            return None
        rel_path = _to_posix_rel_path(rel_path)
        if lang_server.is_ignored_path(rel_path) or self._project.is_ignored_path(rel_path, is_file=True):
            return None
        start = sel.get("start")
        if not isinstance(start, dict):
            return None
        line_v = start.get("line")
        col_v = start.get("character")
        if not isinstance(line_v, int) or isinstance(line_v, bool) or not isinstance(col_v, int) or isinstance(col_v, bool):
            return None
        resolved = lang_server._request_symbol_at_location(rel_path, line_v, col_v, include_body=False)
        if resolved is not None:
            return LanguageServerSymbol(resolved)
        return None
