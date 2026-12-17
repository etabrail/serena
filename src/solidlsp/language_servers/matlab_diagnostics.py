"""Admission of file and candidate diagnostics from MATLAB requests."""

# SPDX-License-Identifier: MIT

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, ClassVar, Literal, Protocol, cast

from solidlsp.language_servers.matlab_navigation_files import parse_range
from solidlsp.language_servers.matlab_sources import MatlabSourceTable
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.navigation import (
    DroppedLocationReason,
    DroppedNavigationDiagnostic,
    NavigationUnresolvedCandidate,
    ReferenceCandidateCause,
)

if TYPE_CHECKING:
    from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer
    from solidlsp.symbol_source import SymbolSourceSnapshot


class MatlabDiagnosticScope(Protocol):
    """Additional path restrictions for a scoped MATLAB request."""

    def diagnostic_rejection(self, absolute_path: str, relative_path: str) -> DroppedLocationReason | None:
        """Apply scope and project rules to a normalized diagnostic path."""
        ...


@dataclass(frozen=True, kw_only=True)
class MatlabEvidencePath:
    """An admitted relative path in one response."""

    relative_path: str


_EvidencePathDecision = MatlabEvidencePath | DroppedLocationReason


class MatlabEvidencePaths:
    """Own exact-URI project admission decisions for one response."""

    def __init__(
        self,
        ls: MatlabLanguageServer,
        *,
        snapshots: Mapping[str, SymbolSourceSnapshot] | None = None,
        rejected: Mapping[str, DroppedLocationReason] | None = None,
    ) -> None:
        self._ls = ls
        self._snapshots = snapshots if snapshots is not None else {}
        self._rejected = rejected if rejected is not None else {}
        self._decisions: dict[str, _EvidencePathDecision] = {}

    def resolve(self, uri: str) -> _EvidencePathDecision:
        """Return the response-local admission decision for an exact file URI."""
        if (cached := self._decisions.get(uri)) is not None:
            return cached

        # borrow decisions already made during source admission
        if (snapshot := self._snapshots.get(uri)) is not None:
            decision: _EvidencePathDecision = MatlabEvidencePath(relative_path=snapshot.relative_path)
        elif (rejection := self._rejected.get(uri)) is not None:
            decision = rejection
        else:
            # decide previously unseen evidence through the existing project rules
            _, path, reason = self._ls._normalize_workspace_file_uri(uri, require_exists=True)
            decision = MatlabEvidencePath(relative_path=path) if reason is None and path is not None else reason or "invalid_item"

        self._decisions[uri] = decision
        return decision


@dataclass(frozen=True, kw_only=True)
class MatlabFileDiagnostics:
    """Admitted workspace paths and path-free rejection records for one response."""

    failed_files: tuple[str, ...]
    skipped_files: tuple[str, ...]
    dropped: tuple[DroppedNavigationDiagnostic, ...]

    @classmethod
    def admit(
        cls,
        ls: MatlabLanguageServer,
        failed_files: Sequence[str],
        skipped_files: Sequence[str],
        *,
        scope: MatlabDiagnosticScope | None = None,
    ) -> MatlabFileDiagnostics:
        """Apply project rules to diagnostics that need no indexed source revision."""
        dropped: list[DroppedNavigationDiagnostic] = []

        def paths(uris: Sequence[str], kind: Literal["failed_files", "skipped_files"]) -> tuple[str, ...]:
            admitted: dict[str, str] = {}
            for uri in uris:
                absolute_path, path, reason = ls._normalize_workspace_file_uri(uri, require_exists=False, skip_ignored=scope is None)
                if reason is not None or path is None or absolute_path is None:
                    dropped.append(DroppedNavigationDiagnostic(kind=kind, reason=reason or "invalid_item"))
                    continue
                if scope is not None and (reason := scope.diagnostic_rejection(absolute_path, path)) is not None:
                    dropped.append(DroppedNavigationDiagnostic(kind=kind, reason=reason))
                    continue
                admitted.setdefault(os.path.normcase(path), path)
            return tuple(admitted.values())

        failed = paths(failed_files, "failed_files")
        skipped = paths(skipped_files, "skipped_files")
        return cls(failed_files=failed, skipped_files=skipped, dropped=tuple(dropped))


@dataclass(frozen=True, kw_only=True)
class MatlabCandidateDiagnostics:
    """Candidate cause vocabulary, wire decoding, and project admission for reference evidence."""

    _CAUSES: ClassVar[dict[ReferenceCandidateCause, str]] = {
        "conditional_import": "A conditional or loop-scoped import prevents verification.",
        "dynamic_dispatch": "MATLAB could not verify a dynamic call.",
        "inheritance": "MATLAB could not verify an inherited reference.",
        "unverified_reference": "MATLAB could not verify the reference.",
        "ambiguous_reference": "The reference is ambiguous.",
        "script_argument_uncertain": "An earlier script may have changed the value passed to 'run'.",
        "script_target_unresolved": "MATLAB could not verify the script target.",
        "script_effects_unverified": "MATLAB resolved the script but could not verify its effects.",
        "script_variable_conflict": "The script defines a variable that conflicts with the selected name.",
        "caller_variable_conflict": "A caller variable can change how the script resolves the selected name.",
        "script_scope_uncertain": "The script may affect references to the selected symbol in this scope.",
    }

    admitted: tuple[NavigationUnresolvedCandidate, ...]
    dropped: tuple[DroppedNavigationDiagnostic, ...]

    @classmethod
    def parse(cls, raw: object, method: str) -> list[NavigationUnresolvedCandidate]:
        """Decode the shared four-field candidate and derive its display reason from its cause."""
        if not isinstance(raw, list):
            raise SolidLSPException(f"Invalid {method} response: unresolvedCandidates must be a list")
        candidates: list[NavigationUnresolvedCandidate] = []
        for idx, raw_item in enumerate(raw):
            ctx = f"unresolvedCandidates[{idx}]"
            if not isinstance(raw_item, dict) or set(raw_item) != {"uri", "range", "expression", "causeCode"}:
                raise SolidLSPException(f"Invalid {method} response: malformed unresolved candidate")
            item = cast(dict[str, Any], raw_item)
            uri, expr = item["uri"], item["expression"]
            if not isinstance(uri, str):
                raise SolidLSPException(f"Invalid {method} response: expected a file URI")
            try:
                MatlabSourceTable.checked_file_key(uri)
            except (ValueError, OSError) as exc:
                raise SolidLSPException(f"Invalid {method} response: invalid file URI") from exc
            if not isinstance(expr, str) or not expr.strip():
                raise SolidLSPException(f"Invalid {method} response: expected a nonblank expression")
            cause_code = cls._parse_cause(item["causeCode"], method, ctx)
            candidates.append(
                NavigationUnresolvedCandidate(
                    uri=uri,
                    range=parse_range(item["range"], method, f"{ctx}.range"),
                    expression=expr,
                    cause_code=cause_code,
                    reason=cls._CAUSES[cause_code],
                )
            )
        return candidates

    @classmethod
    def _parse_cause(cls, raw: object, method: str, ctx: str) -> ReferenceCandidateCause:
        if not isinstance(raw, str) or raw not in cls._CAUSES:
            raise SolidLSPException(f"Invalid {method} response: {ctx} has unknown candidate causeCode")
        return cast(ReferenceCandidateCause, raw)

    @classmethod
    def admit(cls, *, paths: MatlabEvidencePaths, candidates: Sequence[NavigationUnresolvedCandidate]) -> MatlabCandidateDiagnostics:
        """Apply project rules before retaining a candidate's expression and explanation."""
        admitted: list[NavigationUnresolvedCandidate] = []
        dropped: list[DroppedNavigationDiagnostic] = []
        for candidate in candidates:
            decision = paths.resolve(candidate.uri)
            if not isinstance(decision, MatlabEvidencePath):
                dropped.append(DroppedNavigationDiagnostic(kind="unresolved_candidates", reason=decision))
                continue
            admitted.append(replace(candidate, relative_path=decision.relative_path))
        return cls(admitted=tuple(admitted), dropped=tuple(dropped))
