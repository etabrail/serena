"""Ambiguity codes and candidates for MATLAB definitions and outgoing calls."""

# SPDX-License-Identifier: MIT

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, cast

from solidlsp.language_servers.matlab_external_targets import MatlabExternalTargets
from solidlsp.language_servers.matlab_navigation_admission import MatlabNavigationAdmission
from solidlsp.language_servers.matlab_navigation_files import MatlabNavigationFiles, proto_err
from solidlsp.navigation import (
    AmbiguityCode,
    ExternalDefinitionCandidate,
    ExternalNavigationTarget,
    LabelOnlyDefinitionCandidate,
    LocalDefinitionCandidate,
    NavigationDefinitionCandidate,
    NavigationDroppedLocation,
)

_AMBIGUITY_EXPLANATIONS: dict[AmbiguityCode, str] = {
    "import_scope": "The imports in this scope do not identify one declaration.",
    "wildcard_import": "More than one wildcard import matches this name.",
    "inherited_member": "More than one superclass defines this member.",
    "inherited_property_type": "Superclasses specify different types for this property.",
}


@dataclass(frozen=True, kw_only=True)
class _LocalCandidateSpec:
    label: str
    entity_id: str


@dataclass(frozen=True, kw_only=True)
class _ExternalCandidateSpec:
    label: str
    target: ExternalNavigationTarget


@dataclass(frozen=True, kw_only=True)
class _LabelCandidateSpec:
    label: str


_CandidateSpec = _LocalCandidateSpec | _ExternalCandidateSpec | _LabelCandidateSpec


@dataclass(frozen=True, kw_only=True)
class MatlabCandidateAdmission:
    candidates: tuple[NavigationDefinitionCandidate, ...]
    dropped: tuple[NavigationDroppedLocation, ...]


@dataclass(frozen=True, kw_only=True)
class MatlabNavigationCandidates:
    """Keep candidate order and wire locations until the complete file table is known."""

    _method: str
    _context: str
    _specs: tuple[_CandidateSpec, ...]

    @staticmethod
    def parse_ambiguity_codes(raw: object, method: str, context: str) -> tuple[AmbiguityCode, ...]:
        if not isinstance(raw, list) or not raw:
            raise proto_err(method, f"{context} must be a non-empty list of ambiguity codes.")
        codes: list[AmbiguityCode] = []
        for index, code in enumerate(raw):
            if not isinstance(code, str) or code not in _AMBIGUITY_EXPLANATIONS:
                raise proto_err(method, f"{context}[{index}] has invalid ambiguity code {code!r}.")
            codes.append(cast(AmbiguityCode, code))
        if codes != sorted(set(codes)):
            raise proto_err(method, f"{context} must contain distinct codes in lexical order.")
        return tuple(codes)

    @staticmethod
    def ambiguity_reason(codes: tuple[AmbiguityCode, ...]) -> str:
        return " ".join(_AMBIGUITY_EXPLANATIONS[code] for code in codes)

    @classmethod
    def parse(
        cls,
        raw_candidates: object,
        *,
        files: MatlabNavigationFiles,
        method: str,
        context: str,
        referenced_local_ids: set[str],
    ) -> MatlabNavigationCandidates:
        if not isinstance(raw_candidates, list):
            raise proto_err(method, f"{context} must be a list.")

        specs: list[_CandidateSpec] = []
        for index, raw_cand in enumerate(raw_candidates):
            cand_context = f"{context}[{index}]"
            if not isinstance(raw_cand, dict):
                raise proto_err(method, f"{cand_context} must be an object.")
            cand = cast(dict[str, Any], raw_cand)
            kind = cand.get("kind")
            label = cand.get("label")
            if not isinstance(label, str) or not label.strip():
                raise proto_err(method, f"{cand_context}.label must be a non-empty string.")

            if kind == "local":
                if cand.keys() != {"kind", "label", "entityId"}:
                    raise proto_err(method, f"{cand_context} local candidate has invalid keys.")
                entity_id = cand["entityId"]
                if not isinstance(entity_id, str) or entity_id not in files:
                    raise proto_err(method, f"{cand_context}.entityId {entity_id!r} not found in files.")
                referenced_local_ids.add(entity_id)
                specs.append(_LocalCandidateSpec(label=label, entity_id=entity_id))
            elif kind == "external":
                if cand.keys() != {"kind", "label", "externalTarget"}:
                    raise proto_err(method, f"{cand_context} external candidate has invalid keys.")
                target = MatlabExternalTargets.parse(cand["externalTarget"], method, f"{cand_context}.externalTarget")
                specs.append(_ExternalCandidateSpec(label=label, target=target))
            elif kind == "label":
                if cand.keys() != {"kind", "label"}:
                    raise proto_err(method, f"{cand_context} label candidate has invalid keys.")
                specs.append(_LabelCandidateSpec(label=label))
            else:
                raise proto_err(method, f"{cand_context}.kind must be 'local', 'external', or 'label'.")
        return cls(_method=method, _context=context, _specs=tuple(specs))

    def admit(self, admission: MatlabNavigationAdmission, *, verify_ranges: bool) -> MatlabCandidateAdmission:
        """Bind local candidates and apply project policy to each target in response order."""
        method = self._method
        candidates: list[NavigationDefinitionCandidate] = []
        dropped: list[NavigationDroppedLocation] = []

        for index, spec in enumerate(self._specs):
            cand_context = f"{self._context}[{index}]"
            if isinstance(spec, _LocalCandidateSpec):
                reason = admission.rejection(spec.entity_id)
                if reason is not None:
                    dropped.append(NavigationDroppedLocation(uri="", path=None, reason=reason))
                    continue
                if verify_ranges:
                    entity, _ = admission.verified_entity(spec.entity_id, method, cand_context)
                else:
                    entity = admission.entity(spec.entity_id)
                candidates.append(LocalDefinitionCandidate(label=spec.label, entity=entity))
            elif isinstance(spec, _ExternalCandidateSpec):
                drop_reason = admission.external.rejection(
                    spec.target,
                    method,
                    f"{cand_context}.externalTarget",
                )
                if drop_reason is not None:
                    dropped.append(NavigationDroppedLocation(uri="", path=None, reason=drop_reason))
                    continue
                candidates.append(ExternalDefinitionCandidate(label=spec.label, target=spec.target))
            else:
                candidates.append(LabelOnlyDefinitionCandidate(label=spec.label))

        return MatlabCandidateAdmission(candidates=tuple(candidates), dropped=tuple(dropped))
