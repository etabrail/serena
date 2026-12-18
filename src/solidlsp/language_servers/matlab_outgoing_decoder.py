"""Strict wire decoding for MATLAB outgoing-call responses."""

# SPDX-License-Identifier: MIT

from __future__ import annotations

import os
import pathlib
import re
from dataclasses import dataclass
from typing import Any, Literal, cast, get_args
from urllib.parse import unquote, urlparse

from solidlsp.language_servers.matlab_navigation_files import MatlabNavigationFiles, parse_range, proto_err
from solidlsp.language_servers.matlab_sources import MatlabSourceTable
from solidlsp.ls_types import SymbolKind
from solidlsp.ls_utils import PathUtils
from solidlsp.navigation import (
    AmbiguityCode,
    BoundNameTarget,
    BuiltinExternalTarget,
    ExternalFileTargetKind,
    ExternalMetadataTargetKind,
    ExternalNavigationTarget,
    FileExternalTarget,
    MetadataExternalTarget,
    NavigationRange,
    OutgoingCallEdgeKind,
    OutgoingCallerKind,
    OutgoingCallTargetKind,
    OutgoingTarget,
    ScriptTarget,
)

_VALID_EXTERNAL_FILE_KINDS = frozenset(get_args(ExternalFileTargetKind))
_VALID_EXTERNAL_METADATA_KINDS = frozenset(get_args(ExternalMetadataTargetKind))
_CALLABLE_EXTERNAL_KINDS = frozenset({"class", "function", "method", "builtin", "script", "unknown"})
_FILE_EXTERNAL_TARGET_KEYS = frozenset({"origin", "qualifiedName", "kind", "uri"})
_PATHLESS_EXTERNAL_TARGET_KEYS = frozenset({"origin", "qualifiedName", "kind"})
_VALID_OUTGOING_CALLER_KINDS = frozenset(get_args(OutgoingCallerKind))
_VALID_OUTGOING_TARGET_KINDS = frozenset(get_args(OutgoingCallTargetKind))
_VALID_OUTGOING_EDGE_KINDS = frozenset(get_args(OutgoingCallEdgeKind))
_OUTGOING_ANALYZED_KEYS = frozenset({"outcome", "callerId", "callerKind", "callees", "issues", "sites", "files"})
_OUTGOING_ANALYZED_PROTOTYPE_KEYS = _OUTGOING_ANALYZED_KEYS | {"prototypeId"}
_REASON_OUTGOING_ISSUE_KINDS = (
    "untyped_receiver",
    "indirect_handle_call",
    "dynamic_dispatch",
    "eval_taint",
    "release_ambiguous",
    "unsupported",
    "not_found",
    "unverified_target",
)
_ReasonOutgoingIssueKind = Literal[
    "untyped_receiver",
    "indirect_handle_call",
    "dynamic_dispatch",
    "eval_taint",
    "release_ambiguous",
    "unsupported",
    "not_found",
    "unverified_target",
]
_VALID_WIRE_OUTGOING_UNRESOLVED_KINDS = frozenset(_REASON_OUTGOING_ISSUE_KINDS) | {"ambiguous"}
_CALLABLE_CALLER_SYMBOL_KINDS = frozenset({SymbolKind.Function, SymbolKind.Method, SymbolKind.Constructor})
_CALLABLE_TARGET_SYMBOL_KINDS = frozenset({SymbolKind.Function, SymbolKind.Method, SymbolKind.Constructor, SymbolKind.Class})
_CALLEE_ENTITY_KEYS = frozenset({"kind", "entityId", "targetKind"})
_CALLEE_EXTERNAL_KEYS = frozenset({"kind", "externalTarget"})
_RESOLVED_SITE_KEYS = frozenset({"range", "expression", "edges"})
_UNRESOLVED_SITE_KEYS = frozenset({"range", "expression", "issueId"})
_EDGE_KEYS = frozenset({"calleeId", "edgeKind", "isVirtualDispatch"})
_WINDOWS_ABS_PATH_RE = re.compile(r"^[A-Za-z]:[\\/]|^\\\\")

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
class _LocalCalleeSpec:
    entity_id: str
    target_kind: OutgoingCallTargetKind


@dataclass(frozen=True, kw_only=True)
class _ExternalCalleeSpec:
    target: ExternalNavigationTarget


_CalleeSpec = _LocalCalleeSpec | _ExternalCalleeSpec


@dataclass(frozen=True, kw_only=True)
class _ParsedCallEdge:
    callee_id: int
    edge_kind: OutgoingCallEdgeKind
    is_virtual_dispatch: bool


@dataclass(frozen=True, kw_only=True)
class _ParsedAmbiguousOutgoingIssue:
    issue: Literal["ambiguous"]
    ambiguity_codes: tuple[AmbiguityCode, ...]
    candidates: tuple[_CandidateSpec, ...]


@dataclass(frozen=True, kw_only=True)
class _ParsedReasonOutgoingIssue:
    issue: _ReasonOutgoingIssueKind
    reason: str
    candidates: tuple[_CandidateSpec, ...]


_ParsedOutgoingIssue = _ParsedAmbiguousOutgoingIssue | _ParsedReasonOutgoingIssue


@dataclass(frozen=True, kw_only=True)
class _ParsedResolvedCallSite:
    range: NavigationRange
    expression: str
    edges: tuple[_ParsedCallEdge, ...]


@dataclass(frozen=True, kw_only=True)
class _ParsedUnresolvedCallSite:
    range: NavigationRange
    expression: str
    issue_id: int


_ParsedOutgoingCallSite = _ParsedResolvedCallSite | _ParsedUnresolvedCallSite


@dataclass(frozen=True, kw_only=True)
class MatlabUnsupportedOutgoingResponse:
    """An unsupported outgoing result before reason sanitization."""

    reason: str


@dataclass(frozen=True, kw_only=True)
class MatlabDecodedOutgoingResponse:
    """A complete outgoing wire graph before project admission."""

    files: MatlabNavigationFiles
    caller_id: str
    caller_kind: OutgoingCallerKind
    prototype_id: str | None
    callees: tuple[_CalleeSpec, ...]
    issues: tuple[_ParsedOutgoingIssue, ...]
    sites: tuple[_ParsedOutgoingCallSite, ...]


@dataclass(frozen=True, kw_only=True)
class _OutgoingCallerSelection:
    caller_id: str
    caller_kind: OutgoingCallerKind
    prototype_id: str | None


class _FirstUseIndex:
    """Bounds, first-use and complete-coverage rules for one response-level ID table."""

    __slots__ = ("_first_use_error", "_incomplete_error", "_next")

    def __init__(self, first_use_error: str, incomplete_error: str) -> None:
        self._first_use_error = first_use_error
        self._incomplete_error = incomplete_error
        self._next = 0

    def validate(self, candidate: object, table_size: int, method: str, context: str) -> None:
        if type(candidate) is not int or not (0 <= candidate < table_size):
            raise proto_err(method, f"{context} out of bounds: {candidate!r}.")

    def accept(self, candidate: int, method: str) -> None:
        if candidate > self._next:
            raise proto_err(method, self._first_use_error)
        if candidate == self._next:
            self._next += 1

    def require_complete(self, table_size: int, method: str) -> None:
        if self._next != table_size:
            raise proto_err(method, self._incomplete_error)


class MatlabOutgoingResponseDecoder:
    """Decode outgoing responses and shared external/candidate records without applying project policy."""

    @staticmethod
    def parse_external_target(raw: object, method: str, ctx: str) -> ExternalNavigationTarget:
        if not isinstance(raw, dict):
            raise proto_err(method, f"{ctx} must be an object.")
        obj = cast(dict[str, Any], raw)
        keys = obj.keys()
        for key in keys:
            if obj[key] is None:
                raise proto_err(method, f"{ctx}.{key} must not be null.")

        origin = obj.get("origin")
        if origin not in ("file", "metadata", "builtin"):
            raise proto_err(method, f"{ctx}.origin must be 'file', 'metadata', or 'builtin', got {origin!r}.")

        expected_keys = _FILE_EXTERNAL_TARGET_KEYS if origin == "file" else _PATHLESS_EXTERNAL_TARGET_KEYS
        if keys != expected_keys:
            raise proto_err(
                method,
                f"{ctx} keys {sorted(keys)} do not match exact '{origin}' externalTarget keys {sorted(expected_keys)}.",
            )

        qname = obj["qualifiedName"]
        if not isinstance(qname, str) or not qname.strip():
            raise proto_err(method, f"{ctx}.qualifiedName must be a non-blank string.")

        kind = obj["kind"]
        if origin == "file":
            if not isinstance(kind, str) or kind not in _VALID_EXTERNAL_FILE_KINDS:
                raise proto_err(method, f"{ctx}.kind invalid for origin 'file': {kind!r}.")
            uri = obj["uri"]
            if not isinstance(uri, str) or not uri.startswith("file://") or "?" in uri or "#" in uri:
                raise proto_err(method, f"{ctx}.uri must be a canonical file:// URI without query/fragment.")
            parsed = urlparse(uri)
            if parsed.scheme != "file" or not parsed.path.startswith("/"):
                raise proto_err(method, f"{ctx}.uri must be a canonical absolute file:// URI.")
            decoded_uri_path = unquote(parsed.path).replace("\\", "/")
            if ".." in pathlib.PurePosixPath(parsed.path).parts or ".." in pathlib.PurePosixPath(decoded_uri_path).parts:
                raise proto_err(method, f"{ctx}.uri must be canonical without '..' segments.")
            try:
                uri_path = PathUtils.uri_to_path(uri)
            except (ValueError, OSError) as exc:
                raise proto_err(method, f"{ctx}.uri is not a valid file URI: {exc}") from exc
            if not (os.path.isabs(uri_path) or _WINDOWS_ABS_PATH_RE.match(uri_path)):
                raise proto_err(method, f"{ctx}.uri must resolve to an absolute path.")
            if ".." in pathlib.PurePosixPath(uri_path.replace("\\", "/")).parts:
                raise proto_err(method, f"{ctx}.uri must be canonical without '..' segments.")
            return FileExternalTarget(qualified_name=qname, kind=cast(ExternalFileTargetKind, kind), uri=uri)

        if origin == "metadata":
            if not isinstance(kind, str) or kind not in _VALID_EXTERNAL_METADATA_KINDS:
                raise proto_err(method, f"{ctx}.kind invalid for origin 'metadata': {kind!r}.")
            return MetadataExternalTarget(qualified_name=qname, kind=cast(ExternalMetadataTargetKind, kind))

        if kind != "builtin":
            raise proto_err(method, f"{ctx}.kind must be 'builtin' for origin 'builtin', got {kind!r}.")
        return BuiltinExternalTarget(qualified_name=qname)

    @staticmethod
    def external_callee_identity(target: ExternalNavigationTarget) -> tuple[str, str, str, str | None]:
        """Return the canonical identity while preserving the first URI spelling for display."""
        file_key: str | None = None
        if isinstance(target, FileExternalTarget):
            try:
                file_key = MatlabSourceTable.file_key(target.uri)
            except (ValueError, OSError):
                file_key = target.uri.lower()
        return (target.origin, target.qualified_name, target.kind, file_key)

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

    @classmethod
    def parse_candidate_records(
        cls,
        raw_candidates: object,
        *,
        files: MatlabNavigationFiles,
        method: str,
        context: str,
        referenced_local_ids: set[str],
    ) -> tuple[_CandidateSpec, ...]:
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
                target = cls.parse_external_target(cand["externalTarget"], method, f"{cand_context}.externalTarget")
                specs.append(_ExternalCandidateSpec(label=label, target=target))
            elif kind == "label":
                if cand.keys() != {"kind", "label"}:
                    raise proto_err(method, f"{cand_context} label candidate has invalid keys.")
                specs.append(_LabelCandidateSpec(label=label))
            else:
                raise proto_err(method, f"{cand_context}.kind must be 'local', 'external', or 'label'.")
        return tuple(specs)

    @classmethod
    def decode(
        cls,
        response: object,
        *,
        method: str,
        submitted_target: OutgoingTarget,
    ) -> MatlabDecodedOutgoingResponse | MatlabUnsupportedOutgoingResponse:
        if not isinstance(response, dict):
            raise proto_err(method, f"expected object, got {type(response).__name__}.")
        payload = cast(dict[str, Any], response)
        outcome = payload.get("outcome")
        if outcome == "unsupported":
            reason = payload.get("reason")
            if payload.keys() != {"outcome", "reason"} or not isinstance(reason, str) or not reason.strip():
                raise proto_err(method, "unsupported outcome requires only a non-blank reason.")
            return MatlabUnsupportedOutgoingResponse(reason=reason)

        if outcome != "analyzed" or payload.keys() not in (_OUTGOING_ANALYZED_KEYS, _OUTGOING_ANALYZED_PROTOTYPE_KEYS):
            raise proto_err(method, "invalid outcome or analyzed fields.")
        files = MatlabNavigationFiles(payload["files"], method, submitted_target.source)
        raw_callees = payload["callees"]
        if not isinstance(raw_callees, list):
            raise proto_err(method, "'callees' must be a list.")
        raw_issues = payload["issues"]
        if not isinstance(raw_issues, list):
            raise proto_err(method, "'issues' must be a list.")
        raw_sites = payload["sites"]
        if not isinstance(raw_sites, list):
            raise proto_err(method, "'sites' must be a list.")

        caller = cls._decode_caller(payload, files, method, submitted_target)
        referenced_ids: set[str] = {caller.caller_id}
        if caller.prototype_id is not None:
            referenced_ids.add(caller.prototype_id)
        callees = cls._decode_callees(raw_callees, files, method, referenced_ids)
        issues = cls._decode_issues(raw_issues, files, method, referenced_ids)
        sites = cls._decode_sites(raw_sites, method, len(callees), len(issues))
        files.require_exact_coverage(referenced_ids)

        return MatlabDecodedOutgoingResponse(
            files=files,
            caller_id=caller.caller_id,
            caller_kind=caller.caller_kind,
            prototype_id=caller.prototype_id,
            callees=callees,
            issues=issues,
            sites=sites,
        )

    @staticmethod
    def _decode_caller(
        payload: dict[str, Any],
        files: MatlabNavigationFiles,
        method: str,
        submitted_target: OutgoingTarget,
    ) -> _OutgoingCallerSelection:
        caller_id = payload["callerId"]
        if not isinstance(caller_id, str) or caller_id not in files:
            raise proto_err(method, f"callerId {caller_id!r} not found in files.")
        caller_kind = payload["callerKind"]
        if not isinstance(caller_kind, str) or caller_kind not in _VALID_OUTGOING_CALLER_KINDS:
            raise proto_err(method, f"invalid callerKind {caller_kind!r}.")

        caller_wire = files.entity(caller_id)
        if caller_kind == "script":
            if caller_wire.entity_kind != "file":
                raise proto_err(method, f"script caller must have entityKind 'file', got {caller_wire.entity_kind!r}.")
        elif caller_wire.entity_kind != "symbol" or caller_wire.symbol_kind not in _CALLABLE_CALLER_SYMBOL_KINDS:
            raise proto_err(
                method,
                f"callable caller must be a function/method/constructor symbol, got {caller_wire.entity_kind!r}/{caller_wire.symbol_kind!r}.",
            )
        if isinstance(submitted_target, ScriptTarget) and caller_kind != "script":
            raise proto_err(method, f"script request must resolve to callerKind 'script', got {caller_kind!r}.")
        if isinstance(submitted_target, BoundNameTarget) and caller_kind == "script":
            raise proto_err(method, "named outgoing request must not resolve to callerKind 'script'.")

        prototype_id: str | None = None
        if "prototypeId" in payload:
            raw_proto_id = payload["prototypeId"]
            if not isinstance(raw_proto_id, str) or raw_proto_id not in files:
                raise proto_err(method, f"prototypeId {raw_proto_id!r} not found in files.")
            if raw_proto_id == caller_id:
                raise proto_err(method, "prototypeId must be distinct from callerId.")
            if isinstance(submitted_target, ScriptTarget) or caller_kind not in ("method", "static_method", "constructor"):
                raise proto_err(method, f"prototypeId is only valid for method/constructor callers, not {caller_kind!r}.")
            proto_ent = files.entity(raw_proto_id)
            if (
                proto_ent.entity_kind != "symbol"
                or proto_ent.declaration_role != "prototype"
                or proto_ent.symbol_kind not in _CALLABLE_CALLER_SYMBOL_KINDS
            ):
                raise proto_err(method, f"prototypeId {raw_proto_id!r} does not reference a valid method prototype entity.")
            prototype_id = raw_proto_id

        return _OutgoingCallerSelection(
            caller_id=caller_id,
            caller_kind=cast(OutgoingCallerKind, caller_kind),
            prototype_id=prototype_id,
        )

    @classmethod
    def _decode_callees(
        cls,
        raw_callees: list[Any],
        files: MatlabNavigationFiles,
        method: str,
        referenced_ids: set[str],
    ) -> tuple[_CalleeSpec, ...]:
        callee_specs: list[_CalleeSpec] = []
        seen_callee_identities: set[tuple[str | None, ...]] = set()
        for cidx, raw_callee in enumerate(raw_callees):
            ctx = f"callees[{cidx}]"
            if not isinstance(raw_callee, dict):
                raise proto_err(method, f"{ctx} must be an object.")
            cobj = cast(dict[str, Any], raw_callee)
            if any(value is None for value in cobj.values()):
                raise proto_err(method, f"{ctx} fields must not be null.")
            ckind = cobj.get("kind")
            if ckind == "entity":
                if cobj.keys() != _CALLEE_ENTITY_KEYS:
                    raise proto_err(method, f"{ctx} entity callee has invalid keys {sorted(cobj.keys())}.")
                entity_id = cobj["entityId"]
                if not isinstance(entity_id, str) or entity_id not in files:
                    raise proto_err(method, f"{ctx}.entityId {entity_id!r} not found in files.")
                target_kind = cobj["targetKind"]
                if not isinstance(target_kind, str) or target_kind not in _VALID_OUTGOING_TARGET_KINDS or target_kind == "unknown":
                    raise proto_err(method, f"{ctx}.targetKind invalid for a local entity: {target_kind!r}.")
                entity = files.entity(entity_id)
                if entity.entity_kind == "file":
                    if target_kind != "script":
                        raise proto_err(method, f"{ctx} file target requires targetKind 'script'.")
                elif entity.entity_kind == "symbol":
                    if entity.symbol_kind not in _CALLABLE_TARGET_SYMBOL_KINDS:
                        raise proto_err(method, f"{ctx} local symbol target must be callable.")
                    if target_kind in ("script", "builtin"):
                        raise proto_err(method, f"{ctx} local symbol target cannot have targetKind {target_kind!r}.")
                else:
                    raise proto_err(method, f"{ctx} local target cannot have entityKind {entity.entity_kind!r}.")
                identity: tuple[str | None, ...] = ("entity", entity_id)
                if identity in seen_callee_identities:
                    raise proto_err(method, f"{ctx} duplicates local callee entity {entity_id!r}.")
                seen_callee_identities.add(identity)
                referenced_ids.add(entity_id)
                callee_specs.append(_LocalCalleeSpec(entity_id=entity_id, target_kind=cast(OutgoingCallTargetKind, target_kind)))
            elif ckind == "external":
                if cobj.keys() != _CALLEE_EXTERNAL_KEYS:
                    raise proto_err(method, f"{ctx} external callee has invalid keys {sorted(cobj.keys())}.")
                external = cls.parse_external_target(cobj["externalTarget"], method, f"{ctx}.externalTarget")
                if external.kind not in _CALLABLE_EXTERNAL_KINDS:
                    raise proto_err(method, f"{ctx}.externalTarget.kind {external.kind!r} is not callable.")
                identity = cls.external_callee_identity(external)
                if identity in seen_callee_identities:
                    raise proto_err(method, f"{ctx} duplicates an earlier external callee identity.")
                seen_callee_identities.add(identity)
                callee_specs.append(_ExternalCalleeSpec(target=external))
            else:
                raise proto_err(method, f"{ctx}.kind must be 'entity' or 'external', got {ckind!r}.")
        return tuple(callee_specs)

    @classmethod
    def _decode_issues(
        cls,
        raw_issues: list[Any],
        files: MatlabNavigationFiles,
        method: str,
        referenced_ids: set[str],
    ) -> tuple[_ParsedOutgoingIssue, ...]:
        issue_specs: list[_ParsedOutgoingIssue] = []
        for idx, raw_issue in enumerate(raw_issues):
            ctx = f"issues[{idx}]"
            if not isinstance(raw_issue, dict):
                raise proto_err(method, f"{ctx} must be an object.")
            issue_obj = cast(dict[str, Any], raw_issue)
            if any(value is None for value in issue_obj.values()):
                raise proto_err(method, f"{ctx} fields must not be null.")
            issue = issue_obj.get("issue")
            if not isinstance(issue, str) or issue not in _VALID_WIRE_OUTGOING_UNRESOLVED_KINDS:
                raise proto_err(method, f"{ctx}.issue invalid: {issue!r}.")

            reason = ""
            ambiguity_codes: tuple[AmbiguityCode, ...] = ()
            if issue == "ambiguous":
                if issue_obj.keys() != {"issue", "ambiguityCodes", "candidates"}:
                    raise proto_err(method, f"{ctx} ambiguous keys {sorted(issue_obj.keys())} are invalid.")
                ambiguity_codes = cls.parse_ambiguity_codes(issue_obj["ambiguityCodes"], method, f"{ctx}.ambiguityCodes")
            else:
                if issue_obj.keys() != {"issue", "reason", "candidates"}:
                    raise proto_err(method, f"{ctx} unresolved keys {sorted(issue_obj.keys())} are invalid.")
                reason = issue_obj["reason"]
                if not isinstance(reason, str) or not reason.strip():
                    raise proto_err(method, f"{ctx}.reason must be a non-blank string.")
            candidates = cls.parse_candidate_records(
                issue_obj["candidates"],
                files=files,
                method=method,
                context=f"{ctx}.candidates",
                referenced_local_ids=referenced_ids,
            )
            if issue == "ambiguous":
                issue_specs.append(_ParsedAmbiguousOutgoingIssue(issue="ambiguous", ambiguity_codes=ambiguity_codes, candidates=candidates))
            else:
                issue_specs.append(
                    _ParsedReasonOutgoingIssue(issue=cast(_ReasonOutgoingIssueKind, issue), reason=reason, candidates=candidates)
                )
        return tuple(issue_specs)

    @staticmethod
    def _decode_sites(
        raw_sites: list[Any],
        method: str,
        callee_count: int,
        issue_count: int,
    ) -> tuple[_ParsedOutgoingCallSite, ...]:
        callee_ids = _FirstUseIndex(
            "calleeIds must be assigned in first-use order.",
            "every callee row must have at least one referring edge.",
        )
        issue_ids = _FirstUseIndex(
            "issueIds must be assigned in first-use order.",
            "every issue row must have at least one referring site.",
        )
        parsed_sites: list[_ParsedOutgoingCallSite] = []
        for idx, raw_site in enumerate(raw_sites):
            if not isinstance(raw_site, dict):
                raise proto_err(method, f"sites[{idx}] must be an object.")
            site_obj = cast(dict[str, Any], raw_site)
            for key in site_obj:
                if site_obj[key] is None:
                    raise proto_err(method, f"sites[{idx}].{key} must not be null.")
            site_range = parse_range(site_obj.get("range"), method, f"sites[{idx}].range")
            expression = site_obj.get("expression")
            if not isinstance(expression, str) or not expression:
                raise proto_err(method, f"sites[{idx}].expression must be a non-empty string.")

            if "edges" in site_obj:
                if site_obj.keys() != _RESOLVED_SITE_KEYS:
                    raise proto_err(method, f"sites[{idx}] resolved keys {sorted(site_obj.keys())} are invalid.")
                raw_edges = site_obj["edges"]
                if not isinstance(raw_edges, list) or not raw_edges:
                    raise proto_err(method, f"sites[{idx}].edges must be a non-empty list.")
                parsed_edges: list[_ParsedCallEdge] = []
                for eidx, raw_edge in enumerate(raw_edges):
                    edge_context = f"sites[{idx}].edges[{eidx}]"
                    if not isinstance(raw_edge, dict):
                        raise proto_err(method, f"{edge_context} must be an object.")
                    edge_obj = cast(dict[str, Any], raw_edge)
                    if edge_obj.keys() != _EDGE_KEYS:
                        raise proto_err(method, f"{edge_context} has invalid keys {sorted(edge_obj.keys())}.")
                    callee_id = edge_obj["calleeId"]
                    edge_kind = edge_obj["edgeKind"]
                    is_virtual = edge_obj["isVirtualDispatch"]
                    callee_ids.validate(callee_id, callee_count, method, f"{edge_context}.calleeId")
                    if not isinstance(edge_kind, str) or edge_kind not in _VALID_OUTGOING_EDGE_KINDS:
                        raise proto_err(method, f"{edge_context}.edgeKind invalid: {edge_kind!r}.")
                    if type(is_virtual) is not bool:
                        raise proto_err(method, f"{edge_context}.isVirtualDispatch must be bool.")
                    callee_ids.accept(callee_id, method)
                    parsed_edges.append(
                        _ParsedCallEdge(
                            callee_id=callee_id,
                            edge_kind=cast(OutgoingCallEdgeKind, edge_kind),
                            is_virtual_dispatch=is_virtual,
                        )
                    )
                parsed_sites.append(_ParsedResolvedCallSite(range=site_range, expression=expression, edges=tuple(parsed_edges)))
            elif "issueId" in site_obj:
                if site_obj.keys() != _UNRESOLVED_SITE_KEYS:
                    raise proto_err(method, f"sites[{idx}] unresolved keys {sorted(site_obj.keys())} are invalid.")
                issue_id = site_obj["issueId"]
                issue_ids.validate(issue_id, issue_count, method, f"sites[{idx}].issueId")
                issue_ids.accept(issue_id, method)
                parsed_sites.append(_ParsedUnresolvedCallSite(range=site_range, expression=expression, issue_id=issue_id))
            else:
                raise proto_err(method, f"sites[{idx}] must contain exactly one of 'edges' or 'issueId'.")

        callee_ids.require_complete(callee_count, method)
        issue_ids.require_complete(issue_count, method)
        return tuple(parsed_sites)
