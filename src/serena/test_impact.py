# SPDX-License-Identifier: GPL-3.0-or-later

import os
import re
import shlex
import subprocess
from abc import ABC, abstractmethod
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Literal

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
        SymbolKind.Function,
        SymbolKind.Method,
        SymbolKind.Constructor,
        SymbolKind.Property,
        SymbolKind.Field,
        SymbolKind.Constant,
        SymbolKind.Variable,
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

_MATLAB_CLASSDEF_RE = re.compile(
    r"^\s*classdef\b(?:\s*\([^)]*\))?\s+([A-Za-z]\w*)(?:\s*<\s*(.+))?",
    re.MULTILINE,
)
_MATLAB_METHODS_RE = re.compile(r"^\s*methods\b(?:\s*\(([^)]*)\))?", re.IGNORECASE)
_MATLAB_BLOCK_OPEN_RE = re.compile(r"^\s*(?:classdef|properties|methods|events|enumeration|function|if|for|parfor|while|switch|try|spmd)\b")
_MATLAB_END_RE = re.compile(r"^\s*end\b(?:\s*[;,%]|\s*$)")
_MATLAB_FUNCTIONTESTS_RE = re.compile(r"\bfunctiontests\s*\(")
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


def _to_posix_rel_path(relative_path: str) -> str:
    return relative_path.replace("\\", "/").lstrip("./")


def _symbol_label(relative_path: str, name_path: str) -> str:
    return f"{_to_posix_rel_path(relative_path)}::{name_path}"


def _read_text_cached(project_root: str, relative_path: str, cache: dict[str, str]) -> str:
    key = _to_posix_rel_path(relative_path)
    if key not in cache:
        abs_path = os.path.join(project_root, relative_path)
        try:
            with open(abs_path, encoding="utf-8", errors="replace") as f:
                cache[key] = f.read()
        except OSError:
            cache[key] = ""
    return cache[key]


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
    ) -> TestClassification | None:
        """Classify ``symbol`` as a test target, or return None if it is not a test entry point."""

    @abstractmethod
    def classify_file(
        self,
        relative_path: str,
        project_root: str,
        file_cache: dict[str, str],
    ) -> TestClassification | None:
        """Classify a file/module/script-level reference or seed as a test target."""

    @abstractmethod
    def format_suggested_command(self, targets: Sequence[ImpactedTestTarget], project_root: str) -> str | None:
        """Format a process-isolated CLI command to run ``targets``, or None if none applies."""


class MatlabTestClassifier(TestClassifier):
    """Detects ``matlab.unittest.TestCase`` classes/methods, ``functiontests`` files, and MATLAB test files."""

    def __init__(self) -> None:
        self._testcase_cache: dict[str, bool] = {}

    def supports_path(self, relative_path: str) -> bool:
        lower = _to_posix_rel_path(relative_path).lower()
        return lower.endswith((".m", ".mlx"))

    @staticmethod
    def _strip_matlab_comments(text: str) -> list[str]:
        """Return lines with MATLAB ``%`` and ``%{ ... %}`` comments replaced by whitespace, preserving line count."""
        lines = text.splitlines()
        out: list[str] = []
        in_block_comment = False
        for line in lines:
            stripped = line.strip()
            if in_block_comment:
                if stripped == "%}":
                    in_block_comment = False
                out.append("")
                continue
            if stripped == "%{":
                in_block_comment = True
                out.append("")
                continue
            # strip single-line % comments outside single/double quotes (best-effort)
            in_sq = False
            in_dq = False
            cut = len(line)
            for idx, ch in enumerate(line):
                if ch == "'" and not in_dq:
                    # transpose after identifier/number/closing bracket does not open a string
                    prev = line[idx - 1] if idx > 0 else ""
                    if not in_sq and (prev.isalnum() or prev in "_)]}.'"):
                        continue
                    in_sq = not in_sq
                elif ch == '"' and not in_sq:
                    in_dq = not in_dq
                elif ch == "%" and not in_sq and not in_dq:
                    cut = idx
                    break
            out.append(line[:cut])
        return out

    @classmethod
    def _extract_classdef_superclasses(cls, text: str) -> tuple[str | None, list[str]]:
        code_lines = cls._strip_matlab_comments(text)
        joined: list[str] = []
        idx = 0
        while idx < len(code_lines):
            line = code_lines[idx]
            if re.match(r"^\s*classdef\b", line):
                acc = line
                while acc.rstrip().endswith("...") and idx + 1 < len(code_lines):
                    acc = acc.rstrip()[:-3] + " " + code_lines[idx + 1]
                    idx += 1
                joined.append(acc)
                break
            idx += 1
        if not joined:
            return None, []
        match = _MATLAB_CLASSDEF_RE.match(joined[0])
        if not match:
            return None, []
        class_name = match.group(1)
        supers_raw = match.group(2)
        if not supers_raw:
            return class_name, []
        supers = [part.strip() for part in supers_raw.split("&") if part.strip()]
        return class_name, supers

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
        class_symbol: "LanguageServerSymbol | None" = None,
        _visiting: frozenset[str] = frozenset(),
    ) -> bool:
        classdef_rel = self._resolve_classdef_rel_path(relative_path, project_root)
        if classdef_rel in self._testcase_cache:
            return self._testcase_cache[classdef_rel]
        if classdef_rel in _visiting:
            return False

        text = _read_text_cached(project_root, classdef_rel, file_cache)
        class_name, supers = self._extract_classdef_superclasses(text)
        if class_name is None:
            self._testcase_cache[classdef_rel] = False
            return False

        for sup in supers:
            if _MATLAB_TESTCASE_SUPER_RE.search(sup):
                self._testcase_cache[classdef_rel] = True
                return True

        # Check workspace supertype hierarchy for indirect subclasses of matlab.unittest.TestCase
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
                    class_symbol=st,
                    _visiting=next_visiting,
                ):
                    self._testcase_cache[classdef_rel] = True
                    return True

        self._testcase_cache[classdef_rel] = False
        return False

    @classmethod
    def _enclosing_methods_block_kind(cls, text: str, target_line: int) -> Literal["test", "setup_teardown", "other", None]:
        """Determine the MATLAB ``methods (...)`` block attributes enclosing 0-based ``target_line``."""
        code_lines = cls._strip_matlab_comments(text)
        if target_line < 0 or target_line >= len(code_lines):
            return None

        stack: list[tuple[str, str]] = []  # (block_kind, raw_attrs)
        idx = 0
        while idx <= target_line:
            line = code_lines[idx]
            full_line = line
            while full_line.rstrip().endswith("...") and idx + 1 < len(code_lines):
                idx += 1
                full_line = full_line.rstrip()[:-3] + " " + code_lines[idx]
            if idx == target_line:
                break

            m_methods = _MATLAB_METHODS_RE.match(full_line)
            if m_methods:
                stack.append(("methods", m_methods.group(1) or ""))
                # Handle single-line `methods ... end`
                if re.search(r"\bend\b", full_line):
                    stack.pop()
            elif _MATLAB_END_RE.match(full_line):
                if stack:
                    stack.pop()
            elif _MATLAB_BLOCK_OPEN_RE.match(full_line):
                # Do not push single-line constructs ending on the same line (e.g., `if x, y = 1; end`)
                if not re.search(r"\bend\b(?:\s*[;,%]|\s*$)", full_line):
                    stack.append(("other", ""))
            idx += 1

        for block_kind, raw_attrs in reversed(stack):
            if block_kind != "methods":
                continue
            return cls._classify_methods_attrs(raw_attrs)
        return None

    @staticmethod
    def _classify_methods_attrs(raw_attrs: str) -> Literal["test", "setup_teardown", "other"]:
        if not raw_attrs.strip():
            return "other"
        has_test = False
        has_setup_teardown = False
        for part in raw_attrs.split(","):
            token = part.strip()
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

    @classmethod
    def _is_functiontests_file(cls, text: str) -> bool:
        code = "\n".join(cls._strip_matlab_comments(text))
        return _MATLAB_FUNCTIONTESTS_RE.search(code) is not None

    @staticmethod
    def _is_test_named_file(relative_path: str) -> bool:
        stem = PurePosixPath(_to_posix_rel_path(relative_path)).stem
        return bool(stem.startswith(("Test", "test_")) or stem.endswith(("Test", "Tests", "_test")) or stem.lower().endswith("tests"))

    def classify_symbol(
        self,
        symbol: "LanguageServerSymbol",
        relative_path: str,
        project_root: str,
        retriever: "LanguageServerSymbolRetriever",
        file_cache: dict[str, str],
    ) -> TestClassification | None:
        posix_rel = _to_posix_rel_path(relative_path)
        name_path = symbol.get_name_path()
        parts = [p for p in name_path.split("/") if p]

        if symbol.symbol_kind == SymbolKind.Class:
            if self._is_testcase_class_file(posix_rel, project_root, retriever, file_cache, class_symbol=symbol):
                return TestClassification(kind="unittest_class", test_symbol=name_path)
            return None

        if symbol.symbol_kind in (SymbolKind.Method, SymbolKind.Function):
            if self._is_testcase_class_file(posix_rel, project_root, retriever, file_cache):
                classdef_rel = self._resolve_classdef_rel_path(posix_rel, project_root)
                class_text = _read_text_cached(project_root, classdef_rel, file_cache)
                class_name = parts[0] if len(parts) >= 2 else (self._extract_classdef_superclasses(class_text)[0] or parts[0])
                method_line = symbol.location.line
                if classdef_rel == posix_rel and method_line is not None:
                    block_kind = self._enclosing_methods_block_kind(class_text, method_line)
                    if block_kind == "test":
                        return TestClassification(kind="unittest_method", test_symbol=name_path)
                    if block_kind == "setup_teardown":
                        return TestClassification(kind="unittest_class", test_symbol=class_name)
                    # Non-(Test) helper method inside a TestCase class: let BFS follow callers into (Test) methods.
                    return None
                # External @Class/method.m file: inspect prototype in Class.m if present, else fall back to test naming.
                if _MATLAB_TEST_NAME_RE.match(symbol.name):
                    return TestClassification(kind="unittest_method", test_symbol=f"{class_name}/{symbol.name}")
                return None

            text = _read_text_cached(project_root, posix_rel, file_cache)
            if self._is_functiontests_file(text):
                # Primary function or local test* / *Test function
                if len(parts) == 1 or _MATLAB_TEST_NAME_RE.match(symbol.name):
                    return TestClassification(kind="function_test", test_symbol=name_path)
                return None

            if self._is_test_named_file(posix_rel) and _MATLAB_TEST_NAME_RE.match(symbol.name):
                return TestClassification(kind="test_file", test_symbol=name_path)
            return None

        if symbol.symbol_kind in (SymbolKind.File, SymbolKind.Module):
            return self.classify_file(posix_rel, project_root, file_cache)
        return None

    def classify_file(
        self,
        relative_path: str,
        project_root: str,
        file_cache: dict[str, str],
    ) -> TestClassification | None:
        posix_rel = _to_posix_rel_path(relative_path)
        text = _read_text_cached(project_root, posix_rel, file_cache)
        class_name, supers = self._extract_classdef_superclasses(text)
        if class_name is not None and any(_MATLAB_TESTCASE_SUPER_RE.search(s) for s in supers):
            return TestClassification(kind="unittest_class", test_symbol=class_name)
        if self._is_functiontests_file(text):
            return TestClassification(kind="function_test", test_symbol=None)
        if self._is_test_named_file(posix_rel):
            return TestClassification(kind="test_file", test_symbol=None)
        return None

    @staticmethod
    def _matlab_quote(value: str) -> str:
        return "'" + value.replace("'", "''") + "'"

    def format_suggested_command(self, targets: Sequence[ImpactedTestTarget], project_root: str) -> str | None:
        del project_root
        if not targets:
            return None
        files_ordered: list[str] = []
        seen_files: set[str] = set()
        methods_only = True
        procedures: list[str] = []
        seen_procs: set[str] = set()

        for target in targets:
            rel = _to_posix_rel_path(target.relative_path)
            if rel not in seen_files:
                seen_files.add(rel)
                files_ordered.append(rel)
            if target.test_kind == "unittest_method" and target.test_symbol:
                proc = target.test_symbol.split("/")[-1]
                if proc not in seen_procs:
                    seen_procs.add(proc)
                    procedures.append(proc)
            else:
                methods_only = False

        if len(files_ordered) == 1:
            files_expr = self._matlab_quote(files_ordered[0])
        else:
            files_expr = "{" + ", ".join(self._matlab_quote(f) for f in files_ordered) + "}"

        if methods_only and procedures:
            if len(procedures) == 1:
                proc_expr = self._matlab_quote(procedures[0])
            else:
                proc_expr = "{" + ", ".join(self._matlab_quote(p) for p in procedures) + "}"
            return f"matlab -batch \"runtests({files_expr}, 'ProcedureName', {proc_expr})\""

        return f'matlab -batch "runtests({files_expr})"'


class PythonTestClassifier(TestClassifier):
    """Detects pytest/unittest test files, classes, and test functions/methods."""

    def supports_path(self, relative_path: str) -> bool:
        return _to_posix_rel_path(relative_path).lower().endswith(".py")

    @staticmethod
    def _is_test_file(relative_path: str) -> bool:
        p = PurePosixPath(_to_posix_rel_path(relative_path))
        name = p.name
        return name.startswith("test_") or name.endswith("_test.py")

    def classify_symbol(
        self,
        symbol: "LanguageServerSymbol",
        relative_path: str,
        project_root: str,
        retriever: "LanguageServerSymbolRetriever",
        file_cache: dict[str, str],
    ) -> TestClassification | None:
        del project_root, retriever, file_cache
        posix_rel = _to_posix_rel_path(relative_path)
        if not self._is_test_file(posix_rel):
            return None
        name_path = symbol.get_name_path()
        if symbol.symbol_kind == SymbolKind.Class and symbol.name.startswith("Test"):
            return TestClassification(kind="unittest_class", test_symbol=name_path)
        if symbol.symbol_kind in (SymbolKind.Function, SymbolKind.Method) and symbol.name.startswith("test_"):
            kind: TestKind = "unittest_method" if "/" in name_path else "function_test"
            return TestClassification(kind=kind, test_symbol=name_path)
        if symbol.symbol_kind in (SymbolKind.File, SymbolKind.Module):
            return TestClassification(kind="test_file", test_symbol=None)
        return None

    def classify_file(
        self,
        relative_path: str,
        project_root: str,
        file_cache: dict[str, str],
    ) -> TestClassification | None:
        del project_root, file_cache
        if self._is_test_file(relative_path):
            return TestClassification(kind="test_file", test_symbol=None)
        return None

    def format_suggested_command(self, targets: Sequence[ImpactedTestTarget], project_root: str) -> str | None:
        del project_root
        if not targets:
            return None
        node_ids: list[str] = []
        seen: set[str] = set()
        for target in targets:
            rel = _to_posix_rel_path(target.relative_path)
            if target.test_symbol:
                node_id = f"{rel}::{target.test_symbol.replace('/', '::')}"
            else:
                node_id = rel
            if node_id not in seen:
                seen.add(node_id)
                node_ids.append(shlex.quote(node_id))
        return "pytest " + " ".join(node_ids)


class JsTsTestClassifier(TestClassifier):
    """Detects JS/TS ``*.test.*``, ``*.spec.*``, and ``__tests__/**`` test files."""

    _EXTS = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts")

    def supports_path(self, relative_path: str) -> bool:
        return _to_posix_rel_path(relative_path).lower().endswith(self._EXTS)

    @staticmethod
    def _is_test_file(relative_path: str) -> bool:
        p = PurePosixPath(_to_posix_rel_path(relative_path))
        lower_name = p.name.lower()
        if ".test." in lower_name or ".spec." in lower_name:
            return True
        return "__tests__" in p.parts

    def classify_symbol(
        self,
        symbol: "LanguageServerSymbol",
        relative_path: str,
        project_root: str,
        retriever: "LanguageServerSymbolRetriever",
        file_cache: dict[str, str],
    ) -> TestClassification | None:
        del symbol, project_root, retriever, file_cache
        if self._is_test_file(relative_path):
            return TestClassification(kind="test_file", test_symbol=None)
        return None

    def classify_file(
        self,
        relative_path: str,
        project_root: str,
        file_cache: dict[str, str],
    ) -> TestClassification | None:
        del project_root, file_cache
        if self._is_test_file(relative_path):
            return TestClassification(kind="test_file", test_symbol=None)
        return None

    def format_suggested_command(self, targets: Sequence[ImpactedTestTarget], project_root: str) -> str | None:
        if not targets:
            return None
        files = list(dict.fromkeys(_to_posix_rel_path(t.relative_path) for t in targets))
        quoted = " ".join(shlex.quote(f) for f in files)
        pkg_json = os.path.join(project_root, "package.json")
        if os.path.isfile(pkg_json):
            try:
                with open(pkg_json, encoding="utf-8", errors="replace") as f:
                    raw = f.read()
                if "vitest" in raw:
                    return f"npx vitest run {quoted}"
                if "jest" in raw:
                    return f"npx jest {quoted}"
                if "mocha" in raw:
                    return f"npx mocha {quoted}"
            except OSError:
                pass
        return None


class DefaultTestClassifier(TestClassifier):
    """Fallback classifier for Go, Rust, Java, Kotlin, C#, and generic ``*Test.*`` files."""

    def supports_path(self, relative_path: str) -> bool:
        del relative_path
        return True

    @staticmethod
    def _is_test_file(relative_path: str) -> bool:
        p = PurePosixPath(_to_posix_rel_path(relative_path))
        name = p.name
        stem = p.stem
        if name.endswith(("_test.go", "_test.rs")):
            return True
        if p.suffix == ".rs" and "tests" in p.parts:
            return True
        return stem.endswith(("Test", "Tests", "Spec")) or stem.startswith("Test")

    def classify_symbol(
        self,
        symbol: "LanguageServerSymbol",
        relative_path: str,
        project_root: str,
        retriever: "LanguageServerSymbolRetriever",
        file_cache: dict[str, str],
    ) -> TestClassification | None:
        del project_root, retriever, file_cache
        posix_rel = _to_posix_rel_path(relative_path)
        if not self._is_test_file(posix_rel):
            return None
        name_path = symbol.get_name_path()
        if posix_rel.endswith("_test.go") and symbol.symbol_kind == SymbolKind.Function and symbol.name.startswith("Test"):
            return TestClassification(kind="function_test", test_symbol=name_path)
        if symbol.symbol_kind == SymbolKind.Class:
            return TestClassification(kind="unittest_class", test_symbol=name_path)
        if symbol.symbol_kind in (SymbolKind.Method, SymbolKind.Function) and symbol.name.lower().startswith("test"):
            kind: TestKind = "unittest_method" if "/" in name_path else "function_test"
            return TestClassification(kind=kind, test_symbol=name_path)
        if symbol.symbol_kind in (SymbolKind.File, SymbolKind.Module):
            return TestClassification(kind="test_file", test_symbol=None)
        return None

    def classify_file(
        self,
        relative_path: str,
        project_root: str,
        file_cache: dict[str, str],
    ) -> TestClassification | None:
        del project_root, file_cache
        if self._is_test_file(relative_path):
            return TestClassification(kind="test_file", test_symbol=None)
        return None

    def format_suggested_command(self, targets: Sequence[ImpactedTestTarget], project_root: str) -> str | None:
        del project_root
        if not targets:
            return None
        if all(t.relative_path.endswith("_test.go") for t in targets):
            pkgs = list(dict.fromkeys("./" + str(PurePosixPath(_to_posix_rel_path(t.relative_path)).parent).lstrip(".") for t in targets))
            cleaned_pkgs = ["./" if p in ("./", "./.") else p for p in pkgs]
            return "go test " + " ".join(shlex.quote(p) for p in cleaned_pkgs)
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
    def _validate_str_sequence(param_name: str, value: Sequence[str] | None) -> list[str] | None:
        if value is None:
            return None
        if isinstance(value, str):
            raise ValueError(f"{param_name} must be a list/sequence of strings, not a single string.")
        items = list(value)
        for item in items:
            if not isinstance(item, str) or not item.strip():
                raise ValueError(f"Each entry in {param_name} must be a non-empty string.")
        return items

    def _discover_git_modified_paths(self) -> list[str]:
        try:
            proc = subprocess.run(
                ["git", "-C", self._project.project_root, "status", "--porcelain", "--untracked-files=no", "-z"],
                capture_output=True,
                check=False,
                timeout=15,
            )
        except OSError as exc:
            raise ValueError(f"Failed to invoke git for from_git_diff=True: {exc}") from exc
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise ValueError(f"git status failed for from_git_diff=True: {err or f'exit code {proc.returncode}'}")

        raw = proc.stdout.decode("utf-8", errors="replace")
        entries = raw.split("\0")
        paths: list[str] = []
        idx = 0
        while idx < len(entries):
            entry = entries[idx]
            idx += 1
            if len(entry) < 4:
                continue
            status_xy = entry[:2]
            rel_path = entry[3:]
            # Rename/copy entries are followed by an extra NUL-terminated original path in porcelain -z.
            if status_xy[0] in ("R", "C") or status_xy[1] in ("R", "C"):
                idx += 1
            # Skip pure deletions (file no longer exists on disk).
            if status_xy[0] == "D" or status_xy[1] == "D":
                continue
            posix_rel = _to_posix_rel_path(rel_path)
            abs_path = os.path.join(self._project.project_root, posix_rel)
            if not os.path.isfile(abs_path):
                continue
            if self._project.is_ignored_path(posix_rel):
                continue
            if not self._retriever.can_analyze_file(posix_rel):
                continue
            if posix_rel not in paths:
                paths.append(posix_rel)
        return paths

    def _validate_explicit_path(self, relative_path: str) -> str:
        self._project.validate_relative_path(relative_path, require_not_ignored=True)
        abs_path = os.path.join(self._project.project_root, relative_path)
        if not os.path.isfile(abs_path):
            raise FileNotFoundError(f"File not found: {relative_path}")
        if not self._retriever.can_analyze_file(relative_path):
            raise ValueError(f"No configured language server supports this file: {relative_path}")
        return _to_posix_rel_path(relative_path)

    @staticmethod
    def _collect_file_seed_symbols(top_level_symbols: Iterable["LanguageServerSymbol"]) -> list["LanguageServerSymbol"]:
        seeds: list[LanguageServerSymbol] = []
        seen_keys: set[tuple[str, int | None, int | None]] = set()
        for sym in top_level_symbols:
            stack = [sym]
            while stack:
                current = stack.pop(0)
                if current.symbol_kind in _SEEDABLE_SYMBOL_KINDS and not current.is_low_level():
                    key = (current.get_name_path(), current.location.line, current.location.column)
                    if key not in seen_keys:
                        seen_keys.add(key)
                        seeds.append(current)
                if current.symbol_kind in (SymbolKind.Class, SymbolKind.Interface, SymbolKind.Struct, SymbolKind.Module):
                    stack.extend(current.iter_children())
        return seeds

    @staticmethod
    def _symbol_key(symbol: "LanguageServerSymbol", relative_path: str) -> tuple[str, str, int | None, int | None]:
        return (_to_posix_rel_path(relative_path), symbol.get_name_path(), symbol.location.line, symbol.location.column)

    @staticmethod
    def _format_ref_coverage_reason(coverage: object) -> str:
        # Read structured diagnostic fields cleanly from ReferenceCoverage / ImplementationCoverage
        for attr in ("unsupported_reason", "partial_reason", "reason"):
            val = getattr(coverage, attr, None)
            if val:
                return str(val)
        parts: list[str] = []
        unresolved = getattr(coverage, "unresolved_candidates", ()) or ()
        if unresolved:
            parts.append(f"{len(unresolved)} unresolved candidate site(s)")
        unresolved_owners = getattr(coverage, "unresolved_owners", ()) or ()
        if unresolved_owners:
            parts.append(f"{len(unresolved_owners)} unresolved owner site(s)")
        unresolved_supers = getattr(coverage, "unresolved_superclasses", ()) or ()
        if unresolved_supers:
            parts.append(f"{len(unresolved_supers)} unresolved superclass(es)")
        causes = getattr(coverage, "coverage_causes", ()) or ()
        if causes:
            parts.append(f"{len(causes)} coverage limitation(s)")
        dropped = getattr(coverage, "dropped_locations", ()) or ()
        if dropped:
            parts.append(f"{len(dropped)} dropped location(s)")
        if parts:
            return "; ".join(parts)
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
        :param from_git_diff: if True and ``relative_paths`` is omitted, discover modified tracked files
            via ``git status``.
        :param max_depth: maximum reverse BFS hops from seed symbols (0..12).
        :param max_nodes: maximum distinct symbols visited during BFS (1..1024).
        :return: tri-state :class:`ImpactedTestsResult`.
        """
        if not isinstance(max_depth, int) or max_depth < 0 or max_depth > self.MAX_ALLOWED_DEPTH:
            raise ValueError(f"max_depth must be an integer between 0 and {self.MAX_ALLOWED_DEPTH}, got {max_depth!r}.")
        if not isinstance(max_nodes, int) or max_nodes < 1 or max_nodes > self.MAX_ALLOWED_NODES:
            raise ValueError(f"max_nodes must be an integer between 1 and {self.MAX_ALLOWED_NODES}, got {max_nodes!r}.")

        validated_paths = self._validate_str_sequence("relative_paths", relative_paths)
        validated_names = self._validate_str_sequence("name_paths", name_paths)

        if from_git_diff:
            if validated_paths:
                raise ValueError("Pass either relative_paths or from_git_diff=True, not both.")
            if validated_names:
                raise ValueError("name_paths cannot be combined with from_git_diff=True; pass explicit relative_paths.")
            target_paths = self._discover_git_modified_paths()
            if not target_paths:
                return ImpactedTestsResult(
                    status="complete",
                    seed_symbols=(),
                    impacted_tests=(),
                    frontier_gaps=(),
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

        file_cache: dict[str, str] = {}
        frontier_gaps: list[TestImpactGap] = []
        seen_gaps: set[tuple[TestImpactGapKind, str, str, str]] = set()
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

        # 1. Resolve initial seed symbols
        for rel_path, maybe_name_path in seed_specs:
            if maybe_name_path is not None:
                matched = self._retriever.find(maybe_name_path, substring_matching=False, within_relative_path=rel_path)
                if not matched:
                    add_gap(
                        "unresolved_seed",
                        _symbol_label(rel_path, maybe_name_path),
                        rel_path,
                        f"No symbol matching {maybe_name_path!r} found in {rel_path}.",
                    )
                    continue
                resolved_symbols = matched
            else:
                overview = self._retriever.get_symbol_overview_with_status(rel_path, depth=1)
                resolved_symbols = self._collect_file_seed_symbols(overview.symbols)
                if not resolved_symbols:
                    clf = self._classifiers.for_path(rel_path)
                    file_cls = clf.classify_file(rel_path, self._project.project_root, file_cache)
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
                    break
                visited.add(sym_key)
                label = _symbol_label(sym_rel, sym.get_name_path())
                seed_labels.append(label)
                queue.append((sym, sym_rel, 0, (label,)))

        if not seed_labels and not impacted_by_key:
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
                return
            caller_rel = _to_posix_rel_path(raw_rel)
            if self._project.is_ignored_path(caller_rel):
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

            classification = clf.classify_symbol(sym, sym_rel, self._project.project_root, self._retriever, file_cache)
            if classification is not None:
                self._record_impacted(
                    impacted_by_key,
                    relative_path=sym_rel,
                    classification=classification,
                    distance=depth,
                    call_chain=chain,
                )
                # If a TestCase base class (or its setup/teardown) changed, still propagate to its concrete subclasses!
                if classification.kind == "unittest_class" and depth < max_depth:
                    class_sym: LanguageServerSymbol | None = sym if sym.symbol_kind == SymbolKind.Class else None
                    if class_sym is None and classification.test_symbol:
                        matched_cls = self._retriever.find(
                            classification.test_symbol, substring_matching=False, within_relative_path=sym_rel
                        )
                        class_sym = next((c for c in matched_cls if c.symbol_kind == SymbolKind.Class), None)
                    if class_sym is not None:
                        self._expand_subtypes_or_implementations(
                            class_sym, sym_rel, sym_label, chain, depth, add_gap, enqueue_caller, subclasses_only=True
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

            if not sym.location.has_position_in_file():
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
            lang_server = self._retriever.get_language_server(sym_rel)
            if (
                lang_server.get_authoritative_navigation() is None
                and sym.symbol_kind in _CALL_HIERARCHY_KINDS
                and lang_server.supports_call_hierarchy() is True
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
            for impl_sym in impl_res.symbols:
                enqueue_caller(impl_sym, chain, depth + 1, sym_label, sym_rel)
        elif (
            subclasses_only or sym.symbol_kind in (SymbolKind.Class, SymbolKind.Interface)
        ) and lang_server.supports_type_hierarchy_request_for_server() is True:
            subtypes, th_supported = self._retriever._find_subtype_symbols_by_location_with_status(
                sym.location, include_body=False, include_kinds=None, exclude_kinds=None
            )
            if th_supported:
                for sub_sym in subtypes:
                    enqueue_caller(sub_sym, chain, depth + 1, sym_label, sym_rel)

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
        abs_path = PathUtils.uri_to_path(uri)
        try:
            rel_path = os.path.relpath(abs_path, lang_server.repository_root_path)
        except ValueError:
            return None
        if rel_path.startswith("..") or os.path.isabs(rel_path):
            return None
        rel_path = _to_posix_rel_path(rel_path)
        if lang_server.is_ignored_path(rel_path) or self._project.is_ignored_path(rel_path):
            return None
        start = sel.get("start")
        if not isinstance(start, dict):
            return None
        line = int(start.get("line", 0))
        col = int(start.get("character", 0))
        resolved = lang_server._request_symbol_at_location(rel_path, line, col, include_body=False)
        if resolved is not None:
            return LanguageServerSymbol(resolved)
        return None
