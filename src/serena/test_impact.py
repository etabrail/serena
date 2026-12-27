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
from solidlsp.test_impact import (
    AuthoritativeTestImpact,
    AuthoritativeTestImpactGapCode,
    AuthoritativeTestImpactLimitation,
    AuthoritativeTestImpactResult,
    AuthoritativeTestImpactSelection,
    TestImpactSeedSpec,
)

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

_UNSAFE_BATCH_CHARS_RE = re.compile(r'["$`%!\\\r\n\x00]')
_UNSAFE_CTRL_CHARS_RE = re.compile(r"[\r\n\x00]")
_UNSAFE_WIN_SHELL_CHARS_RE = re.compile(r'["%!`$;|&<>^\\\r\n\x00]')
_NON_SOURCE_MATLAB_SUFFIXES = (".mlx", ".mlapp")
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

_SERVER_GAP_CODE_TO_KIND: dict[AuthoritativeTestImpactGapCode, TestImpactGapKind] = {
    "unresolved_seed": "unresolved_seed",
    "no_symbols_in_file": "no_symbols_in_file",
    "unsupported_script": "unsupported_symbol",
    "unsupported_symbol": "unsupported_symbol",
    "max_depth_reached": "max_depth_reached",
    "max_nodes_reached": "max_nodes_reached",
    "unsupported_implementation": "partial_implementations",
    "unresolved_superclass": "partial_implementations",
    "hierarchy_cycle": "partial_implementations",
    "unknown_hierarchy_legality": "partial_implementations",
    "unverified_implementation": "partial_implementations",
    "seed_failed": "partial_references",
    "seed_skipped_size_limit": "partial_references",
    "unknown_class_attribute": "partial_references",
    "unknown_member_attribute": "partial_references",
    "unresolved_function_test_dispatch": "partial_references",
    "unresolved_candidate": "partial_references",
    "unresolved_owner": "partial_references",
}

_SERVER_LIMITATION_MESSAGES: dict[AuthoritativeTestImpactLimitation, tuple[TestImpactGapKind, str]] = {
    "workspace_discovery": ("partial_references", "MATLAB workspace discovery was incomplete."),
    "release_unavailable": (
        "partial_references",
        "The MATLAB release is unknown or older than R2026a, so import resolution could not be verified.",
    ),
    "unverified_implementation": ("partial_implementations", "One or more MATLAB implementation declarations could not be verified."),
    "indexing_failed": ("partial_references", "MATLAB workspace indexing failed before completing analysis."),
    "indexing_timeout": ("partial_references", "MATLAB workspace indexing timed out before completing analysis."),
}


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


def _quote_cli_arg(value: str) -> str | None:
    if not value or _UNSAFE_CTRL_CHARS_RE.search(value):
        return None
    if os.name == "nt":
        if _UNSAFE_WIN_SHELL_CHARS_RE.search(value):
            return None
        if any(ch in value for ch in " \t()'"):
            return f'"{value}"'
        return value
    return shlex.quote(value)


def _join_cli_args(values: Sequence[str]) -> str | None:
    quoted: list[str] = []
    for value in values:
        item = _quote_cli_arg(value)
        if item is None:
            return None
        quoted.append(item)
    return " ".join(quoted)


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
    runnable: bool = True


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


class MatlabTestCommandFormatter:
    """
    Formats process-isolated ``matlab -batch`` commands for admitted MATLAB test targets.

    Relies exclusively on the server-provided ``relative_path``, ``test_kind``, ``test_symbol``,
    and ``runnable`` flag with zero filesystem reads.
    """

    @staticmethod
    def supports_path(relative_path: str) -> bool:
        return _to_posix_rel_path(relative_path).lower().endswith(".m")

    @staticmethod
    def _matlab_quote(value: str) -> str | None:
        if _UNSAFE_BATCH_CHARS_RE.search(value):
            return None
        return "'" + value.replace("'", "''") + "'"

    def format_suggested_command(self, targets: Sequence[ImpactedTestTarget]) -> str | None:
        if not targets:
            return None
        per_file_whole: dict[str, bool] = {}
        per_file_procs: dict[str, list[str]] = {}
        file_order: list[str] = []

        for target in targets:
            if not target.runnable:
                continue
            rel = _to_posix_rel_path(target.relative_path)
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

        # Multiple files with isolated procedures -> exact per-file TestSuite.fromFile array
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

        # pytest collects test* functions at module scope and inside nested Test* classes
        containers = parts[:-1]
        in_test_scope = all(name.startswith("Test") for name in containers)
        if symbol.symbol_kind == SymbolKind.Class and symbol.name.startswith("Test") and in_test_scope:
            return TestClassification(kind="unittest_class", test_symbol="/".join(parts))
        if symbol.symbol_kind in (SymbolKind.Function, SymbolKind.Method):
            if symbol.name in _PYTHON_LIFECYCLE_HOOKS:
                if containers and in_test_scope:
                    return TestClassification(kind="unittest_class", test_symbol="/".join(containers))
                return TestClassification(kind="test_file", test_symbol=None)
            if in_test_scope and symbol.name.startswith("test"):
                return TestClassification(kind="unittest_method" if containers else "function_test", test_symbol="/".join(parts))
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
        runnable_targets = [t for t in targets if t.runnable]
        if not runnable_targets:
            return None
        raw_nodes: list[str] = []
        for target in runnable_targets:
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
        joined = _join_cli_args(filtered)
        return f"pytest {joined}" if joined is not None else None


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
        runnable_targets = [t for t in targets if t.runnable]
        if not runnable_targets:
            return None
        files = list(dict.fromkeys(_to_posix_rel_path(t.relative_path) for t in runnable_targets))
        quoted = _join_cli_args(files)
        if quoted is None:
            return None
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
        runnable_targets = [t for t in targets if t.runnable]
        if not runnable_targets:
            return None
        if all(t.relative_path.endswith("_test.go") for t in runnable_targets):
            pkgs: list[str] = []
            for t in runnable_targets:
                parent_str = str(PurePosixPath(_to_posix_rel_path(t.relative_path)).parent)
                pkg = "./" if parent_str == "." else f"./{parent_str}"
                if pkg not in pkgs:
                    pkgs.append(pkg)
            joined_pkgs = _join_cli_args(pkgs)
            return f"go test {joined_pkgs}" if joined_pkgs is not None else None
        if all(t.relative_path.endswith(".rs") for t in runnable_targets):
            if len(runnable_targets) == 1:
                t0 = runnable_targets[0]
                p0 = PurePosixPath(_to_posix_rel_path(t0.relative_path))
                is_int_test = "tests" in p0.parts and p0.parent.name == "tests"
                flt = "::".join(part for part in (t0.test_symbol or "").split("/") if part)
                if is_int_test and flt:
                    q_stem = _quote_cli_arg(p0.stem)
                    q_flt = _quote_cli_arg(flt)
                    return f"cargo test --test {q_stem} {q_flt}" if (q_stem is not None and q_flt is not None) else None
                if is_int_test:
                    q_stem = _quote_cli_arg(p0.stem)
                    return f"cargo test --test {q_stem}" if q_stem is not None else None
                if flt:
                    q_flt = _quote_cli_arg(flt)
                    return f"cargo test {q_flt}" if q_flt is not None else None
            return "cargo test"
        return None


class TestClassifierRegistry:
    """Routes paths to language-specific ``TestClassifier`` strategies for generic traversal backends."""

    __test__ = False

    def __init__(self, classifiers: Sequence[TestClassifier] | None = None) -> None:
        self._classifiers: tuple[TestClassifier, ...] = (
            tuple(classifiers)
            if classifiers is not None
            else (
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

    def format_suggested_command(
        self,
        targets: Sequence[ImpactedTestTarget],
        project_root: str,
        *,
        authoritative_paths: set[str],
        matlab_formatter: MatlabTestCommandFormatter | None = None,
    ) -> str | None:
        """Return one command for all runnable targets when each group has a runner."""
        if not targets:
            return None
        formatter = matlab_formatter or MatlabTestCommandFormatter()
        grouped: dict[MatlabTestCommandFormatter | TestClassifier, list[ImpactedTestTarget]] = {}
        for target in targets:
            if not target.runnable:
                continue
            if target.relative_path in authoritative_paths and formatter.supports_path(target.relative_path):
                grouped.setdefault(formatter, []).append(target)
            else:
                clf = self.for_path(target.relative_path)
                grouped.setdefault(clf, []).append(target)
        commands: list[str] = []
        for strategy, group_targets in grouped.items():
            if isinstance(strategy, MatlabTestCommandFormatter):
                cmd = strategy.format_suggested_command(group_targets)
            else:
                cmd = strategy.format_suggested_command(group_targets, project_root)
            if not cmd:
                return None
            commands.append(cmd)
        return " && ".join(commands) if commands else None


@dataclass
class _ServerSeedGroup:
    """Seeds coalesced for one language server in first-seed order."""

    lang_server: "SolidLanguageServer"
    provider: AuthoritativeTestImpact | None
    seeds: list[tuple[str, str | None]]


class TestImpactAnalyzer:
    """
    Computes statically impacted tests via server-owned authoritative test-impact resolution
    (when provided by the language server, such as MATLAB) or bounded reverse caller/subtype BFS
    for generic LSP backends, with strict tri-state epistemic completeness reporting.
    Never executes user tests.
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
        matlab_formatter: MatlabTestCommandFormatter | None = None,
    ) -> None:
        self._project = project
        self._retriever = symbol_retriever
        self._classifiers = classifiers or TestClassifierRegistry()
        self._matlab_formatter = matlab_formatter or MatlabTestCommandFormatter()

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
        git_safe_flags = ["-c", "core.fsmonitor=false", "-c", "core.hooksPath=", "-c", "diff.external=", "-c", "core.pager=cat"]
        try:
            top_proc = subprocess.run(
                ["git", *git_safe_flags, "-C", self._project.project_root, "rev-parse", "--show-toplevel"],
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
                ["git", *git_safe_flags, "-C", str(git_root), "status", "--porcelain", "--untracked-files=normal", "-z"],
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
            if not self._project.is_path_in_project(abs_path):
                gaps.append(
                    TestImpactGap(
                        kind="untraceable_git_change",
                        symbol=_symbol_label(posix_rel, "<untrusted-path>"),
                        relative_path=posix_rel,
                        reason=f"Modified tracked path '{posix_rel}' resolves outside the project trust boundary and cannot be analyzed.",
                    )
                )
                continue
            if not os.path.isfile(abs_path):
                if not self._project.is_ignored_path(posix_rel, is_file=False):
                    gaps.append(
                        TestImpactGap(
                            kind="untraceable_git_change",
                            symbol=_symbol_label(posix_rel, "<non-file>"),
                            relative_path=posix_rel,
                            reason=f"Modified tracked non-file path '{posix_rel}' (such as a submodule or directory symlink) cannot be statically traced.",
                        )
                    )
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

    @staticmethod
    def _record_impacted(
        impacted_by_key: dict[tuple[str, str | None, bool], ImpactedTestTarget],
        *,
        relative_path: str,
        test_symbol: str | None,
        test_kind: TestKind,
        distance: int,
        call_chain: tuple[str, ...],
        runnable: bool = True,
    ) -> None:
        posix_rel = _to_posix_rel_path(relative_path)
        key = (posix_rel, test_symbol, runnable)
        existing = impacted_by_key.get(key)
        if existing is None or distance < existing.distance:
            impacted_by_key[key] = ImpactedTestTarget(
                relative_path=posix_rel,
                test_symbol=test_symbol,
                test_kind=test_kind,
                distance=distance,
                call_chain=call_chain,
                runnable=runnable,
            )

    @staticmethod
    def _project_server_selection(sel: AuthoritativeTestImpactSelection) -> tuple[str, str | None, TestKind, int, tuple[str, ...], bool]:
        rel_path = _to_posix_rel_path(sel.suite.relative_path)
        call_chain = tuple(_symbol_label(ent.relative_path, ent.name_path) for ent in sel.chain)
        distance = len(sel.chain) - 1
        if sel.kind == "unittest_method":
            test_symbol: str | None = f"{sel.suite.name_path}/{sel.procedure}"
        elif sel.kind == "unittest_class":
            test_symbol = sel.suite.name_path
        else:
            # file selections can end at a fixture such as setupOnce
            test_symbol = None
        return rel_path, test_symbol, sel.kind, distance, call_chain, sel.runnable

    def _project_authoritative_result(
        self,
        res: AuthoritativeTestImpactResult,
        group_seeds: Sequence[tuple[str, str | None]],
        *,
        seed_labels: list[str],
        seen_seed_labels: set[str],
        impacted_by_key: dict[tuple[str, str | None, bool], ImpactedTestTarget],
        add_gap: Callable[[TestImpactGapKind, str, str, str], None],
    ) -> None:
        for sr in res.seed_results:
            for root in sr.roots:
                label = _symbol_label(root.relative_path, root.name_path)
                if label not in seen_seed_labels:
                    seen_seed_labels.add(label)
                    seed_labels.append(label)

        if res.omitted_roots_count > 0:
            add_gap(
                "partial_references",
                "<omitted>",
                "",
                f"Omitted {res.omitted_roots_count} seed root(s) outside project admission rules.",
            )

        if res.omitted_selections_count > 0:
            add_gap(
                "partial_references",
                "<omitted>",
                "",
                f"Omitted {res.omitted_selections_count} impacted test selection(s) referencing excluded files.",
            )

        for sel in res.selections:
            rel_path, test_symbol, test_kind, distance, call_chain, runnable = self._project_server_selection(sel)
            self._record_impacted(
                impacted_by_key,
                relative_path=rel_path,
                test_symbol=test_symbol,
                test_kind=test_kind,
                distance=distance,
                call_chain=call_chain,
                runnable=runnable,
            )

        for gap in res.gaps:
            kind = _SERVER_GAP_CODE_TO_KIND[gap.code]
            if gap.entity is not None:
                sym_label = _symbol_label(gap.entity.relative_path, gap.entity.name_path)
                gap_rel = gap.entity.relative_path
            elif gap.seed_index is not None:
                seed_rel, seed_name = group_seeds[gap.seed_index]
                fallback_name = "<script>" if gap.code == "unsupported_script" else "<file>"
                sym_label = _symbol_label(seed_rel, seed_name or fallback_name)
                gap_rel = seed_rel
            elif gap.relative_path is not None:
                sym_label = _symbol_label(gap.relative_path, f"<{gap.code}>")
                gap_rel = gap.relative_path
            else:
                sym_label = "<omitted>"
                gap_rel = ""
            add_gap(kind, sym_label, gap_rel, gap.reason)

        for lim in res.limitations:
            lim_kind, lim_reason = _SERVER_LIMITATION_MESSAGES[lim]
            add_gap(lim_kind, "<workspace>", "", lim_reason)

        for failed_rel in res.failed_files:
            add_gap(
                "partial_references", _symbol_label(failed_rel, "<failed>"), failed_rel, f"Workspace file '{failed_rel}' failed to index."
            )

        for skipped_rel in res.skipped_files:
            add_gap(
                "partial_references",
                _symbol_label(skipped_rel, "<skipped>"),
                skipped_rel,
                f"Workspace file '{skipped_rel}' exceeded the MATLAB analysis size limit.",
            )

        for dropped in res.dropped_diagnostics:
            add_gap(
                "partial_references",
                "<omitted>",
                "",
                f"Omitted diagnostic in {dropped.kind} ({dropped.reason}).",
            )

    def _run_generic_group(
        self,
        group_seeds: Sequence[tuple[str, str | None]],
        *,
        max_depth: int,
        remaining_budget: int,
        encoding: str,
        file_cache: dict[str, str],
        noted_best_effort_backends: set[str],
        seed_labels: list[str],
        seen_seed_labels: set[str],
        impacted_by_key: dict[tuple[str, str | None, bool], ImpactedTestTarget],
        add_gap: Callable[[TestImpactGapKind, str, str, str], None],
    ) -> tuple[int, int, bool, bool]:
        """Run generic LSP reverse-BFS traversal for non-authoritative language servers."""
        queue: deque[tuple[LanguageServerSymbol, str, int, tuple[str, ...]]] = deque()
        visited: set[tuple[str, str, int | None, int | None]] = set()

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

        hit_seed_node_cap = False
        all_seed_queries_unsupported = True
        saw_any_seed_query = False
        had_seed_partial = False

        for rel_path, maybe_name_path in dict.fromkeys(group_seeds):
            if hit_seed_node_cap:
                add_gap(
                    "max_nodes_reached",
                    _symbol_label(rel_path, maybe_name_path or "<file>"),
                    rel_path,
                    "Reached max_nodes budget while seeding symbols.",
                )
                continue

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
                    had_seed_partial = True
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
                    had_seed_partial = True
                    add_gap(
                        "partial_references",
                        _symbol_label(rel_path, "<file>"),
                        rel_path,
                        self._format_ref_coverage_reason(overview.coverage),
                    )
                resolved_symbols = self._collect_file_seed_symbols(overview.symbols)
                if not resolved_symbols:
                    clf = self._classifiers.for_path(rel_path)
                    file_cls = clf.classify_file(rel_path, self._project.project_root, file_cache, encoding)
                    if file_cls is not None:
                        label = _symbol_label(rel_path, "<file>")
                        if label not in seen_seed_labels:
                            seen_seed_labels.add(label)
                            seed_labels.append(label)
                        note_if_non_authoritative(self._retriever.get_language_server(rel_path), label, rel_path)
                        self._record_impacted(
                            impacted_by_key,
                            relative_path=rel_path,
                            test_symbol=file_cls.test_symbol,
                            test_kind=file_cls.kind,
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
                if len(visited) >= remaining_budget:
                    add_gap(
                        "max_nodes_reached",
                        _symbol_label(sym_rel, sym.get_name_path()),
                        sym_rel,
                        "Reached max_nodes budget while seeding symbols.",
                    )
                    hit_seed_node_cap = True
                    break
                visited.add(sym_key)
                label = _symbol_label(sym_rel, sym.get_name_path())
                if label not in seen_seed_labels:
                    seen_seed_labels.add(label)
                    seed_labels.append(label)
                queue.append((sym, sym_rel, 0, (label,)))

        if saw_any_seed_query and all_seed_queries_unsupported:
            return 0, 0, True, False

        analyzed_non_test_count = 0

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
            if len(visited) >= remaining_budget:
                add_gap(
                    "max_nodes_reached",
                    source_label,
                    source_rel,
                    "Stopped reverse traversal at max_nodes budget.",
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
                    test_symbol=classification.test_symbol,
                    test_kind=classification.kind,
                    distance=depth,
                    call_chain=chain,
                )
                if classification.kind in ("unittest_class", "unittest_method"):
                    class_sym: LanguageServerSymbol | None = sym if sym.symbol_kind == SymbolKind.Class else None
                    class_rel = sym_rel
                    if class_sym is None and classification.test_symbol:
                        class_name = classification.test_symbol
                        if classification.kind == "unittest_method":
                            class_name = class_name.rsplit("/", 1)[0]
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

            if sym.symbol_kind in (SymbolKind.File, SymbolKind.Module):
                add_gap(
                    "unsupported_symbol",
                    sym_label,
                    sym_rel,
                    f"Non-test script/module symbol '{sym_label}' cannot be traced further by symbol position.",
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
                analyzed_non_test_count += 1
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
                    analyzed_non_test_count += 1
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

        return len(visited), analyzed_non_test_count, False, had_seed_partial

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
        :param max_nodes: maximum distinct symbols visited across all server groups (1..1024).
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

        frontier_gaps: list[TestImpactGap] = []
        seen_gaps: set[tuple[TestImpactGapKind, str, str, str]] = set()

        def add_gap(kind: TestImpactGapKind, symbol_label: str, rel_path: str, reason: str) -> None:
            key = (kind, symbol_label, _to_posix_rel_path(rel_path), reason)
            if key not in seen_gaps:
                seen_gaps.add(key)
                frontier_gaps.append(
                    TestImpactGap(kind=kind, symbol=symbol_label, relative_path=_to_posix_rel_path(rel_path), reason=reason)
                )

        for gg in git_gaps:
            add_gap(gg.kind, gg.symbol, gg.relative_path, gg.reason)

        # Route validated seeds by language server before requesting symbol overviews.
        # Intercept non-`.m` MATLAB files (`.mlx`, `.mlapp`) before binding or sending RPCs.
        groups_by_ls_id: dict[int, _ServerSeedGroup] = {}
        ordered_groups: list[_ServerSeedGroup] = []
        for rel_path, maybe_name_path in seed_specs:
            if rel_path.lower().endswith(_NON_SOURCE_MATLAB_SUFFIXES):
                add_gap(
                    "unsupported_symbol",
                    _symbol_label(rel_path, maybe_name_path or "<file>"),
                    rel_path,
                    f"MATLAB live/app file '{rel_path}' cannot be statically analyzed for test impact; only '.m' files are supported.",
                )
                continue
            lang_server = self._retriever.get_language_server(rel_path)
            ls_id = id(lang_server)
            group = groups_by_ls_id.get(ls_id)
            if group is None:
                provider = lang_server.get_authoritative_test_impact()
                group = _ServerSeedGroup(lang_server=lang_server, provider=provider, seeds=[])
                groups_by_ls_id[ls_id] = group
                ordered_groups.append(group)
            group.seeds.append((rel_path, maybe_name_path))

        encoding = self._project.project_config.encoding
        file_cache: dict[str, str] = {}
        noted_best_effort_backends: set[str] = set()
        impacted_by_key: dict[tuple[str, str | None, bool], ImpactedTestTarget] = {}
        authoritative_paths: set[str] = set()
        seed_labels: list[str] = []
        seen_seed_labels: set[str] = set()

        remaining_budget = max_nodes
        total_visited_count = 0
        total_analyzed_non_test_count = 0
        total_omitted_evidence = 0
        has_seed_blocking_partial = False
        executed_provider_groups = 0
        unsupported_provider_groups = 0
        unsupported_provider_reasons: list[str] = []

        for group in ordered_groups:
            if remaining_budget <= 0:
                for rel_path, maybe_name_path in group.seeds:
                    add_gap(
                        "max_nodes_reached",
                        _symbol_label(rel_path, maybe_name_path or "<file>"),
                        rel_path,
                        f"Skipped analysis after exhausting shared max_nodes={max_nodes} budget in an earlier language group.",
                    )
                continue

            executed_provider_groups += 1
            if group.provider is not None:
                req_seeds = [TestImpactSeedSpec(relative_path=rel, name_path=np) for rel, np in group.seeds]
                auth_res = group.provider.resolve_test_impact(req_seeds, max_depth=max_depth, max_nodes=remaining_budget)
                if auth_res.outcome == "unsupported":
                    unsupported_provider_groups += 1
                    reason = auth_res.unsupported_reason or "Server test-impact analysis is unsupported."
                    unsupported_provider_reasons.append(reason)
                    for rel_path, maybe_name_path in group.seeds:
                        add_gap("unsupported_symbol", _symbol_label(rel_path, maybe_name_path or "<file>"), rel_path, reason)
                    continue

                total_visited_count += auth_res.visited_symbol_count
                remaining_budget = max(0, remaining_budget - auth_res.visited_symbol_count)
                total_analyzed_non_test_count += auth_res.analyzed_non_test_count
                total_omitted_evidence += auth_res.omitted_roots_count + auth_res.omitted_selections_count
                if any(lim in ("indexing_failed", "indexing_timeout") for lim in auth_res.limitations) or any(
                    g.code in ("seed_failed", "seed_skipped_size_limit") for g in auth_res.gaps
                ):
                    has_seed_blocking_partial = True
                authoritative_paths.update(_to_posix_rel_path(sel.suite.relative_path) for sel in auth_res.selections)
                self._project_authoritative_result(
                    auth_res,
                    group.seeds,
                    seed_labels=seed_labels,
                    seen_seed_labels=seen_seed_labels,
                    impacted_by_key=impacted_by_key,
                    add_gap=add_gap,
                )
            else:
                visited_n, analyzed_n, all_unsup, seed_partial = self._run_generic_group(
                    group.seeds,
                    max_depth=max_depth,
                    remaining_budget=remaining_budget,
                    encoding=encoding,
                    file_cache=file_cache,
                    noted_best_effort_backends=noted_best_effort_backends,
                    seed_labels=seed_labels,
                    seen_seed_labels=seen_seed_labels,
                    impacted_by_key=impacted_by_key,
                    add_gap=add_gap,
                )
                if all_unsup:
                    unsupported_provider_groups += 1
                    unsupported_provider_reasons.append(frontier_gaps[0].reason if frontier_gaps else "All seed queries are unsupported.")
                if seed_partial:
                    has_seed_blocking_partial = True
                total_visited_count += visited_n
                remaining_budget = max(0, remaining_budget - visited_n)
                total_analyzed_non_test_count += analyzed_n

        sorted_tests = tuple(
            sorted(
                impacted_by_key.values(),
                key=lambda t: (t.distance, t.relative_path, t.test_symbol or "", not t.runnable),
            )
        )
        suggested_command = self._classifiers.format_suggested_command(
            sorted_tests,
            self._project.project_root,
            authoritative_paths=authoritative_paths,
            matlab_formatter=self._matlab_formatter,
        )

        # Tri-state status derivation preserving unsupported parity:
        # 1. All requested providers returned unsupported (and no tests found).
        if executed_provider_groups > 0 and unsupported_provider_groups == executed_provider_groups and not sorted_tests:
            return ImpactedTestsResult(
                status="unsupported",
                seed_symbols=(),
                impacted_tests=(),
                frontier_gaps=tuple(frontier_gaps),
                visited_symbol_count=0,
                suggested_command=None,
                unsupported_reason=unsupported_provider_reasons[0]
                if unsupported_provider_reasons
                else "Test-impact analysis is unsupported for the requested targets.",
            )

        # 2. Zero analyzable seeds resolved and zero impacted tests across all providers
        #    without seed/indexing/budget/omitted failures (e.g., all seeds are .mlx/.mlapp,
        #    empty files, unresolved seeds, or production scripts).
        has_budget_cut = any(g.kind in ("max_depth_reached", "max_nodes_reached") for g in frontier_gaps)
        if not seed_labels and not sorted_tests and total_omitted_evidence == 0 and not has_seed_blocking_partial and not has_budget_cut:
            primary_gap = next((g for g in frontier_gaps if g.kind != "untraceable_git_change"), None) or (
                frontier_gaps[0] if frontier_gaps else None
            )
            return ImpactedTestsResult(
                status="unsupported",
                seed_symbols=(),
                impacted_tests=(),
                frontier_gaps=tuple(frontier_gaps),
                visited_symbol_count=total_visited_count,
                suggested_command=None,
                unsupported_reason=primary_gap.reason
                if primary_gap is not None
                else "No analyzable symbols could be resolved from the requested targets.",
            )

        # 3. No provider analyzed any non-test symbol, at least one unsupported_symbol gap occurred,
        #    no seed/indexing/budget/omitted failure occurred, and zero impacted tests were found
        #    (e.g., sole Worker/compute or Event seed, even alongside unrelated skipped workspace files).
        first_unsupported_gap = next((g for g in frontier_gaps if g.kind == "unsupported_symbol"), None)
        if (
            total_analyzed_non_test_count == 0
            and first_unsupported_gap is not None
            and total_omitted_evidence == 0
            and not has_seed_blocking_partial
            and not has_budget_cut
            and not sorted_tests
        ):
            return ImpactedTestsResult(
                status="unsupported",
                seed_symbols=tuple(seed_labels),
                impacted_tests=(),
                frontier_gaps=tuple(frontier_gaps),
                visited_symbol_count=total_visited_count,
                suggested_command=None,
                unsupported_reason=first_unsupported_gap.reason,
            )

        status: TestImpactStatus = "complete" if not frontier_gaps else "partial"
        return ImpactedTestsResult(
            status=status,
            seed_symbols=tuple(seed_labels),
            impacted_tests=sorted_tests,
            frontier_gaps=tuple(frontier_gaps),
            visited_symbol_count=total_visited_count,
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
                add_gap("unsupported_symbol", sym_label, sym_rel, self._format_ref_coverage_reason(impl_res.coverage))
            if (
                not impl_res.symbols
                and impl_res.coverage.status != "unsupported"
                and (subclasses_only or sym.symbol_kind in (SymbolKind.Class, SymbolKind.Interface))
                and not lang_server.supports_class_implementation_request()
                and lang_server.supports_type_hierarchy_request_for_server() is not False
            ):
                subtype_res = self._retriever._find_subtype_symbols_by_location_with_coverage(
                    sym.location, include_body=False, include_kinds=None, exclude_kinds=None
                )
                if subtype_res.coverage.status == "unsupported":
                    add_gap(
                        "partial_implementations",
                        sym_label,
                        sym_rel,
                        f"Subtype hierarchy is unavailable for '{sym_label}'.",
                    )
                else:
                    if subtype_res.coverage.status == "partial":
                        add_gap(
                            "partial_implementations",
                            sym_label,
                            sym_rel,
                            self._format_ref_coverage_reason(subtype_res.coverage),
                        )
                    for sub_sym in subtype_res.symbols:
                        enqueue_caller(sub_sym, chain, depth + 1, sym_label, sym_rel)
            else:
                for impl_sym in impl_res.symbols:
                    enqueue_caller(impl_sym, chain, depth + 1, sym_label, sym_rel)
        elif (
            subclasses_only or sym.symbol_kind in (SymbolKind.Class, SymbolKind.Interface)
        ) and lang_server.supports_type_hierarchy_request_for_server() is not False:
            subtype_res = self._retriever._find_subtype_symbols_by_location_with_coverage(
                sym.location, include_body=False, include_kinds=None, exclude_kinds=None
            )
            if subtype_res.coverage.status == "unsupported":
                add_gap(
                    "partial_implementations",
                    sym_label,
                    sym_rel,
                    f"Subtype hierarchy is unavailable for '{sym_label}'.",
                )
            else:
                if subtype_res.coverage.status == "partial":
                    add_gap(
                        "partial_implementations",
                        sym_label,
                        sym_rel,
                        self._format_ref_coverage_reason(subtype_res.coverage),
                    )
                for sub_sym in subtype_res.symbols:
                    enqueue_caller(sub_sym, chain, depth + 1, sym_label, sym_rel)
        else:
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
        uri = item.get("uri")
        if not uri:
            return None
        parsed = urlparse(uri)
        if parsed.scheme.lower() != "file":
            return None
        netloc = parsed.netloc.lower()
        configured_unc = lang_server._get_configured_unc_authorities()
        if netloc and netloc != "localhost" and netloc not in configured_unc:
            return None
        from solidlsp.ls_utils import PathUtils

        try:
            abs_path = PathUtils.uri_to_path(uri)
        except (ValueError, OSError):
            return None
        if not abs_path:
            return None
        if not self._project.is_trusted():
            from serena.util.file_system import is_symlink_or_junction

            if is_symlink_or_junction(abs_path):
                return None
        try:
            rel_path = os.path.relpath(os.path.realpath(abs_path), os.path.realpath(self._project.project_root))
        except (ValueError, OSError):
            return None
        if PathUtils.has_parent_segment(rel_path) or os.path.isabs(rel_path):
            return None
        posix_rel = _to_posix_rel_path(rel_path)
        try:
            self._project.validate_relative_path(posix_rel)
        except ValueError:
            return None
        if self._project.is_ignored_path(posix_rel, is_file=True):
            return None
        sel_range = item.get("selectionRange") or item.get("range")
        if not isinstance(sel_range, dict):
            return None
        start = sel_range.get("start")
        if not isinstance(start, dict):
            return None
        start_line = start.get("line")
        start_char = start.get("character")
        if type(start_line) is not int or type(start_char) is not int:
            return None
        try:
            doc_symbols = lang_server.request_document_symbols(posix_rel)
        except Exception:
            return None
        best = None
        for sym_dict in doc_symbols.iter_symbols():
            loc = sym_dict.get("location", {}).get("range")
            sym_sel = sym_dict.get("selectionRange") or loc
            if not isinstance(sym_sel, dict):
                continue
            sym_start = sym_sel.get("start")
            if isinstance(sym_start, dict) and sym_start.get("line") == start_line and sym_start.get("character") == start_char:
                best = sym_dict
                break
        if best is None:
            return None
        from serena.symbol import LanguageServerSymbol

        return LanguageServerSymbol(best)
