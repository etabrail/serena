"""Typed authoritative test-impact contracts and optional language-server extension interface."""

# SPDX-License-Identifier: MIT

from __future__ import annotations

import dataclasses
from abc import ABC, abstractmethod
from collections.abc import Sequence
from typing import Literal, get_args

from solidlsp.navigation import DroppedNavigationDiagnostic, NavigationEntity

AuthoritativeTestSelectionKind = Literal["unittest_method", "unittest_class", "function_test", "test_file"]
AuthoritativeTestImpactUnsupportedCode = Literal["matlab_unavailable", "indexing_disabled"]
AuthoritativeTestImpactLimitation = Literal[
    "workspace_discovery",
    "release_unavailable",
    "unverified_implementation",
    "indexing_failed",
    "indexing_timeout",
]
AuthoritativeTestImpactGapStage = Literal["seed", "classification", "references", "implementations", "budget"]
AuthoritativeTestImpactGapCode = Literal[
    "unresolved_seed",
    "no_symbols_in_file",
    "seed_failed",
    "seed_skipped_size_limit",
    "unsupported_script",
    "unknown_class_attribute",
    "unknown_member_attribute",
    "unresolved_superclass",
    "hierarchy_cycle",
    "unknown_hierarchy_legality",
    "unresolved_function_test_dispatch",
    "unsupported_symbol",
    "unresolved_candidate",
    "unresolved_owner",
    "unsupported_implementation",
    "unverified_implementation",
    "max_depth_reached",
    "max_nodes_reached",
]

_VALID_SELECTION_KINDS: frozenset[str] = frozenset(get_args(AuthoritativeTestSelectionKind))
_VALID_UNSUPPORTED_CODES: frozenset[str] = frozenset(get_args(AuthoritativeTestImpactUnsupportedCode))
_VALID_LIMITATIONS: frozenset[str] = frozenset(get_args(AuthoritativeTestImpactLimitation))
_VALID_GAP_STAGES: frozenset[str] = frozenset(get_args(AuthoritativeTestImpactGapStage))
_VALID_GAP_CODES: frozenset[str] = frozenset(get_args(AuthoritativeTestImpactGapCode))


@dataclasses.dataclass(frozen=True, kw_only=True)
class TestImpactSeedSpec:
    """One file-level or named-symbol seed passed to an authoritative test-impact provider."""

    __test__ = False
    relative_path: str
    name_path: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.relative_path, str) or not self.relative_path.strip():
            raise ValueError("relative_path must be a non-blank string.")
        if self.name_path is not None and (not isinstance(self.name_path, str) or not self.name_path.strip()):
            raise ValueError("name_path must be a non-blank string when provided.")


@dataclasses.dataclass(frozen=True, kw_only=True)
class AuthoritativeTestImpactSeedResult:
    """Admitted seed root entities resolved for one submitted seed index."""

    seed_index: int
    roots: tuple[NavigationEntity, ...]

    def __post_init__(self) -> None:
        if type(self.seed_index) is not int or self.seed_index < 0:
            raise ValueError(f"seed_index must be a non-negative integer, got {self.seed_index!r}.")
        if not isinstance(self.roots, tuple):
            raise TypeError("roots must be a tuple of NavigationEntity.")


@dataclasses.dataclass(frozen=True, kw_only=True)
class AuthoritativeTestImpactSelection:
    """One admitted test selection returned by an authoritative test-impact provider."""

    suite: NavigationEntity
    kind: AuthoritativeTestSelectionKind
    runnable: bool
    chain: tuple[NavigationEntity, ...]
    procedure: str | None = None

    def __post_init__(self) -> None:
        if self.kind not in _VALID_SELECTION_KINDS:
            raise ValueError(f"Invalid AuthoritativeTestImpactSelection.kind: {self.kind!r}.")
        if type(self.runnable) is not bool:
            raise TypeError(f"runnable must be bool, got {self.runnable!r}.")
        if not isinstance(self.chain, tuple) or not self.chain:
            raise ValueError("chain must be a non-empty tuple of NavigationEntity.")
        if self.kind == "unittest_method":
            if not isinstance(self.procedure, str) or not self.procedure.strip():
                raise ValueError("unittest_method selection requires a non-blank procedure name.")
        elif self.procedure is not None:
            raise ValueError(f"{self.kind} selection forbids procedure.")


@dataclasses.dataclass(frozen=True, kw_only=True)
class AuthoritativeTestImpactGap:
    """One admitted (or redacted path-free) coverage gap from an authoritative test-impact run."""

    stage: AuthoritativeTestImpactGapStage
    code: AuthoritativeTestImpactGapCode
    reason: str
    seed_index: int | None = None
    entity: NavigationEntity | None = None
    relative_path: str | None = None

    def __post_init__(self) -> None:
        if self.stage not in _VALID_GAP_STAGES:
            raise ValueError(f"Invalid AuthoritativeTestImpactGap.stage: {self.stage!r}.")
        if self.code not in _VALID_GAP_CODES:
            raise ValueError(f"Invalid AuthoritativeTestImpactGap.code: {self.code!r}.")
        if not isinstance(self.reason, str) or not self.reason.strip():
            raise ValueError("reason must be a non-blank string.")
        if self.seed_index is not None and self.entity is not None:
            raise ValueError("AuthoritativeTestImpactGap cannot carry both seed_index and entity.")
        if self.seed_index is not None and (type(self.seed_index) is not int or self.seed_index < 0):
            raise ValueError(f"seed_index must be a non-negative integer, got {self.seed_index!r}.")
        if self.stage == "seed" and self.seed_index is None:
            raise ValueError("AuthoritativeTestImpactGap with stage='seed' requires seed_index.")


@dataclasses.dataclass(frozen=True, kw_only=True)
class AuthoritativeTestImpactResult:
    """Immutable result of one authoritative server-side test-impact query after project admission."""

    outcome: Literal["analyzed", "unsupported"]
    unsupported_code: AuthoritativeTestImpactUnsupportedCode | None = None
    unsupported_reason: str | None = None
    seed_results: tuple[AuthoritativeTestImpactSeedResult, ...] = ()
    selections: tuple[AuthoritativeTestImpactSelection, ...] = ()
    visited_symbol_count: int = 0
    analyzed_non_test_count: int = 0
    gaps: tuple[AuthoritativeTestImpactGap, ...] = ()
    limitations: tuple[AuthoritativeTestImpactLimitation, ...] = ()
    failed_files: tuple[str, ...] = ()
    skipped_files: tuple[str, ...] = ()
    dropped_diagnostics: tuple[DroppedNavigationDiagnostic, ...] = ()
    omitted_roots_count: int = 0
    omitted_selections_count: int = 0

    def __post_init__(self) -> None:
        if self.outcome not in ("analyzed", "unsupported"):
            raise ValueError(f"Invalid AuthoritativeTestImpactResult.outcome: {self.outcome!r}.")
        if self.outcome == "unsupported":
            if self.unsupported_code is None or self.unsupported_code not in _VALID_UNSUPPORTED_CODES:
                raise ValueError(f"unsupported result requires a valid unsupported_code, got {self.unsupported_code!r}.")
            if not isinstance(self.unsupported_reason, str) or not self.unsupported_reason.strip():
                raise ValueError("unsupported result requires a non-blank unsupported_reason.")
            if (
                self.seed_results
                or self.selections
                or self.visited_symbol_count != 0
                or self.analyzed_non_test_count != 0
                or self.gaps
                or self.limitations
                or self.failed_files
                or self.skipped_files
                or self.dropped_diagnostics
                or self.omitted_roots_count != 0
                or self.omitted_selections_count != 0
            ):
                raise ValueError("unsupported result cannot carry analysis payloads.")
        else:
            if self.unsupported_code is not None or self.unsupported_reason is not None:
                raise ValueError("analyzed result cannot carry unsupported metadata.")
            if not all(lim in _VALID_LIMITATIONS for lim in self.limitations):
                raise ValueError(f"Invalid AuthoritativeTestImpactResult.limitations: {self.limitations!r}.")
            if type(self.visited_symbol_count) is not int or self.visited_symbol_count < 0:
                raise ValueError("visited_symbol_count must be a non-negative int.")
            if type(self.analyzed_non_test_count) is not int or self.analyzed_non_test_count < 0:
                raise ValueError("analyzed_non_test_count must be a non-negative int.")
            if self.analyzed_non_test_count > self.visited_symbol_count:
                raise ValueError("analyzed_non_test_count cannot exceed visited_symbol_count.")


class AuthoritativeTestImpact(ABC):
    """
    Optional language-server extension implemented by servers that own language-specific test
    classification and bounded reverse test-impact traversal against one workspace snapshot.
    """

    @abstractmethod
    def resolve_test_impact(
        self,
        seeds: Sequence[TestImpactSeedSpec],
        *,
        max_depth: int,
        max_nodes: int,
    ) -> AuthoritativeTestImpactResult:
        """
        Resolves impacted tests for ``seeds`` in one server request against a consistent snapshot.

        :param seeds: non-empty sequence of repository-relative file or named symbol seeds
        :param max_depth: maximum reverse BFS hops (0..12)
        :param max_nodes: maximum distinct symbols visited (1..1024)
        :return: admitted :class:`AuthoritativeTestImpactResult`
        """
