"""Admission of file and candidate diagnostics from MATLAB requests."""

# SPDX-License-Identifier: MIT

from __future__ import annotations

import os
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Generic, Literal, Protocol, TypeVar

from solidlsp.navigation import DroppedLocationReason, DroppedNavigationDiagnostic, NavigationUnresolvedCandidate

if TYPE_CHECKING:
    from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer


class MatlabDiagnosticScope(Protocol):
    """Additional path restrictions for a scoped MATLAB request."""

    def diagnostic_rejection(self, absolute_path: str, relative_path: str) -> DroppedLocationReason | None:
        """Apply scope and project rules to a normalized diagnostic path."""
        ...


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
        failed_files: list[str],
        skipped_files: list[str],
        *,
        scope: MatlabDiagnosticScope | None = None,
    ) -> MatlabFileDiagnostics:
        """Apply project rules to diagnostics that need no indexed source revision."""
        dropped: list[DroppedNavigationDiagnostic] = []

        def paths(uris: list[str], kind: Literal["failed_files", "skipped_files"]) -> tuple[str, ...]:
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


_Candidate = TypeVar("_Candidate", bound=NavigationUnresolvedCandidate)


@dataclass(frozen=True, kw_only=True)
class MatlabCandidateDiagnostics(Generic[_Candidate]):
    """Possible references admitted by project rules and path-free rejection records."""

    admitted: tuple[_Candidate, ...]
    dropped: tuple[DroppedNavigationDiagnostic, ...]

    @classmethod
    def admit(cls, ls: MatlabLanguageServer, candidates: Sequence[_Candidate]) -> MatlabCandidateDiagnostics[_Candidate]:
        """Apply project rules before retaining a candidate's expression and explanation."""
        admitted: list[_Candidate] = []
        dropped: list[DroppedNavigationDiagnostic] = []
        for candidate in candidates:
            _absolute, path, reason = ls._normalize_workspace_file_uri(candidate.uri, require_exists=True)
            if reason is not None or path is None:
                dropped.append(DroppedNavigationDiagnostic(kind="unresolved_candidates", reason=reason or "invalid_item"))
                continue
            admitted.append(replace(candidate, relative_path=path, reason=ls._sanitize_reference_reason_text(candidate.reason)))
        return cls(admitted=tuple(admitted), dropped=tuple(dropped))
