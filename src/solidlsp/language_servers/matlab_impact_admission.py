"""Project admission and coverage explanations for MATLAB test impact."""

# SPDX-License-Identifier: MIT

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, ClassVar

from solidlsp.language_servers.matlab_diagnostics import MatlabEvidencePath, MatlabEvidencePaths, MatlabFileDiagnostics
from solidlsp.language_servers.matlab_impact_response import MatlabImpactGap, MatlabImpactResponse, MatlabImpactSelection
from solidlsp.language_servers.matlab_navigation_admission import MatlabNavigationAdmission
from solidlsp.navigation import NavigationEntity
from solidlsp.test_impact import (
    AuthoritativeTestImpactGap,
    AuthoritativeTestImpactGapCode,
    AuthoritativeTestImpactResult,
    AuthoritativeTestImpactSeedResult,
    AuthoritativeTestImpactSelection,
)

if TYPE_CHECKING:
    from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer


@dataclass(frozen=True, kw_only=True)
class _GapReasons:
    admitted: str
    redacted: str


class MatlabImpactAdmission:
    """Bind test suites and complete call chains to files admitted by the project."""

    _REASONS: ClassVar[dict[AuthoritativeTestImpactGapCode, _GapReasons]] = {
        "unresolved_seed": _GapReasons(
            admitted="No symbol matching the requested seed selector was found.",
            redacted="A requested seed symbol could not be resolved in an omitted file.",
        ),
        "no_symbols_in_file": _GapReasons(
            admitted="No named symbols were found in the seed file; callers cannot be statically traced.",
            redacted="No named symbols were found in an omitted file.",
        ),
        "seed_failed": _GapReasons(
            admitted="The seed file failed to index.",
            redacted="An omitted seed file failed to index.",
        ),
        "seed_skipped_size_limit": _GapReasons(
            admitted="The seed file exceeded the MATLAB analysis size limit.",
            redacted="An omitted seed file exceeded the MATLAB analysis size limit.",
        ),
        "unsupported_script": _GapReasons(
            admitted="MATLAB scripts cannot be statically traced for top-level callers.",
            redacted="An omitted MATLAB script cannot be statically traced for top-level callers.",
        ),
        "unknown_class_attribute": _GapReasons(
            admitted="The MATLAB test class has undetermined classdef attributes.",
            redacted="A MATLAB test class in an omitted file has undetermined classdef attributes.",
        ),
        "unknown_member_attribute": _GapReasons(
            admitted="The MATLAB class member has undetermined block attributes.",
            redacted="A MATLAB class member in an omitted file has undetermined block attributes.",
        ),
        "unresolved_superclass": _GapReasons(
            admitted="A superclass could not be resolved in the workspace or MATLAB class metadata.",
            redacted="A superclass could not be resolved for a class in an omitted file.",
        ),
        "hierarchy_cycle": _GapReasons(
            admitted="An inheritance cycle was detected in the class hierarchy.",
            redacted="An inheritance cycle involves a class in an omitted file.",
        ),
        "unknown_hierarchy_legality": _GapReasons(
            admitted="Subclass edge legality could not be proven in the class hierarchy.",
            redacted="Subclass edge legality could not be proven for a class in an omitted file.",
        ),
        "unresolved_function_test_dispatch": _GapReasons(
            admitted="Dynamic dispatch or non-primary functiontests usage prevents proving function-based test discovery.",
            redacted="Dynamic dispatch in an omitted function file prevents proving function-based test discovery.",
        ),
        "unsupported_symbol": _GapReasons(
            admitted="Cross-file reference analysis is unsupported for this symbol.",
            redacted="Cross-file reference analysis is unsupported for a symbol in an omitted file.",
        ),
        "unresolved_candidate": _GapReasons(
            admitted="MATLAB could not verify a reference candidate during reverse traversal.",
            redacted="MATLAB could not verify a reference candidate in an omitted file.",
        ),
        "unresolved_owner": _GapReasons(
            admitted="MATLAB could not attribute a reference occurrence to a physical symbol owner.",
            redacted="MATLAB could not attribute a reference occurrence in an omitted file to a physical symbol owner.",
        ),
        "unsupported_implementation": _GapReasons(
            admitted="Implementation analysis is unsupported for this symbol.",
            redacted="Implementation analysis is unsupported for a symbol in an omitted file.",
        ),
        "unverified_implementation": _GapReasons(
            admitted="An implementation or subclass declaration could not be verified.",
            redacted="An implementation declaration in an omitted file could not be verified.",
        ),
        "max_depth_reached": _GapReasons(
            admitted="Reverse traversal stopped at the configured max_depth limit.",
            redacted="Reverse traversal stopped at the configured max_depth limit on a symbol in an omitted file.",
        ),
        "max_nodes_reached": _GapReasons(
            admitted="Reverse traversal stopped at the configured max_nodes limit.",
            redacted="Reverse traversal stopped at the configured max_nodes limit on a symbol in an omitted file.",
        ),
    }

    def __init__(self, language_server: MatlabLanguageServer, response: MatlabImpactResponse) -> None:
        self._ls = language_server
        self._response = response
        self._admission = MatlabNavigationAdmission(language_server, response.files)
        self._paths = MatlabEvidencePaths(language_server, snapshots=self._admission.snapshots, rejected=self._admission.rejected)

    def result(self) -> AuthoritativeTestImpactResult:
        """Preserve seed positions and count every omitted root and selection."""
        response = self._response
        roots: list[AuthoritativeTestImpactSeedResult] = []
        omitted_roots = 0
        for seed in response.seed_results:
            visible = tuple(entity for eid in seed.root_ids if (entity := self._admission.optional_entity(eid)) is not None)
            omitted_roots += len(seed.root_ids) - len(visible)
            roots.append(AuthoritativeTestImpactSeedResult(seed_index=seed.seed_index, roots=visible))

        # keep only selections with a complete visible chain
        selections = tuple(selection for item in response.selections if (selection := self._selection(item)) is not None)
        gaps = tuple(self._gap(gap) for gap in response.gaps)
        diagnostics = MatlabFileDiagnostics.admit(self._ls, response.failed_files, response.skipped_files)
        return AuthoritativeTestImpactResult(
            outcome="analyzed",
            seed_results=tuple(roots),
            selections=selections,
            visited_symbol_count=response.visited_symbol_count,
            analyzed_non_test_count=response.analyzed_non_test_count,
            gaps=gaps,
            limitations=response.limitations,
            failed_files=diagnostics.failed_files,
            skipped_files=diagnostics.skipped_files,
            dropped_diagnostics=diagnostics.dropped,
            omitted_roots_count=omitted_roots,
            omitted_selections_count=len(response.selections) - len(selections),
        )

    def _selection(self, item: MatlabImpactSelection) -> AuthoritativeTestImpactSelection | None:
        suite = self._admission.optional_entity(item.suite_id)
        if suite is None:
            return None

        # omit the entire path if the project excludes an intermediate caller
        chain: list[NavigationEntity] = []
        for entity_id in item.chain_ids:
            entity = self._admission.optional_entity(entity_id)
            if entity is None:
                return None
            chain.append(entity)
        return AuthoritativeTestImpactSelection(
            suite=suite, kind=item.kind, runnable=item.runnable, chain=tuple(chain), procedure=item.procedure
        )

    def _gap(self, gap: MatlabImpactGap) -> AuthoritativeTestImpactGap:
        """Include location evidence only when the project admits the anchor."""
        relative_path: str | None = None
        entity: NavigationEntity | None = None
        if gap.seed_index is not None:
            relative_path = self._response.request.source_for_seed(gap.seed_index).relative_path
        elif gap.entity_id is not None:
            entity = self._admission.optional_entity(gap.entity_id)
            if entity is not None:
                relative_path = entity.relative_path
        elif gap.uri is not None:
            decision = self._paths.resolve(gap.uri)
            if isinstance(decision, MatlabEvidencePath):
                relative_path = decision.relative_path

        # unanchored gaps use the same text as excluded anchors
        reasons = self._REASONS[gap.code]
        return AuthoritativeTestImpactGap(
            stage=gap.stage,
            code=gap.code,
            reason=reasons.admitted if relative_path is not None else reasons.redacted,
            seed_index=gap.seed_index,
            entity=entity,
            relative_path=relative_path,
        )
