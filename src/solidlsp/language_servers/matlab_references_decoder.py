"""Bind MATLAB references to their source owners and report coverage."""

# SPDX-License-Identifier: MIT

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar, get_args

from solidlsp.language_servers.matlab_diagnostics import MatlabCandidateDiagnostics, MatlabEvidencePaths, MatlabFileDiagnostics
from solidlsp.language_servers.matlab_navigation_admission import MatlabNavigationAdmission
from solidlsp.language_servers.matlab_navigation_analysis import MatlabNavigationAnalysis
from solidlsp.language_servers.matlab_navigation_files import MatlabNavigationFiles, MatlabUnresolvedOwner, proto_err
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

if TYPE_CHECKING:
    from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer


_VALID_SYMBOL_SCOPES = frozenset(get_args(ReferenceSymbolScope))


class MatlabReferencesResponseDecoder:
    """Bind MATLAB references to their source owners and report coverage."""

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

    def decode(
        self,
        response: object,
        *,
        submitted_target: BoundSymbolTarget,
        include_body: bool,
        reference_runs: bool,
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
            if not group.sites and group.uri != (files.entity_uri(target_entity_id) if target_entity_id is not None else None):
                raise proto_err(method, f"files[{idx}] has no sites and does not contain the target.")
            if group.sites and analysis.unsupported_reason is not None:
                raise proto_err(method, "unsupported outcome forbids reference sites.")
            referenced_ids.update(site.owner for site in group.sites if isinstance(site.owner, str))
        files.require_exact_coverage(referenced_ids)

        coverage_causes = analysis.causes(
            {
                "unresolved_candidates": bool(unresolved_candidates),
                "unresolved_owners": any(isinstance(site.owner, MatlabUnresolvedOwner) for group in files.groups for site in group.sites),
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
        paths = MatlabEvidencePaths(self._ls, snapshots=admission.snapshots, rejected=admission.rejected)
        candidates = MatlabCandidateDiagnostics.admit(paths=paths, candidates=unresolved_candidates)

        # share verified text and owner bodies within each admitted revision
        for group in files.groups:
            snapshot = admission.snapshots.get(group.uri)
            if snapshot is None:
                dropped_locations.extend(DroppedReferenceLocation(uri="", reason=admission.rejected[group.uri]) for _ in group.sites)
                continue

            for site in group.sites:
                owner: NavigationEntity | None = None
                unresolved_issue: ReferenceOwnerIssue | None = None
                unresolved_reason: str | None = None
                if isinstance(site.owner, str):
                    owner = admission.entity(site.owner, include_body=include_body)
                else:
                    unresolved_issue = site.owner.issue
                    unresolved_reason = self._OWNER_ISSUE_REASONS[site.owner.issue]
                occurrences_out.append(
                    AuthoritativeReferenceOccurrence(
                        uri=group.uri,
                        relative_path=snapshot.relative_path,
                        absolute_path=snapshot.absolute_path,
                        range=site.range,
                        role=site.role,
                        source_snapshot=snapshot,
                        owner=owner,
                        unresolved_owner_issue=unresolved_issue,
                        unresolved_owner_reason=unresolved_reason,
                    )
                )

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
        return AuthoritativeReferencesResult(target=target_entity, occurrences=tuple(occurrences_out), coverage=coverage)
