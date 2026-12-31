"""Bind MATLAB references to their source owners and report coverage."""

# SPDX-License-Identifier: MIT

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, ClassVar, get_args

from solidlsp.language_servers.matlab_diagnostics import MatlabCandidateDiagnostics, MatlabEvidencePaths, MatlabFileDiagnostics
from solidlsp.language_servers.matlab_navigation_admission import MatlabNavigationAdmission
from solidlsp.language_servers.matlab_navigation_analysis import MatlabNavigationAnalysis
from solidlsp.language_servers.matlab_navigation_files import MatlabNavigationFiles, MatlabReferenceRun, MatlabUnresolvedOwner, proto_err
from solidlsp.navigation import (
    AuthoritativeReferenceOccurrence,
    AuthoritativeReferencesResult,
    BoundSymbolTarget,
    DroppedReferenceLocation,
    NavigationEntity,
    ReferenceCoverage,
    ReferenceOwnerIssue,
    ReferenceSymbolScope,
)
from solidlsp.query_paths import QueryPaths, ReferenceBase
from solidlsp.symbol_source import SymbolSourceSnapshot

if TYPE_CHECKING:
    from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer


_VALID_SYMBOL_SCOPES = frozenset(get_args(ReferenceSymbolScope))


@dataclass(frozen=True, slots=True)
class _BoundRun:
    """One block of immutable references from the preceding response."""

    run: MatlabReferenceRun
    occurrences: tuple[AuthoritativeReferenceOccurrence, ...]

    def matches(self, run: MatlabReferenceRun, snapshot: SymbolSourceSnapshot, owner: NavigationEntity | None) -> bool:
        first = self.occurrences[0]
        return self.run == run and first.source_snapshot == snapshot and first.owner == owner


class MatlabReferencesResponseDecoder:
    """Bind MATLAB references to their source owners and report coverage."""

    _MAX_RETAINED_RUNS: ClassVar[int] = 256
    METHOD: ClassVar[str] = MatlabNavigationAnalysis.METHOD_REFERENCES
    _OWNER_ISSUE_REASONS: ClassVar[dict[ReferenceOwnerIssue, str]] = {
        "source_unavailable": "Committed source or AST was unavailable for physical owner attribution.",
        "parse_error": "The file has parse errors preventing physical owner attribution.",
        "out_of_bounds": "The reference range lies outside committed file bounds.",
        "ambiguous_callable": "Multiple enclosing callable ranges conflict for this reference.",
        "ambiguous_section": "Multiple enclosing script section ranges conflict for this reference.",
        "ambiguous_class": "Multiple enclosing class ranges conflict for this reference.",
        "boundary_straddle": "The reference straddles an enclosing symbol boundary.",
    }

    def __init__(self, language_server: MatlabLanguageServer) -> None:
        self._ls = language_server
        self._previous: list[_BoundRun] = []

    @staticmethod
    def _bind_run(
        run: MatlabReferenceRun, snapshot: SymbolSourceSnapshot, owner: NavigationEntity | None
    ) -> tuple[AuthoritativeReferenceOccurrence, ...]:
        """Bind a block of ranges to the admitted revision and its physical owner."""
        issue = run.owner.issue if isinstance(run.owner, MatlabUnresolvedOwner) else None
        reason = MatlabReferencesResponseDecoder._OWNER_ISSUE_REASONS[issue] if issue else None
        return tuple(
            AuthoritativeReferenceOccurrence(
                uri=snapshot.uri,
                relative_path=snapshot.relative_path,
                absolute_path=snapshot.absolute_path,
                range=span,
                role=run.role,
                source_snapshot=snapshot,
                owner=owner,
                unresolved_owner_issue=issue,
                unresolved_owner_reason=reason,
            )
            for span in run.ranges
        )

    def decode(
        self,
        response: object,
        *,
        submitted_target: BoundSymbolTarget,
        include_body: bool,
        reference_runs: bool,
        paths: QueryPaths | None = None,
    ) -> AuthoritativeReferencesResult:
        method = self.METHOD
        analysis = MatlabNavigationAnalysis.parse(response, method, self._ls)
        payload = analysis.payload
        files = MatlabNavigationFiles(
            payload["files"], method, submitted_target.source, reference_format="runs" if reference_runs else "sites"
        )
        unresolved_candidates = MatlabCandidateDiagnostics.parse(payload["unresolvedCandidates"], method)

        # bind the response to the selected source before applying project rules
        symbol_scope: ReferenceSymbolScope | None = payload.get("symbolScope")
        if symbol_scope is not None and (not isinstance(symbol_scope, str) or symbol_scope not in _VALID_SYMBOL_SCOPES):
            raise proto_err(method, f"invalid symbolScope {symbol_scope!r}.")
        target_entity_id = payload.get("targetEntityId")
        if target_entity_id is not None:
            if not isinstance(target_entity_id, str) or target_entity_id not in files:
                raise proto_err(method, f"targetEntityId {target_entity_id!r} not found in files.")
            analysis.validate_named_target_uri(method, submitted_target, files.entity_uri(target_entity_id))

        referenced_ids: set[str] = {target_entity_id} if target_entity_id is not None else set()
        for idx, group in enumerate(files.groups):
            if not group.runs and group.uri != (files.entity_uri(target_entity_id) if target_entity_id is not None else None):
                raise proto_err(method, f"files[{idx}] has no sites and does not contain the target.")
            if group.runs and analysis.unsupported_reason is not None:
                raise proto_err(method, "unsupported outcome forbids reference sites.")
            referenced_ids.update(run.owner for run in group.runs if isinstance(run.owner, str))
        files.require_exact_coverage(referenced_ids)

        coverage_causes = analysis.causes(
            {
                "unresolved_candidates": bool(unresolved_candidates),
                "unresolved_owners": any(isinstance(run.owner, MatlabUnresolvedOwner) for group in files.groups for run in group.runs),
            }
        )

        # refuse a rejected target and count other dropped references individually
        admission = MatlabNavigationAdmission(self._ls, files)
        target_entity: NavigationEntity | None = None
        if target_entity_id is not None:
            admission.require(target_entity_id, "Selected reference target")
            target_entity = admission.entity(target_entity_id)

        occurrences_out: list[AuthoritativeReferenceOccurrence] = []
        dropped_locations: list[DroppedReferenceLocation] = []

        # admit diagnostic metadata separately from confirmed matches
        diagnostics = MatlabFileDiagnostics.admit(self._ls, analysis.failed_files, analysis.skipped_files)
        evidence = MatlabEvidencePaths(self._ls, snapshots=admission.snapshots, rejected=admission.rejected)
        candidates = MatlabCandidateDiagnostics.admit(paths=evidence, candidates=unresolved_candidates)

        # compare only admitted blocks, in response order
        previous = self._previous
        retained: list[_BoundRun] = []
        delta = paths.delta if paths is not None else None
        groups: list[tuple[AuthoritativeReferenceOccurrence, ...]] = []
        for group in files.groups:
            snapshot = admission.snapshots.get(group.uri)
            if snapshot is None:
                dropped_locations.extend(
                    DroppedReferenceLocation(uri="", reason=admission.rejected[group.uri]) for run in group.runs for _ in run.ranges
                )
                if delta is not None:
                    groups.append(())
                continue

            start = len(occurrences_out)
            for run in group.runs:
                owner = admission.entity(run.owner, include_body=include_body) if isinstance(run.owner, str) else None
                if include_body or len(run.ranges) == 1 or len(retained) == self._MAX_RETAINED_RUNS:
                    occurrences_out.extend(self._bind_run(run, snapshot, owner))
                    continue

                index = len(retained)
                if index < len(previous) and previous[index].matches(run, snapshot, owner):
                    block = previous[index]
                else:
                    block = _BoundRun(run, self._bind_run(run, snapshot, owner))
                retained.append(block)
                occurrences_out.extend(block.occurrences)
            if delta is not None:
                groups.append(tuple(occurrences_out[start:]))

        self._previous = retained
        if delta is not None and paths is not None and "base" in delta:
            assert paths.previous is not None
            incoming = iter(groups)
            groups = [next(incoming) if slot == -1 else paths.previous.groups[slot] for slot in delta["order"]]
            occurrences_out = [occurrence for block_group in groups for occurrence in block_group]
        coverage = ReferenceCoverage(
            status="unsupported" if analysis.unsupported_reason is not None else "complete",
            symbol_scope=symbol_scope,
            reason=analysis.unsupported_reason,
            coverage_causes=coverage_causes,
            dropped_diagnostics=diagnostics.dropped + candidates.dropped,
            failed_files=diagnostics.failed_files,
            skipped_files=diagnostics.skipped_files,
            unresolved_candidates=candidates.admitted,
            unresolved_owners=tuple(occ for occ in occurrences_out if occ.owner is None),
            dropped_locations=tuple(dropped_locations),
        )
        if delta is not None and paths is not None and coverage.status == "complete":
            lease = paths.lease
            if lease is not None and lease.inputs is not None:
                paths.references = ReferenceBase(
                    delta["cursor"], self._ls._require_protocol_session(), lease.policy, lease.inputs, tuple(groups)
                )
        return AuthoritativeReferencesResult(target=target_entity, occurrences=tuple(occurrences_out), coverage=coverage)
