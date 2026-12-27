"""Decode MATLAB declarations and admit definition candidates."""

# SPDX-License-Identifier: MIT

from __future__ import annotations

from typing import TYPE_CHECKING, Any, ClassVar, cast

from solidlsp.language_servers.matlab_external_targets import MatlabExternalTargets
from solidlsp.language_servers.matlab_navigation_admission import MatlabNavigationAdmission
from solidlsp.language_servers.matlab_navigation_candidates import MatlabNavigationCandidates
from solidlsp.language_servers.matlab_navigation_files import MatlabNavigationFiles, proto_err
from solidlsp.ls import DroppedLocationReason
from solidlsp.navigation import AuthoritativeDefinitionResult, DroppedReferenceLocation
from solidlsp.symbol_source import SymbolSourceSnapshot

if TYPE_CHECKING:
    from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer


class MatlabDefinitionResponseDecoder:
    """Decode MATLAB declarations and admit definition candidates."""

    METHOD: ClassVar[str] = "matlab/definitionWithStatus"

    def __init__(self, language_server: MatlabLanguageServer) -> None:
        self._ls = language_server

    def decode(
        self,
        response: object,
        *,
        source: SymbolSourceSnapshot,
        include_body: bool,
    ) -> AuthoritativeDefinitionResult:
        method = self.METHOD
        if not isinstance(response, dict):
            raise proto_err(method, f"expected object, got {type(response).__name__}.")
        payload = cast(dict[str, Any], response)
        status = payload.get("status")
        if status not in ("resolved", "external", "ambiguous", "unsupported", "not_found"):
            raise proto_err(method, f"invalid status {status!r}.")
        keys = set(payload.keys())
        for k in keys:
            if payload[k] is None:
                raise proto_err(method, f"field '{k}' must not be null.")

        files = MatlabNavigationFiles(payload.get("files"), method, source)

        if status == "resolved":
            if keys != {"status", "declarationIds", "files"}:
                raise proto_err(method, f"resolved keys {sorted(keys)} do not match the response schema.")
            raw_decl_ids = payload["declarationIds"]
            if not isinstance(raw_decl_ids, list) or not raw_decl_ids or not all(isinstance(x, str) and x for x in raw_decl_ids):
                raise proto_err(method, "'declarationIds' must be a non-empty list of entity IDs.")
            if len(set(raw_decl_ids)) != len(raw_decl_ids):
                raise proto_err(method, "'declarationIds' contains duplicate entity IDs.")
            files.require_exact_coverage(raw_decl_ids)

            admission = MatlabNavigationAdmission(self._ls, files, required_role="Resolved declaration")
            declarations = tuple(admission.entity(eid, include_body=include_body) for eid in raw_decl_ids)
            return AuthoritativeDefinitionResult(status="resolved", declarations=declarations)

        if status == "external":
            if keys != {"status", "externalTarget", "reason", "files"}:
                raise proto_err(method, f"external keys {sorted(keys)} do not match the response schema.")
            if files:
                raise proto_err(method, "external status requires empty files.")
            reason = payload["reason"]
            if not isinstance(reason, str) or not reason.strip():
                raise proto_err(method, "external status requires a non-empty reason.")
            ext_target = MatlabExternalTargets.parse(payload["externalTarget"], method, "externalTarget")
            MatlabExternalTargets(self._ls).require(ext_target, method, "externalTarget")
            return AuthoritativeDefinitionResult(status="external", reason=reason, external_target=ext_target)

        if status == "unsupported":
            if keys != {"status", "reason", "files"}:
                raise proto_err(method, f"unsupported keys {sorted(keys)} do not match the response schema.")
            if files:
                raise proto_err(method, "unsupported status requires empty files.")
            reason = payload["reason"]
            if not isinstance(reason, str) or not reason.strip():
                raise proto_err(method, "unsupported status requires a non-empty reason.")
            return AuthoritativeDefinitionResult(status="unsupported", reason=reason)

        if status == "not_found":
            allowed_nf = {"status", "files", "reason"}
            if not {"status", "files"}.issubset(keys) or not keys.issubset(allowed_nf):
                raise proto_err(method, f"not_found keys {sorted(keys)} do not match the response schema.")
            if files:
                raise proto_err(method, "not_found status requires empty files.")
            reason_nf: str | None = None
            if "reason" in payload:
                r = payload["reason"]
                if not isinstance(r, str) or not r.strip():
                    raise proto_err(method, "not_found.reason must be a non-empty string when present.")
                reason_nf = r
            return AuthoritativeDefinitionResult(status="not_found", reason=reason_nf)

        # status == "ambiguous"
        if keys != {"status", "ambiguityCodes", "candidates", "files"}:
            raise proto_err(method, f"ambiguous keys {sorted(keys)} do not match the response schema.")
        ambiguity_codes = MatlabNavigationCandidates.parse_ambiguity_codes(payload["ambiguityCodes"], method, "ambiguityCodes")
        referenced_local_ids: set[str] = set()
        candidates = MatlabNavigationCandidates.parse(
            payload["candidates"],
            files=files,
            method=method,
            context="candidates",
            referenced_local_ids=referenced_local_ids,
        )
        files.require_exact_coverage(referenced_local_ids)

        admission = MatlabNavigationAdmission(self._ls, files)
        admitted = candidates.admit(admission, verify_ranges=False)
        return AuthoritativeDefinitionResult(
            status="ambiguous",
            reason=MatlabNavigationCandidates.ambiguity_reason(ambiguity_codes),
            candidates=admitted.candidates,
            ambiguity_codes=ambiguity_codes,
            dropped_locations=tuple(
                DroppedReferenceLocation(uri=drop.uri, reason=cast(DroppedLocationReason, drop.reason), path=drop.path)
                for drop in admitted.dropped
            ),
        )
