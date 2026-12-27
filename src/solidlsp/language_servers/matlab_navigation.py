"""MATLAB definitions, references, implementations and outgoing calls."""

# SPDX-License-Identifier: MIT

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar, cast, get_args
from urllib.parse import urlparse

from solidlsp.language_servers.matlab_diagnostics import MatlabCandidateDiagnostics, MatlabEvidencePaths, MatlabFileDiagnostics
from solidlsp.language_servers.matlab_navigation_admission import MatlabNavigationAdmission
from solidlsp.language_servers.matlab_navigation_files import (
    MatlabNavigationFiles,
    MatlabUnresolvedOwner,
    parse_string_list,
    proto_err,
    range_within,
)
from solidlsp.language_servers.matlab_outgoing_decoder import (
    _AMBIGUITY_EXPLANATIONS,
    MatlabOutgoingResponseDecoder,
    MatlabUnsupportedOutgoingResponse,
    _CandidateSpec,
    _ExternalCandidateSpec,
    _LocalCalleeSpec,
    _LocalCandidateSpec,
    _ParsedAmbiguousOutgoingIssue,
    _ParsedResolvedCallSite,
)
from solidlsp.language_servers.matlab_selectors import MatlabSelectorParser
from solidlsp.language_servers.matlab_sources import MatlabSourceTable
from solidlsp.language_servers.matlab_targets import MatlabTargets
from solidlsp.ls import DroppedLocationReason
from solidlsp.ls_utils import PathUtils
from solidlsp.navigation import (
    AmbiguityCode,
    AuthoritativeDefinitionResult,
    AuthoritativeImplementationsResult,
    AuthoritativeImplementationTarget,
    AuthoritativeNavigation,
    AuthoritativeOutgoingResult,
    AuthoritativeReferenceOccurrence,
    AuthoritativeReferencesResult,
    BoundNameTarget,
    BoundPositionTarget,
    BoundSymbolTarget,
    CallEdge,
    DroppedNavigationDiagnostic,
    DroppedReferenceLocation,
    ExternalDefinitionCandidate,
    ExternalNavigationTarget,
    FileExternalTarget,
    ImplementationCoverage,
    LabelOnlyDefinitionCandidate,
    LocalDefinitionCandidate,
    NamedNavigationSelector,
    NavigationCoverageCause,
    NavigationDefinitionCandidate,
    NavigationDroppedLocation,
    NavigationEntity,
    NavigationHierarchyCycle,
    NavigationUnresolvedSuperclass,
    OutgoingCallSite,
    OutgoingCallUnresolvedKind,
    OutgoingTarget,
    ReferenceCoverage,
    ReferenceOwnerIssue,
    ReferenceSymbolScope,
    ResolvedCallSite,
    UnresolvedCallSite,
    UnresolvedSuperclassCause,
    WorkspaceCallee,
)
from solidlsp.symbol_source import SymbolSourceSnapshot, VerifiedSourceView

if TYPE_CHECKING:
    from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer

_VALID_SYMBOL_SCOPES = frozenset(get_args(ReferenceSymbolScope))
_BASE_NAVIGATION_LIMITATIONS = frozenset({"workspace_discovery", "release_unavailable"})
_IMPLEMENTATION_NAVIGATION_LIMITATIONS = _BASE_NAVIGATION_LIMITATIONS | {"unverified_implementation"}


@dataclass(frozen=True, kw_only=True)
class _NavigationAnalysis:
    """Common evidence from one reference or implementation response before project admission."""

    payload: dict[str, Any]
    unsupported_reason: str | None
    limitations: tuple[NavigationCoverageCause, ...]
    failed_files: tuple[str, ...]
    skipped_files: tuple[str, ...]

    def causes(self, evidence: dict[NavigationCoverageCause, bool]) -> tuple[NavigationCoverageCause, ...]:
        """Combine independent limitations with the causes demonstrated by the unfiltered result."""
        if self.unsupported_reason is not None:
            return ()
        causes = set(self.limitations)
        if self.failed_files:
            causes.add("failed_files")
        if self.skipped_files:
            causes.add("skipped_files")
        causes.update(cause for cause, present in evidence.items() if present)
        return tuple(sorted(causes))


@dataclass(frozen=True, kw_only=True)
class _CandidateAdmission:
    candidates: tuple[NavigationDefinitionCandidate, ...]
    dropped: tuple[NavigationDroppedLocation, ...]


@dataclass(frozen=True, kw_only=True)
class _AdmittedOutgoingIssue:
    issue: OutgoingCallUnresolvedKind
    reason: str
    ambiguity_codes: tuple[AmbiguityCode, ...]
    admission: _CandidateAdmission


class MatlabAuthoritativeNavigation(AuthoritativeNavigation):
    """
    MATLAB navigation provider executing bound declaration, named/bound reference,
    named/bound implementation, and named/script outgoing-call requests through one wire RPC
    with strict closed-schema validation and admission checks.
    """

    METHOD_DEFINITION: ClassVar[str] = "matlab/definitionWithStatus"
    METHOD_REFERENCES: ClassVar[str] = "matlab/referencesWithStatus"
    METHOD_IMPLEMENTATIONS: ClassVar[str] = "matlab/resolveImplementations"
    METHOD_OUTGOING_CALLS: ClassVar[str] = "matlab/resolveOutgoingCalls"
    _OWNER_ISSUE_REASONS: ClassVar[dict[ReferenceOwnerIssue, str]] = {
        "source_unavailable": "Committed source or AST was unavailable for physical owner attribution.",
        "parse_error": "The file has parse errors preventing physical owner attribution.",
        "out_of_bounds": "The reference range lies outside committed file bounds.",
        "ambiguous_callable": "Multiple enclosing callable ranges conflict for this reference.",
        "ambiguous_section": "Multiple enclosing script section ranges conflict for this reference.",
        "ambiguous_class": "Multiple enclosing class ranges conflict for this reference.",
        "boundary_straddle": "The reference straddles an enclosing symbol boundary.",
    }
    _UNRESOLVED_SUPERCLASS_REASONS: ClassVar[dict[UnresolvedSuperclassCause, str]] = {
        "failed_file": "The superclass file failed to index or was skipped.",
        "not_found": "The superclass could not be found in the workspace or MATLAB class metadata.",
        "metadata_error": "External MATLAB class metadata lookup failed for the superclass.",
        "metadata_unavailable": "External MATLAB class metadata is unavailable for the superclass.",
    }

    def __init__(self, language_server: MatlabLanguageServer) -> None:
        self._ls = language_server
        self._targets = MatlabTargets(language_server)

    def validate_source_path(self, relative_file_path: str, source: SymbolSourceSnapshot | None = None) -> None:
        self._targets.validate_source_path(relative_file_path, source)

    def capture_source_view(self, relative_file_path: str) -> tuple[SymbolSourceSnapshot, VerifiedSourceView]:
        self._ls._require_protocol_session()
        return self._targets.capture(self._targets.resolve(relative_file_path))

    def resolve_definition(
        self,
        target: BoundPositionTarget,
        *,
        include_body: bool = False,
    ) -> AuthoritativeDefinitionResult:
        self._ls._require_protocol_session()
        if not isinstance(target, BoundPositionTarget):
            raise TypeError(f"Expected BoundPositionTarget, got {type(target).__name__}.")

        payload = {"target": self._targets.encode_bound_target(target)}
        raw_response = self._ls.server.send_request(self.METHOD_DEFINITION, payload)
        return self._decode_and_admit_definition_response(raw_response, source=target.source, include_body=include_body)

    def parse_named_selector(self, name_path: str) -> NamedNavigationSelector:
        return MatlabSelectorParser.parse_action(name_path)

    def resolve_references(
        self,
        target: BoundSymbolTarget,
        *,
        include_declaration: bool = False,
        include_imports: bool = False,
        include_body: bool = False,
    ) -> AuthoritativeReferencesResult:
        session = self._ls._require_protocol_session()
        if not session.index_workspace:
            return AuthoritativeReferencesResult(target=None, coverage=self._ls.disabled_reference_coverage())
        if type(include_declaration) is not bool:
            raise TypeError(f"include_declaration must be bool, got {include_declaration!r}.")
        if type(include_imports) is not bool:
            raise TypeError(f"include_imports must be bool, got {include_imports!r}.")

        if not isinstance(target, BoundSymbolTarget):
            raise TypeError(f"Expected a source-bound symbol target, got {type(target).__name__}.")
        raw_response = self._targets.request(
            self.METHOD_REFERENCES, target, includeDeclaration=include_declaration, includeImports=include_imports
        )
        return self._decode_and_admit_references_response(raw_response, submitted_target=target, include_body=include_body)

    def resolve_implementations(
        self,
        target: BoundSymbolTarget,
        *,
        include_body: bool = False,
    ) -> AuthoritativeImplementationsResult:
        session = self._ls._require_protocol_session()
        if not session.index_workspace:
            return AuthoritativeImplementationsResult(
                target=None,
                coverage=ImplementationCoverage(unsupported_reason=self._ls.get_unsupported_implementation_reason()),
            )

        if not isinstance(target, BoundSymbolTarget):
            raise TypeError(f"Expected a source-bound symbol target, got {type(target).__name__}.")
        raw_response = self._targets.request(self.METHOD_IMPLEMENTATIONS, target)
        return self._decode_and_admit_implementations_response(raw_response, submitted_target=target, include_body=include_body)

    def resolve_outgoing_calls(self, target: OutgoingTarget) -> AuthoritativeOutgoingResult:
        self._ls._require_protocol_session()

        if not isinstance(target, OutgoingTarget):
            raise TypeError(f"Expected a source-bound name or script target, got {type(target).__name__}.")
        raw_response = self._targets.request(self.METHOD_OUTGOING_CALLS, target)
        return self._decode_and_admit_outgoing_response(raw_response, submitted_target=target)

    # ------------------------------------------------------------------
    # Strict primitive wire validators
    # ------------------------------------------------------------------

    @classmethod
    def _validate_named_target_uri(cls, method: str, submitted_target: BoundSymbolTarget, uri: str) -> None:
        """Require a local named target to identify the selected physical file."""
        if not isinstance(submitted_target, BoundNameTarget):
            return
        if MatlabSourceTable.file_key(uri) == MatlabSourceTable.file_key(submitted_target.source.uri):
            return
        try:
            actual_real = os.path.normcase(os.path.realpath(PathUtils.uri_to_path(uri)))
            expected_real = os.path.normcase(os.path.realpath(submitted_target.source.absolute_path))
        except (ValueError, OSError):
            actual_real, expected_real = "", "mismatch"
        if actual_real != expected_real:
            raise proto_err(method, "named target URI does not match the requested file.")

    @classmethod
    def _parse_unresolved_superclasses(cls, raw: object, method: str) -> list[NavigationUnresolvedSuperclass]:
        if not isinstance(raw, list):
            raise proto_err(method, "'unresolvedSuperclasses' must be a list.")
        out: list[NavigationUnresolvedSuperclass] = []
        seen: set[tuple[str, str, str, str]] = set()
        expected_keys = {"subclassUri", "subclassName", "superclassName", "cause"}
        for idx, raw_item in enumerate(raw):
            if not isinstance(raw_item, dict):
                raise proto_err(method, f"unresolvedSuperclasses[{idx}] must be an object.")
            item = cast(dict[str, Any], raw_item)
            if set(item.keys()) != expected_keys:
                raise proto_err(method, f"unresolvedSuperclasses[{idx}] has invalid keys {sorted(item.keys())}.")
            subclass_uri = item["subclassUri"]
            subclass_name = item["subclassName"]
            superclass_name = item["superclassName"]
            cause = item["cause"]
            if (
                not isinstance(subclass_uri, str)
                or not isinstance(subclass_name, str)
                or not subclass_name.strip()
                or not isinstance(superclass_name, str)
                or not superclass_name.strip()
                or not isinstance(cause, str)
                or cause not in cls._UNRESOLVED_SUPERCLASS_REASONS
            ):
                raise proto_err(method, f"unresolvedSuperclasses[{idx}] has invalid field values.")
            try:
                uri_key = MatlabSourceTable.checked_file_key(subclass_uri)
            except (ValueError, OSError) as exc:
                raise proto_err(method, f"unresolvedSuperclasses[{idx}].subclassUri invalid: {exc}") from exc
            dedup_key = (uri_key, subclass_name, superclass_name, cause)
            if dedup_key in seen:
                raise proto_err(method, f"duplicate unresolved superclass at unresolvedSuperclasses[{idx}].")
            seen.add(dedup_key)
            typed_cause = cast(UnresolvedSuperclassCause, cause)
            out.append(
                NavigationUnresolvedSuperclass(
                    subclass_uri=subclass_uri,
                    subclass_name=subclass_name,
                    superclass_name=superclass_name,
                    cause=typed_cause,
                    reason=cls._UNRESOLVED_SUPERCLASS_REASONS[typed_cause],
                )
            )
        return out

    @classmethod
    def _parse_cycles(cls, raw: object, method: str) -> list[NavigationHierarchyCycle]:
        if not isinstance(raw, list):
            raise proto_err(method, "'cycles' must be a list.")
        out: list[NavigationHierarchyCycle] = []
        for idx, raw_item in enumerate(raw):
            if not isinstance(raw_item, dict):
                raise proto_err(method, f"cycles[{idx}] must be an object.")
            item = cast(dict[str, Any], raw_item)
            if set(item.keys()) != {"classes", "uris"}:
                raise proto_err(method, f"cycles[{idx}] has invalid keys {sorted(item.keys())}.")
            classes = tuple(parse_string_list(item["classes"], method, f"cycles[{idx}].classes"))
            if not classes or any(not c.strip() for c in classes):
                raise proto_err(method, f"cycles[{idx}].classes must be a non-empty list of non-blank strings.")
            uris = tuple(parse_string_list(item["uris"], method, f"cycles[{idx}].uris"))
            for uidx, uri in enumerate(uris):
                try:
                    MatlabSourceTable.checked_file_key(uri)
                except (ValueError, OSError) as exc:
                    raise proto_err(method, f"cycles[{idx}].uris[{uidx}] invalid: {exc}") from exc
            out.append(NavigationHierarchyCycle(classes=classes, uris=uris))
        return out

    @classmethod
    def _parse_implementation_target(
        cls,
        raw: object,
        files: MatlabNavigationFiles,
        method: str,
    ) -> tuple[str | None, ExternalNavigationTarget | None]:
        if not isinstance(raw, dict):
            raise proto_err(method, "'target' must be an object.")
        obj = cast(dict[str, Any], raw)
        kind = obj.get("kind")
        if kind == "entity":
            if set(obj.keys()) != {"kind", "entityId"}:
                raise proto_err(method, f"entity target has invalid keys {sorted(obj.keys())}.")
            eid = obj["entityId"]
            if not isinstance(eid, str) or eid not in files:
                raise proto_err(method, f"target.entityId {eid!r} not found in files.")
            return eid, None
        if kind == "external":
            if set(obj.keys()) != {"kind", "externalTarget"}:
                raise proto_err(method, f"external target has invalid keys {sorted(obj.keys())}.")
            ext = MatlabOutgoingResponseDecoder.parse_external_target(obj["externalTarget"], method, "target.externalTarget")
            return None, ext
        raise proto_err(method, f"target.kind must be 'entity' or 'external', got {kind!r}.")

    def _check_external_target_admission(
        self,
        external_target: ExternalNavigationTarget,
        method: str,
        ctx: str,
        *,
        refuse_selected: bool,
    ) -> tuple[bool, str | None]:
        """
        Enforces workspace exclusion and project admission policy on file-backed external targets.

        Admitted workspace files misclassified as external always raise a protocol error.
        Ignored or disallowed workspace targets either raise ``ValueError`` (for selected targets,
        without exposing disallowed paths) or return ``(False, drop_reason)`` (for secondary targets).
        """
        if not isinstance(external_target, FileExternalTarget):
            return True, None

        _abs_ext, _rel_ext, drop_reason = self._ls._normalize_workspace_file_uri(external_target.uri, require_exists=False)
        if drop_reason is None:
            raise proto_err(
                method,
                f"{ctx}.uri resolves inside a configured workspace folder.",
            )
        if drop_reason == "ignored_path":
            if refuse_selected:
                raise ValueError("Selected external target was rejected by project admission policy (ignored_path).")
            return False, "ignored_path"
        if drop_reason == "outside_repository":
            parsed = urlparse(external_target.uri)
            netloc = parsed.netloc
            configured_unc = self._ls._get_configured_unc_authorities()
            if netloc and netloc.lower() != "localhost" and netloc.lower() not in configured_unc:
                return True, None
            try:
                raw_abs = PathUtils.uri_to_path(external_target.uri)
            except (ValueError, OSError):
                raw_abs = ""
            if raw_abs:
                unc_authority = self._ls._extract_unc_authority(raw_abs)
                if unc_authority is not None and unc_authority not in configured_unc:
                    return True, None
                matched_folder, _ = self._ls._match_workspace_folder(raw_abs)
                if matched_folder is not None:
                    if refuse_selected:
                        raise ValueError(
                            "Selected external target at outside-repository path was rejected by project admission policy "
                            "(outside_repository)."
                        )
                    return False, "outside_repository"
        return True, None

    def _parse_navigation_analysis(self, response: object, method: str) -> _NavigationAnalysis:
        """Validate the exact outcome and method-specific fields before decoding local evidence."""
        if not isinstance(response, dict):
            raise proto_err(method, f"expected object, got {type(response).__name__}.")
        payload = cast(dict[str, Any], response)
        outcome = payload.get("outcome")
        keys = {"outcome", "failedFiles", "skippedFiles"}
        reason: str | None = None
        limitations: tuple[NavigationCoverageCause, ...] = ()

        if outcome == "analyzed":
            keys.add("limitations")
            raw = tuple(parse_string_list(payload.get("limitations"), method, "limitations"))
            allowed = _IMPLEMENTATION_NAVIGATION_LIMITATIONS if method == self.METHOD_IMPLEMENTATIONS else _BASE_NAVIGATION_LIMITATIONS
            unique = set(raw)
            if len(unique) != len(raw) or not unique.issubset(allowed):
                raise proto_err(method, "limitations must contain distinct codes supported by this method.")
            limitations = cast(tuple[NavigationCoverageCause, ...], raw)
        elif outcome == "unsupported":
            keys.add("reason")
            raw_reason = payload.get("reason")
            if not isinstance(raw_reason, str) or not raw_reason.strip():
                raise proto_err(method, "unsupported outcome requires a non-empty reason.")
            reason = self._ls._sanitize_reference_reason_text(raw_reason)
        else:
            raise proto_err(method, f"invalid outcome {outcome!r}.")

        if method == self.METHOD_REFERENCES:
            keys.update({"files", "unresolvedCandidates"})
            if outcome == "analyzed":
                keys.update({"targetEntityId", "symbolScope"})
            elif "targetEntityId" in payload:
                keys.add("targetEntityId")
                if "symbolScope" in payload:
                    keys.add("symbolScope")
        else:
            keys.update({"files", "implementationIds", "unresolvedSuperclasses", "cycles"})
            if "target" in payload:
                keys.add("target")
        if payload.keys() != keys or any(value is None for value in payload.values()):
            raise proto_err(method, f"{outcome} requires exactly these non-null fields: {sorted(keys)}.")
        return _NavigationAnalysis(
            payload=payload,
            unsupported_reason=reason,
            limitations=limitations,
            failed_files=tuple(parse_string_list(payload["failedFiles"], method, "failedFiles")),
            skipped_files=tuple(parse_string_list(payload["skippedFiles"], method, "skippedFiles")),
        )

    # ------------------------------------------------------------------
    # Ambiguity candidate decoding & admission
    # ------------------------------------------------------------------

    @classmethod
    def _parse_ambiguity_codes(cls, raw: object, method: str, context: str) -> tuple[AmbiguityCode, ...]:
        return MatlabOutgoingResponseDecoder.parse_ambiguity_codes(raw, method, context)

    @classmethod
    def _parse_candidate_records(
        cls,
        raw_candidates: object,
        *,
        files: MatlabNavigationFiles,
        method: str,
        context: str,
        referenced_local_ids: set[str],
    ) -> tuple[_CandidateSpec, ...]:
        return MatlabOutgoingResponseDecoder.parse_candidate_records(
            raw_candidates,
            files=files,
            method=method,
            context=context,
            referenced_local_ids=referenced_local_ids,
        )

    @staticmethod
    def _ambiguity_reason(codes: tuple[AmbiguityCode, ...]) -> str:
        return " ".join(_AMBIGUITY_EXPLANATIONS[code] for code in codes)

    def _admit_candidate_records(
        self,
        specs: tuple[_CandidateSpec, ...],
        *,
        admission: MatlabNavigationAdmission,
        method: str,
        context: str,
        verify_ranges: bool,
    ) -> _CandidateAdmission:
        candidates: list[NavigationDefinitionCandidate] = []
        dropped: list[NavigationDroppedLocation] = []

        for index, spec in enumerate(specs):
            cand_context = f"{context}[{index}]"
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
                admitted, drop_reason = self._check_external_target_admission(
                    spec.target,
                    method,
                    f"{cand_context}.externalTarget",
                    refuse_selected=False,
                )
                if not admitted:
                    dropped.append(NavigationDroppedLocation(uri="", path=None, reason=drop_reason or "ignored_path"))
                    continue
                candidates.append(ExternalDefinitionCandidate(label=spec.label, target=spec.target))
            else:
                candidates.append(LabelOnlyDefinitionCandidate(label=spec.label))

        return _CandidateAdmission(candidates=tuple(candidates), dropped=tuple(dropped))

    # ------------------------------------------------------------------
    # Definition response decoding & admission
    # ------------------------------------------------------------------

    def _decode_and_admit_definition_response(
        self,
        response: object,
        *,
        source: SymbolSourceSnapshot,
        include_body: bool,
    ) -> AuthoritativeDefinitionResult:
        method = self.METHOD_DEFINITION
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
            ext_target = MatlabOutgoingResponseDecoder.parse_external_target(payload["externalTarget"], method, "externalTarget")
            self._check_external_target_admission(ext_target, method, "externalTarget", refuse_selected=True)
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
        ambiguity_codes = self._parse_ambiguity_codes(payload["ambiguityCodes"], method, "ambiguityCodes")
        referenced_local_ids: set[str] = set()
        specs = self._parse_candidate_records(
            payload["candidates"],
            files=files,
            method=method,
            context="candidates",
            referenced_local_ids=referenced_local_ids,
        )
        files.require_exact_coverage(referenced_local_ids)

        admission = MatlabNavigationAdmission(self._ls, files)
        admitted = self._admit_candidate_records(
            specs,
            admission=admission,
            method=method,
            context="candidates",
            verify_ranges=False,
        )
        return AuthoritativeDefinitionResult(
            status="ambiguous",
            reason=self._ambiguity_reason(ambiguity_codes),
            candidates=admitted.candidates,
            ambiguity_codes=ambiguity_codes,
            dropped_locations=tuple(
                DroppedReferenceLocation(uri=drop.uri, reason=cast(DroppedLocationReason, drop.reason), path=drop.path)
                for drop in admitted.dropped
            ),
        )

    # ------------------------------------------------------------------
    # References response decoding & admission
    # ------------------------------------------------------------------

    def _decode_and_admit_references_response(
        self,
        response: object,
        *,
        submitted_target: BoundSymbolTarget,
        include_body: bool,
    ) -> AuthoritativeReferencesResult:
        method = self.METHOD_REFERENCES
        analysis = self._parse_navigation_analysis(response, method)
        payload = analysis.payload
        files = MatlabNavigationFiles(payload["files"], method, submitted_target.source, reference_mode=True)
        unresolved_candidates = MatlabCandidateDiagnostics.parse(payload["unresolvedCandidates"], method)

        # bind the response to the selected source before applying project rules
        symbol_scope: ReferenceSymbolScope | None = payload.get("symbolScope")
        if symbol_scope is not None and (not isinstance(symbol_scope, str) or symbol_scope not in _VALID_SYMBOL_SCOPES):
            raise proto_err(method, f"invalid symbolScope {symbol_scope!r}.")
        target_entity_id = payload.get("targetEntityId")
        if target_entity_id is not None:
            if not isinstance(target_entity_id, str) or target_entity_id not in files:
                raise proto_err(method, f"targetEntityId {target_entity_id!r} not found in files.")
            self._validate_named_target_uri(method, submitted_target, files.entity_uri(target_entity_id))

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

    # ------------------------------------------------------------------
    # Implementations response decoding & admission
    # ------------------------------------------------------------------

    def _decode_and_admit_implementations_response(
        self,
        response: object,
        *,
        submitted_target: BoundSymbolTarget,
        include_body: bool,
    ) -> AuthoritativeImplementationsResult:
        method = self.METHOD_IMPLEMENTATIONS
        analysis = self._parse_navigation_analysis(response, method)
        payload = analysis.payload
        files = MatlabNavigationFiles(payload["files"], method, submitted_target.source)
        unresolved_superclasses = self._parse_unresolved_superclasses(payload.get("unresolvedSuperclasses"), method)
        cycles = self._parse_cycles(payload.get("cycles"), method)

        raw_impl_ids = payload.get("implementationIds")
        if not isinstance(raw_impl_ids, list) or not all(isinstance(x, str) and x for x in raw_impl_ids):
            raise proto_err(method, "'implementationIds' must be a list of non-empty entity IDs.")
        if len(set(raw_impl_ids)) != len(raw_impl_ids):
            raise proto_err(method, "'implementationIds' contains duplicate entity IDs.")
        for eid in raw_impl_ids:
            if eid not in files:
                raise proto_err(method, f"implementationId {eid!r} not found in files.")
            kind = files.entity(eid).entity_kind
            if kind != "symbol":
                raise proto_err(method, f"implementation entity {eid!r} must have entityKind 'symbol', got {kind!r}.")

        target_entity_id: str | None = None
        target_external: ExternalNavigationTarget | None = None
        unsupported = analysis.unsupported_reason is not None
        if unsupported and raw_impl_ids:
            raise proto_err(method, "unsupported outcome forbids non-empty implementationIds.")
        if "target" in payload:
            target_entity_id, target_external = self._parse_implementation_target(payload["target"], files, method)
            if target_entity_id is not None:
                kind = files.entity(target_entity_id).entity_kind
                if kind not in (("symbol", "section", "file") if unsupported else ("symbol",)):
                    raise proto_err(method, f"invalid implementation target kind {kind!r} for {payload['outcome']}.")
        else:
            if raw_impl_ids or files:
                raise proto_err(method, "targetless outcome requires empty implementationIds and files.")
            if not unsupported and not unresolved_superclasses:
                raise proto_err(method, "targetless analysis requires at least one unresolvedSuperclasses diagnostic.")

        coverage_causes = analysis.causes(
            {
                "unresolved_superclasses": bool(unresolved_superclasses),
                "inheritance_cycles": bool(cycles),
            }
        )

        # verify exact 1-to-1 closure across file groups before project admission
        referenced_entity_ids: set[str] = set(cast(list[str], raw_impl_ids))
        if target_entity_id is not None:
            self._validate_named_target_uri(method, submitted_target, files.entity_uri(target_entity_id))
            referenced_entity_ids.add(target_entity_id)
        files.require_exact_coverage(referenced_entity_ids)

        # enforce project admission before reading any source file
        admission = MatlabNavigationAdmission(self._ls, files)

        resolved_target: AuthoritativeImplementationTarget | None = target_external
        if target_external is not None:
            self._check_external_target_admission(target_external, method, "target.externalTarget", refuse_selected=True)
        if target_entity_id is not None:
            admission.require(target_entity_id, "Selected implementation target")
            resolved_target = admission.entity(target_entity_id)

        implementations_out: list[NavigationEntity] = []
        dropped_locations: list[DroppedReferenceLocation] = []

        for eid in raw_impl_ids:
            reason = admission.rejection(eid)
            if reason is not None:
                dropped_locations.append(DroppedReferenceLocation(uri="", reason=reason))
                continue
            implementations_out.append(admission.entity(eid, include_body=include_body))

        # admit diagnostic metadata separately from confirmed matches
        diagnostics = MatlabFileDiagnostics.admit(self._ls, analysis.failed_files, analysis.skipped_files)
        dropped_diagnostics = list(diagnostics.dropped)

        normalized_unresolved: list[NavigationUnresolvedSuperclass] = []
        for unresolved in unresolved_superclasses:
            _abs, rel_path, drop_reason = self._ls._normalize_workspace_file_uri(unresolved.subclass_uri, require_exists=True)
            if drop_reason is not None or rel_path is None:
                dropped_diagnostics.append(
                    DroppedNavigationDiagnostic(kind="unresolved_superclasses", reason=drop_reason or "invalid_item")
                )
                continue
            normalized_unresolved.append(
                NavigationUnresolvedSuperclass(
                    subclass_uri=unresolved.subclass_uri,
                    subclass_name=unresolved.subclass_name,
                    superclass_name=unresolved.superclass_name,
                    cause=unresolved.cause,
                    reason=unresolved.reason,
                    subclass_relative_path=rel_path,
                )
            )

        normalized_cycles: list[NavigationHierarchyCycle] = []
        for cycle in cycles:
            admitted_cycle_uris: list[str] = []
            seen_cycle_uris: set[str] = set()
            for cycle_uri in cycle.uris:
                _abs, rel_path, drop_reason = self._ls._normalize_workspace_file_uri(cycle_uri, require_exists=True)
                if drop_reason is not None or rel_path is None:
                    # cycle classes can identify the rejected member even without its URI
                    dropped_diagnostics.append(DroppedNavigationDiagnostic(kind="inheritance_cycles", reason=drop_reason or "invalid_item"))
                    break
                norm_key = os.path.normcase(rel_path)
                if norm_key not in seen_cycle_uris:
                    seen_cycle_uris.add(norm_key)
                    admitted_cycle_uris.append(cycle_uri)
            else:
                normalized_cycles.append(NavigationHierarchyCycle(classes=cycle.classes, uris=tuple(admitted_cycle_uris)))

        coverage = ImplementationCoverage(
            unsupported_reason=analysis.unsupported_reason,
            coverage_causes=coverage_causes,
            dropped_diagnostics=tuple(dropped_diagnostics),
            failed_files=diagnostics.failed_files,
            skipped_files=diagnostics.skipped_files,
            unresolved_superclasses=tuple(normalized_unresolved),
            cycles=tuple(normalized_cycles),
            dropped_locations=tuple(dropped_locations),
        )
        return AuthoritativeImplementationsResult(target=resolved_target, implementations=tuple(implementations_out), coverage=coverage)

    # ------------------------------------------------------------------
    # Outgoing calls response decoding, verification & admission
    # ------------------------------------------------------------------

    def _decode_and_admit_outgoing_response(
        self,
        response: object,
        *,
        submitted_target: OutgoingTarget,
    ) -> AuthoritativeOutgoingResult:
        method = self.METHOD_OUTGOING_CALLS
        decoded = MatlabOutgoingResponseDecoder.decode(
            response,
            method=method,
            submitted_target=submitted_target,
        )
        if isinstance(decoded, MatlabUnsupportedOutgoingResponse):
            return AuthoritativeOutgoingResult(unsupported_reason=self._ls._sanitize_reference_reason_text(decoded.reason))

        files = decoded.files
        caller_id = decoded.caller_id
        caller_kind = decoded.caller_kind
        prototype_id = decoded.prototype_id
        callee_specs = decoded.callees
        issue_specs = decoded.issues
        parsed_sites = decoded.sites

        # the submitted file can be the prototype of a method implemented in a separate file
        req_uri = submitted_target.source.uri
        caller_uri_raw = files.entity_uri(caller_id)
        proto_uri_raw = files.entity_uri(prototype_id) if prototype_id is not None else None
        req_key = MatlabSourceTable.file_key(req_uri)
        caller_key = MatlabSourceTable.file_key(caller_uri_raw)
        proto_key = MatlabSourceTable.file_key(proto_uri_raw) if proto_uri_raw is not None else None
        if req_key != caller_key and req_key != proto_key:
            try:
                req_real = os.path.normcase(os.path.realpath(PathUtils.uri_to_path(req_uri)))
                caller_real = os.path.normcase(os.path.realpath(PathUtils.uri_to_path(caller_uri_raw)))
                proto_real = os.path.normcase(os.path.realpath(PathUtils.uri_to_path(proto_uri_raw))) if proto_uri_raw is not None else None
            except (ValueError, OSError):
                req_real = ""
                caller_real = "__mismatch__"
                proto_real = None
            if req_real != caller_real and req_real != proto_real:
                raise proto_err(method, "outgoing response caller/prototype URI does not match the requested file URI.")

        # evaluate project admission on all local source URIs
        admission = MatlabNavigationAdmission(self._ls, files)

        admission.require(caller_id, "Selected outgoing-calls caller")
        if prototype_id is not None:
            admission.require(prototype_id, "Linked method prototype")

        caller_entity, caller_view = admission.verified_entity(caller_id, method, "caller")
        prototype_entity: NavigationEntity | None = None
        if prototype_id is not None:
            prototype_entity, _ = admission.verified_entity(prototype_id, method, "prototype")

        # admit each callee row once; bind the SAME admitted value object to every referring edge
        admitted_callees: list[WorkspaceCallee | ExternalNavigationTarget | str] = []
        for cidx, spec in enumerate(callee_specs):
            if isinstance(spec, _LocalCalleeSpec):
                reason = admission.rejection(spec.entity_id)
                if reason is not None:
                    admitted_callees.append(reason)
                else:
                    target_ent, _ = admission.verified_entity(spec.entity_id, method, f"callees[{cidx}]")
                    admitted_callees.append(WorkspaceCallee(entity=target_ent, kind=spec.target_kind))
            else:
                ok, drop_reason = self._check_external_target_admission(
                    spec.target,
                    method,
                    f"callees[{cidx}].externalTarget",
                    refuse_selected=False,
                )
                admitted_callees.append(spec.target if ok else (drop_reason or "ignored_path"))

        # admit each issue once and replay its evidence at every referring site
        admitted_issues: list[_AdmittedOutgoingIssue] = []
        for idx, issue in enumerate(issue_specs):
            candidate_admission = self._admit_candidate_records(
                issue.candidates,
                admission=admission,
                method=method,
                context=f"issues[{idx}].candidates",
                verify_ranges=True,
            )
            if isinstance(issue, _ParsedAmbiguousOutgoingIssue):
                reason = self._ambiguity_reason(issue.ambiguity_codes)
                ambiguity_codes = issue.ambiguity_codes
            else:
                reason = self._ls._sanitize_reference_reason_text(issue.reason)
                ambiguity_codes = ()
            admitted_issues.append(
                _AdmittedOutgoingIssue(
                    issue=issue.issue,
                    reason=reason,
                    ambiguity_codes=ambiguity_codes,
                    admission=candidate_admission,
                )
            )

        # validate every site range against physical caller and project per-edge admission outcomes
        sites_out: list[OutgoingCallSite] = []
        dropped_locations: list[NavigationDroppedLocation] = []

        for idx, psite in enumerate(parsed_sites):
            admission.validate_range(caller_view, psite.range, method, f"sites[{idx}].range")
            if not range_within(psite.range, caller_entity.range):
                raise proto_err(method, f"sites[{idx}].range lies outside the physical caller range.")

            if isinstance(psite, _ParsedResolvedCallSite):
                kept_edges: list[CallEdge] = []
                for pedge in psite.edges:
                    admitted_callee = admitted_callees[pedge.callee_id]
                    if isinstance(admitted_callee, str):
                        dropped_locations.append(NavigationDroppedLocation(uri="", path=None, reason=admitted_callee))
                        continue
                    kept_edges.append(
                        CallEdge(
                            callee=admitted_callee,
                            edge_kind=pedge.edge_kind,
                            is_virtual_dispatch=pedge.is_virtual_dispatch,
                        )
                    )

                if kept_edges:
                    sites_out.append(ResolvedCallSite(range=psite.range, expression=psite.expression, edges=tuple(kept_edges)))
                else:
                    sites_out.append(
                        UnresolvedCallSite(
                            range=psite.range,
                            expression=psite.expression,
                            issue="filtered_target",
                            reason="Call target was omitted by project access policy.",
                            candidates=(),
                        )
                    )
            else:
                admitted_issue = admitted_issues[psite.issue_id]
                dropped_locations.extend(admitted_issue.admission.dropped)
                sites_out.append(
                    UnresolvedCallSite(
                        range=psite.range,
                        expression=psite.expression,
                        issue=admitted_issue.issue,
                        reason=admitted_issue.reason,
                        candidates=admitted_issue.admission.candidates,
                        ambiguity_codes=admitted_issue.ambiguity_codes,
                    )
                )

        return AuthoritativeOutgoingResult(
            caller=caller_entity,
            caller_kind=caller_kind,
            prototype=prototype_entity,
            sites=tuple(sites_out),
            dropped_locations=tuple(dropped_locations),
        )
