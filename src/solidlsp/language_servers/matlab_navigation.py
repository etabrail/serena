"""
MATLAB implementation of :class:`AuthoritativeNavigation`.

Owns wire encoding, strict closed-key response validation and closure verification,
project admission policy enforcement, source-verified body materialization, and structured
target-selection error mapping for ``matlab/definitionWithStatus``,
``matlab/referencesWithStatus``, and ``matlab/resolveImplementations``.
"""

# SPDX-License-Identifier: MIT

from __future__ import annotations

import os
import pathlib
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar, Literal, cast, get_args
from urllib.parse import unquote, urlparse

from solidlsp.language_servers.matlab_diagnostics import MatlabCandidateDiagnostics, MatlabEvidencePaths, MatlabFileDiagnostics
from solidlsp.language_servers.matlab_navigation_files import (
    MatlabNavigationEntity,
    MatlabNavigationFiles,
    MatlabUnresolvedOwner,
    parse_range,
    range_within,
)
from solidlsp.language_servers.matlab_selectors import MatlabSelectorEncoder
from solidlsp.language_servers.matlab_sources import MatlabSourceTable
from solidlsp.ls import (
    DroppedLocationReason,
    SymbolBody,
    SymbolQueryNamePathSelector,
    SymbolQueryQualifiedNameSelector,
)
from solidlsp.ls_exceptions import SolidLSPException, StaleSymbolSourceError
from solidlsp.ls_types import SymbolKind
from solidlsp.ls_utils import PathUtils
from solidlsp.lsp_protocol_handler.lsp_types import LSPErrorCodes
from solidlsp.lsp_protocol_handler.server import LSPError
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
    BuiltinExternalTarget,
    CallEdge,
    DroppedNavigationDiagnostic,
    DroppedReferenceLocation,
    ExternalDefinitionCandidate,
    ExternalFileTargetKind,
    ExternalMetadataTargetKind,
    ExternalNavigationTarget,
    FileExternalTarget,
    ImplementationCoverage,
    LabelOnlyDefinitionCandidate,
    LocalDefinitionCandidate,
    MetadataExternalTarget,
    NamedNavigationSelector,
    NavigationCoverageCause,
    NavigationDefinitionCandidate,
    NavigationDroppedLocation,
    NavigationEntity,
    NavigationHierarchyCycle,
    NavigationNamePathSelector,
    NavigationPathSegment,
    NavigationQualifiedNameSelector,
    NavigationRange,
    NavigationUnresolvedSuperclass,
    OutgoingCallEdgeKind,
    OutgoingCallerKind,
    OutgoingCallSite,
    OutgoingCallTargetKind,
    OutgoingCallUnresolvedKind,
    OutgoingTarget,
    ReferenceCoverage,
    ReferenceSymbolScope,
    ResolvedCallSite,
    ScriptTarget,
    UnresolvedCallSite,
    WorkspaceCallee,
)
from solidlsp.symbol_source import (
    OpenSourceEvidence,
    SymbolSourceSnapshot,
    SymbolSourceVerifier,
    VerifiedSourceView,
)

if TYPE_CHECKING:
    from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer

_VALID_EXTERNAL_FILE_KINDS = frozenset(get_args(ExternalFileTargetKind))
_VALID_EXTERNAL_METADATA_KINDS = frozenset(get_args(ExternalMetadataTargetKind))
_CALLABLE_EXTERNAL_KINDS = frozenset({"class", "function", "method", "builtin", "script", "unknown"})
_FILE_EXTERNAL_TARGET_KEYS = frozenset({"origin", "qualifiedName", "kind", "uri"})
_PATHLESS_EXTERNAL_TARGET_KEYS = frozenset({"origin", "qualifiedName", "kind"})
_VALID_SYMBOL_SCOPES = frozenset(get_args(ReferenceSymbolScope))
_BASE_NAVIGATION_LIMITATIONS = frozenset({"workspace_discovery", "release_unavailable"})
_IMPLEMENTATION_NAVIGATION_LIMITATIONS = _BASE_NAVIGATION_LIMITATIONS | {"unverified_implementation"}
_VALID_OUTGOING_CALLER_KINDS = frozenset(get_args(OutgoingCallerKind))
_VALID_OUTGOING_TARGET_KINDS = frozenset(get_args(OutgoingCallTargetKind))
_VALID_OUTGOING_EDGE_KINDS = frozenset(get_args(OutgoingCallEdgeKind))
_OUTGOING_ANALYZED_KEYS = frozenset({"outcome", "callerId", "callerKind", "callees", "issues", "sites", "files"})
_OUTGOING_ANALYZED_PROTOTYPE_KEYS = _OUTGOING_ANALYZED_KEYS | {"prototypeId"}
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
_VALID_WIRE_OUTGOING_UNRESOLVED_KINDS = frozenset(get_args(_ReasonOutgoingIssueKind)) | {"ambiguous"}
_CALLABLE_CALLER_SYMBOL_KINDS = frozenset({SymbolKind.Function, SymbolKind.Method, SymbolKind.Constructor})
_CALLABLE_TARGET_SYMBOL_KINDS = frozenset({SymbolKind.Function, SymbolKind.Method, SymbolKind.Constructor, SymbolKind.Class})
_WINDOWS_ABS_PATH_RE = re.compile(r"^[A-Za-z]:[\\/]|^\\\\")


@dataclass(frozen=True, kw_only=True)
class _SourceAdmission:
    """Workspace decision for each URI in a navigation response."""

    snapshots: dict[str, SymbolSourceSnapshot]
    rejected: dict[str, DroppedLocationReason]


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
class _CandidateAdmission:
    candidates: tuple[NavigationDefinitionCandidate, ...]
    dropped: tuple[NavigationDroppedLocation, ...]


@dataclass(frozen=True, kw_only=True)
class _AdmittedOutgoingIssue:
    issue: OutgoingCallUnresolvedKind
    reason: str
    ambiguity_codes: tuple[AmbiguityCode, ...]
    admission: _CandidateAdmission


_AMBIGUITY_EXPLANATIONS: dict[AmbiguityCode, str] = {
    "import_scope": "The imports in this scope do not identify one declaration.",
    "wildcard_import": "More than one wildcard import matches this name.",
    "inherited_member": "More than one superclass defines this member.",
    "inherited_property_type": "Superclasses specify different types for this property.",
}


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

    def __init__(self, language_server: MatlabLanguageServer) -> None:
        self._ls = language_server

    def validate_source_path(self, relative_file_path: str, source: SymbolSourceSnapshot | None = None) -> None:
        # require one physical file for the relative path, absolute path and URI
        path, clean_relative, admitted_uri = self._admit_local_input_path(relative_file_path)
        if source is None:
            return
        uri = urlparse(source.uri)
        if (
            uri.scheme != "file"
            or uri.query
            or uri.fragment
            or MatlabSourceTable.file_key(source.uri) != MatlabSourceTable.file_key(admitted_uri)
            or self._ls._norm_platform_path(source.relative_path) != self._ls._norm_platform_path(clean_relative)
            or self._ls._norm_platform_path(source.absolute_path) != self._ls._norm_platform_path(path)
        ):
            raise ValueError(f"Target source does not match admitted relative_path {relative_file_path!r}.")

    def capture_source_view(self, relative_file_path: str) -> tuple[SymbolSourceSnapshot, VerifiedSourceView]:
        # validate session and local path policy before touching disk or buffers
        self._ls._require_protocol_session()
        abs_path, clean_rel_path, uri = self._admit_local_input_path(relative_file_path)
        open_buf = self._ls.find_open_buffer_for_path(abs_path)
        return SymbolSourceVerifier.capture_current_source(
            uri=uri,
            abs_path=abs_path,
            relative_path=clean_rel_path,
            open_buffer=open_buf,
        )

    def resolve_definition(
        self,
        target: BoundPositionTarget,
        *,
        include_body: bool = False,
    ) -> AuthoritativeDefinitionResult:
        self._ls._require_protocol_session()
        if not isinstance(target, BoundPositionTarget):
            raise TypeError(f"Expected BoundPositionTarget, got {type(target).__name__}.")

        payload = {"target": self.encode_bound_target(target)}
        raw_response = self._ls.server.send_request(self.METHOD_DEFINITION, payload)
        return self._decode_and_admit_definition_response(raw_response, source=target.source, include_body=include_body)

    def parse_named_selector(self, name_path: str) -> NamedNavigationSelector:
        """
        Parses ``name_path`` using MATLAB's canonical selector grammar restricted to exact/suffix modes.
        """
        parsed = self._ls.parse_symbol_query_selector(name_path, substring_matching=False)
        if not isinstance(parsed, SymbolQueryNamePathSelector | SymbolQueryQualifiedNameSelector):
            raise ValueError(f"Unsupported selector type: {type(parsed).__name__}.")
        if parsed.match_mode not in ("exact", "suffix"):
            raise ValueError(f"Unsupported named reference match mode: {parsed.match_mode!r}.")
        match_mode: Literal["exact", "suffix"] = "exact" if parsed.match_mode == "exact" else "suffix"
        if isinstance(parsed, SymbolQueryNamePathSelector):
            return NavigationNamePathSelector(
                segments=tuple(NavigationPathSegment(name=seg.name, overload_index=seg.overload_index) for seg in parsed.segments),
                match_mode=match_mode,
            )
        return NavigationQualifiedNameSelector(
            qualified_path=parsed.qualified_path,
            overload_index=parsed.overload_index,
            local_segments=tuple(NavigationPathSegment(name=seg.name, overload_index=seg.overload_index) for seg in parsed.local_segments),
            match_mode=match_mode,
        )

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
        payload = {
            "target": self.encode_bound_target(target),
            "includeDeclaration": include_declaration,
            "includeImports": include_imports,
        }
        try:
            raw_response = self._ls.server.send_request(self.METHOD_REFERENCES, payload)
        except SolidLSPException as exc:
            self.raise_if_target_selection_error(exc, method=self.METHOD_REFERENCES)
            raise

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
        payload = {"target": self.encode_bound_target(target)}
        try:
            raw_response = self._ls.server.send_request(self.METHOD_IMPLEMENTATIONS, payload)
        except SolidLSPException as exc:
            self.raise_if_target_selection_error(exc, method=self.METHOD_IMPLEMENTATIONS)
            raise

        return self._decode_and_admit_implementations_response(raw_response, submitted_target=target, include_body=include_body)

    def resolve_outgoing_calls(self, target: OutgoingTarget) -> AuthoritativeOutgoingResult:
        self._ls._require_protocol_session()

        if not isinstance(target, OutgoingTarget):
            raise TypeError(f"Expected a source-bound name or script target, got {type(target).__name__}.")
        payload = {"target": self.encode_bound_target(target)}
        try:
            raw_response = self._ls.server.send_request(self.METHOD_OUTGOING_CALLS, payload)
        except SolidLSPException as exc:
            self.raise_if_target_selection_error(exc, method=self.METHOD_OUTGOING_CALLS)
            raise

        return self._decode_and_admit_outgoing_response(raw_response, submitted_target=target)

    # ------------------------------------------------------------------
    # Wire encoding
    # ------------------------------------------------------------------

    def encode_bound_target(self, target: BoundSymbolTarget | ScriptTarget) -> dict[str, Any]:
        """Encode the selected file and revision without refreshing the original snapshot."""
        if not isinstance(target, BoundSymbolTarget | ScriptTarget) or not isinstance(target.source, SymbolSourceSnapshot):
            raise TypeError("Expected a source-bound MATLAB target.")

        source = target.source
        self.validate_source_path(source.relative_path, source)

        # include the original evidence for every selection kind
        record = self._encode_source_record(source)
        if isinstance(target, BoundPositionTarget):
            return {"kind": "position", "source": record, "position": target.position.to_lsp_position()}
        if isinstance(target, BoundNameTarget):
            return {"kind": "name", "source": record, "selector": MatlabSelectorEncoder.encode_action(target.selector)}
        return {"kind": "script", "source": record}

    @staticmethod
    def _encode_source_record(source: SymbolSourceSnapshot) -> dict[str, Any]:
        if isinstance(source.evidence, OpenSourceEvidence):
            return {
                "uri": source.uri,
                "lifecycleState": "open",
                "openVersion": source.evidence.open_version,
                "textUtf8Sha256": source.evidence.text_utf8_sha256,
            }
        return {
            "uri": source.uri,
            "lifecycleState": "closed",
            "rawByteSha256": source.evidence.raw_byte_sha256,
        }

    # ------------------------------------------------------------------
    # Structured target-selection error mapping
    # ------------------------------------------------------------------

    @staticmethod
    def raise_if_target_selection_error(exc: SolidLSPException, *, method: str) -> None:
        cause = exc.cause
        if not isinstance(cause, LSPError) or cause.code != LSPErrorCodes.RequestFailed:
            return
        data = getattr(cause, "data", None)
        if not isinstance(data, dict):
            return
        reason = data.get("reason")
        if reason not in ("target_not_found", "target_ambiguous", "target_incomplete"):
            return

        message = data.get("message")
        if not isinstance(message, str) or not message.strip():
            raise SolidLSPException(f"Invalid {method} selection error data: missing message ({data!r}).")

        # validate closed error-data keys strictly
        allowed_keys = {"reason", "message"}
        if reason == "target_ambiguous":
            allowed_keys.add("candidates")
        elif reason == "target_incomplete":
            allowed_keys.add("failedFiles")
        unknown_keys = set(data.keys()) - allowed_keys
        if unknown_keys:
            raise SolidLSPException(f"Invalid {method} selection error data: unexpected keys {sorted(unknown_keys)}.")

        if reason == "target_ambiguous" and "candidates" in data:
            raw_cands = data["candidates"]
            if not isinstance(raw_cands, list):
                raise SolidLSPException("Invalid selection error data: 'candidates' must be a list.")
            labels: list[str] = []
            for item in raw_cands:
                if not isinstance(item, dict) or set(item.keys()) != {"label", "uri"}:
                    raise SolidLSPException(f"Invalid selection error candidate record: {item!r}.")
                if not isinstance(item["label"], str) or not item["label"] or not isinstance(item["uri"], str) or not item["uri"]:
                    raise SolidLSPException(f"Invalid selection error candidate values: {item!r}.")
                labels.append(item["label"])
            suffix = f" Candidates: {', '.join(labels)}." if labels else ""
            raise ValueError(f"{message}{suffix}") from exc

        if reason == "target_incomplete" and "failedFiles" in data:
            raw_failed = data["failedFiles"]
            if not isinstance(raw_failed, list):
                raise SolidLSPException("Invalid selection error data: 'failedFiles' must be a list.")
            details: list[str] = []
            for item in raw_failed:
                if not isinstance(item, dict) or set(item.keys()) != {"uri", "reason"}:
                    raise SolidLSPException(f"Invalid selection error failedFiles record: {item!r}.")
                if not isinstance(item["uri"], str) or not item["uri"] or not isinstance(item["reason"], str) or not item["reason"]:
                    raise SolidLSPException(f"Invalid selection error failedFiles values: {item!r}.")
                details.append(f"{item['uri']} ({item['reason']})")
            suffix = f" Failed files: {', '.join(details)}." if details else ""
            raise ValueError(f"{message}{suffix}") from exc

        raise ValueError(message) from exc

    # ------------------------------------------------------------------
    # Local path admission
    # ------------------------------------------------------------------

    def _admit_local_input_path(self, relative_file_path: str) -> tuple[str, str, str]:
        if not PathUtils.is_clean_relative_path(relative_file_path):
            raise ValueError(f"relative_file_path must be a clean repository-relative path without '..': {relative_file_path!r}")

        repo_root = self._ls.repository_root_path
        abs_path = os.path.normpath(os.path.join(repo_root, relative_file_path))
        is_trusted = bool(getattr(self._ls.config, "is_project_trusted", False))

        if not self._ls._is_path_within_folder(abs_path, repo_root):
            raise ValueError(f"Path {relative_file_path!r} resolves outside the repository root.")

        # match configured folders before traversing the selected path
        rel_clean = os.path.relpath(abs_path, repo_root)
        try:
            resolved_root = str(pathlib.Path(repo_root).resolve())
            folders = getattr(self._ls, "_abs_workspace_folders_all", [resolved_root])
            candidate = os.path.join(resolved_root, rel_clean)
            if not any(self._ls._is_path_within_folder(candidate, folder) for folder in folders):
                raise ValueError(f"Path {relative_file_path!r} is outside the configured workspaces.")

            # a trusted link can redirect a selection to a different physical folder
            if not is_trusted and self._ls._has_symlink_or_junction_on_path(repo_root, abs_path, include_root=True):
                raise ValueError(f"Path {relative_file_path!r} traverses a symlink/junction in an untrusted project.")
            resolved_abs = str(pathlib.Path(abs_path).resolve())
            if not self._ls._is_path_within_folder(resolved_abs, resolved_root):
                raise ValueError(f"Path {relative_file_path!r} resolves outside the repository root.")
            if not any(self._ls._is_path_within_folder(resolved_abs, folder) for folder in folders):
                raise ValueError(f"Path {relative_file_path!r} resolves outside the configured workspaces.")
        except OSError as exc:
            raise ValueError(f"Path {relative_file_path!r} cannot be resolved safely: {exc}") from exc

        if self._ls.is_ignored_path(rel_clean, check_path_for_ignored_dirnames=True):
            raise ValueError(f"Path {relative_file_path!r} is ignored by project policy.")

        uri = pathlib.Path(abs_path).as_uri()
        return abs_path, rel_clean, uri

    def _admit_sources(
        self,
        sources: MatlabSourceTable,
        *,
        required_role: str | None = None,
    ) -> _SourceAdmission:
        """Bind each source to one workspace file and retain the reason for each rejected URI."""
        admitted: dict[str, SymbolSourceSnapshot] = {}
        rejected: dict[str, DroppedLocationReason] = {}
        for uri in sources.uris:
            # reject required declarations immediately and retain optional drops for completeness reporting
            abs_path, rel_path, reason = self._ls._normalize_workspace_file_uri(uri, require_exists=True)
            if reason is not None or abs_path is None or rel_path is None:
                rejected[uri] = reason or "outside_repository"
                if required_role is not None:
                    label = self._format_admission_refusal_target(uri, rejected[uri])
                    raise ValueError(f"{required_role} at {label} was rejected by project admission policy ({rejected[uri]}).")
                continue

            admitted[uri] = sources.admit(uri, abs_path, rel_path)

        return _SourceAdmission(snapshots=admitted, rejected=rejected)

    @staticmethod
    def _format_admission_refusal_target(uri: str, reject_reason: str | None) -> str:
        if reject_reason == "outside_repository":
            return "outside-repository path"
        return f"'{uri}'"

    # ------------------------------------------------------------------
    # Strict primitive wire validators
    # ------------------------------------------------------------------

    @staticmethod
    def _proto_err(method: str, detail: str) -> SolidLSPException:
        return SolidLSPException(f"Invalid {method} response: {detail}")

    @classmethod
    def _validate_named_target_uri(cls, method: str, submitted_target: BoundSymbolTarget, uri: str) -> None:
        """Require a local named target to identify the selected physical file."""
        if isinstance(submitted_target, BoundNameTarget) and MatlabSourceTable.file_key(uri) != MatlabSourceTable.file_key(
            submitted_target.source.uri
        ):
            raise cls._proto_err(method, "named target URI does not match the requested file.")

    @classmethod
    def _parse_external_target(cls, raw: object, method: str, ctx: str) -> ExternalNavigationTarget:
        if not isinstance(raw, dict):
            raise cls._proto_err(method, f"{ctx} must be an object.")
        obj = cast(dict[str, Any], raw)
        keys = set(obj.keys())
        for k in keys:
            if obj[k] is None:
                raise cls._proto_err(method, f"{ctx}.{k} must not be null.")

        origin = obj.get("origin")
        if origin not in ("file", "metadata", "builtin"):
            raise cls._proto_err(method, f"{ctx}.origin must be 'file', 'metadata', or 'builtin', got {origin!r}.")

        expected_keys = _FILE_EXTERNAL_TARGET_KEYS if origin == "file" else _PATHLESS_EXTERNAL_TARGET_KEYS
        if keys != expected_keys:
            raise cls._proto_err(
                method,
                f"{ctx} keys {sorted(keys)} do not match exact '{origin}' externalTarget keys {sorted(expected_keys)}.",
            )

        qname = obj["qualifiedName"]
        if not isinstance(qname, str) or not qname.strip():
            raise cls._proto_err(method, f"{ctx}.qualifiedName must be a non-blank string.")

        kind = obj["kind"]
        if origin == "file":
            if not isinstance(kind, str) or kind not in _VALID_EXTERNAL_FILE_KINDS:
                raise cls._proto_err(method, f"{ctx}.kind invalid for origin 'file': {kind!r}.")
            uri = obj["uri"]
            if not isinstance(uri, str) or not uri.startswith("file://") or "?" in uri or "#" in uri:
                raise cls._proto_err(method, f"{ctx}.uri must be a canonical file:// URI without query/fragment.")
            parsed = urlparse(uri)
            if parsed.scheme != "file" or not parsed.path.startswith("/"):
                raise cls._proto_err(method, f"{ctx}.uri must be a canonical absolute file:// URI.")
            decoded_uri_path = unquote(parsed.path).replace("\\", "/")
            if ".." in pathlib.PurePosixPath(parsed.path).parts or ".." in pathlib.PurePosixPath(decoded_uri_path).parts:
                raise cls._proto_err(method, f"{ctx}.uri must be canonical without '..' segments.")
            try:
                uri_path = PathUtils.uri_to_path(uri)
            except (ValueError, OSError) as exc:
                raise cls._proto_err(method, f"{ctx}.uri is not a valid file URI: {exc}") from exc
            if not cls._is_absolute_fs_path(uri_path):
                raise cls._proto_err(method, f"{ctx}.uri must resolve to an absolute path.")
            if ".." in pathlib.PurePosixPath(uri_path.replace("\\", "/")).parts:
                raise cls._proto_err(method, f"{ctx}.uri must be canonical without '..' segments.")
            return FileExternalTarget(
                qualified_name=qname,
                kind=cast(ExternalFileTargetKind, kind),
                uri=uri,
            )

        if origin == "metadata":
            if not isinstance(kind, str) or kind not in _VALID_EXTERNAL_METADATA_KINDS:
                raise cls._proto_err(method, f"{ctx}.kind invalid for origin 'metadata': {kind!r}.")
            return MetadataExternalTarget(
                qualified_name=qname,
                kind=cast(ExternalMetadataTargetKind, kind),
            )

        if kind != "builtin":
            raise cls._proto_err(method, f"{ctx}.kind must be 'builtin' for origin 'builtin', got {kind!r}.")
        return BuiltinExternalTarget(qualified_name=qname)

    @staticmethod
    def _external_callee_identity(target: ExternalNavigationTarget) -> tuple[str, str, str, str | None]:
        """Canonical identity of an external callee, keeping the first URI spelling for display."""
        file_key: str | None = None
        if isinstance(target, FileExternalTarget):
            try:
                file_key = MatlabSourceTable.file_key(target.uri)
            except (ValueError, OSError):
                file_key = target.uri.lower()
        return (target.origin, target.qualified_name, target.kind, file_key)

    @classmethod
    def _parse_string_list(cls, raw: object, method: str, field_name: str) -> tuple[str, ...]:
        if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
            raise cls._proto_err(method, f"'{field_name}' must be a list of strings.")
        return cast(tuple[str, ...], tuple(raw))

    @classmethod
    def _parse_unresolved_superclasses(cls, raw: object, method: str) -> list[NavigationUnresolvedSuperclass]:
        if not isinstance(raw, list):
            raise cls._proto_err(method, "'unresolvedSuperclasses' must be a list.")
        out: list[NavigationUnresolvedSuperclass] = []
        expected_keys = {"subclassUri", "subclassName", "superclassName", "reason"}
        for idx, raw_item in enumerate(raw):
            if not isinstance(raw_item, dict):
                raise cls._proto_err(method, f"unresolvedSuperclasses[{idx}] must be an object.")
            item = cast(dict[str, Any], raw_item)
            if set(item.keys()) != expected_keys:
                raise cls._proto_err(method, f"unresolvedSuperclasses[{idx}] has invalid keys {sorted(item.keys())}.")
            subclass_uri = item["subclassUri"]
            subclass_name = item["subclassName"]
            superclass_name = item["superclassName"]
            reason = item["reason"]
            if (
                not isinstance(subclass_uri, str)
                or not subclass_uri.lower().startswith("file://")
                or not isinstance(subclass_name, str)
                or not subclass_name
                or not isinstance(superclass_name, str)
                or not superclass_name
                or not isinstance(reason, str)
                or not reason
            ):
                raise cls._proto_err(method, f"unresolvedSuperclasses[{idx}] has invalid field values.")
            out.append(
                NavigationUnresolvedSuperclass(
                    subclass_uri=subclass_uri,
                    subclass_name=subclass_name,
                    superclass_name=superclass_name,
                    reason=reason,
                )
            )
        return out

    @classmethod
    def _parse_cycles(cls, raw: object, method: str) -> list[NavigationHierarchyCycle]:
        if not isinstance(raw, list):
            raise cls._proto_err(method, "'cycles' must be a list.")
        out: list[NavigationHierarchyCycle] = []
        for idx, raw_item in enumerate(raw):
            if not isinstance(raw_item, dict):
                raise cls._proto_err(method, f"cycles[{idx}] must be an object.")
            item = cast(dict[str, Any], raw_item)
            if set(item.keys()) != {"classes", "uris"}:
                raise cls._proto_err(method, f"cycles[{idx}] has invalid keys {sorted(item.keys())}.")
            classes = cls._parse_string_list(item["classes"], method, f"cycles[{idx}].classes")
            if not classes or any(not c for c in classes):
                raise cls._proto_err(method, f"cycles[{idx}].classes must be a non-empty list of non-empty strings.")
            uris = cls._parse_string_list(item["uris"], method, f"cycles[{idx}].uris")
            if any(not u.lower().startswith("file://") for u in uris):
                raise cls._proto_err(method, f"cycles[{idx}].uris must contain file:// URIs.")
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
            raise cls._proto_err(method, "'target' must be an object.")
        obj = cast(dict[str, Any], raw)
        kind = obj.get("kind")
        if kind == "entity":
            if set(obj.keys()) != {"kind", "entityId"}:
                raise cls._proto_err(method, f"entity target has invalid keys {sorted(obj.keys())}.")
            eid = obj["entityId"]
            if not isinstance(eid, str) or eid not in files:
                raise cls._proto_err(method, f"target.entityId {eid!r} not found in files.")
            return eid, None
        if kind == "external":
            if set(obj.keys()) != {"kind", "externalTarget"}:
                raise cls._proto_err(method, f"external target has invalid keys {sorted(obj.keys())}.")
            ext = cls._parse_external_target(obj["externalTarget"], method, "target.externalTarget")
            return None, ext
        raise cls._proto_err(method, f"target.kind must be 'entity' or 'external', got {kind!r}.")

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
            raise self._proto_err(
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
            raise self._proto_err(method, f"expected object, got {type(response).__name__}.")
        payload = cast(dict[str, Any], response)
        outcome = payload.get("outcome")
        keys = {"outcome", "failedFiles", "skippedFiles"}
        reason: str | None = None
        limitations: tuple[NavigationCoverageCause, ...] = ()

        if outcome == "analyzed":
            keys.add("limitations")
            raw = self._parse_string_list(payload.get("limitations"), method, "limitations")
            allowed = _IMPLEMENTATION_NAVIGATION_LIMITATIONS if method == self.METHOD_IMPLEMENTATIONS else _BASE_NAVIGATION_LIMITATIONS
            unique = set(raw)
            if len(unique) != len(raw) or not unique.issubset(allowed):
                raise self._proto_err(method, "limitations must contain distinct codes supported by this method.")
            limitations = cast(tuple[NavigationCoverageCause, ...], raw)
        elif outcome == "unsupported":
            keys.add("reason")
            raw_reason = payload.get("reason")
            if not isinstance(raw_reason, str) or not raw_reason.strip():
                raise self._proto_err(method, "unsupported outcome requires a non-empty reason.")
            reason = self._ls._sanitize_reference_reason_text(raw_reason)
        else:
            raise self._proto_err(method, f"invalid outcome {outcome!r}.")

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
            raise self._proto_err(method, f"{outcome} requires exactly these non-null fields: {sorted(keys)}.")
        return _NavigationAnalysis(
            payload=payload,
            unsupported_reason=reason,
            limitations=limitations,
            failed_files=self._parse_string_list(payload["failedFiles"], method, "failedFiles"),
            skipped_files=self._parse_string_list(payload["skippedFiles"], method, "skippedFiles"),
        )

    # ------------------------------------------------------------------
    # Materialization with source verification
    # ------------------------------------------------------------------

    def _materialize_entity(
        self,
        entity: MatlabNavigationEntity,
        snapshot: SymbolSourceSnapshot,
        *,
        include_body: bool,
        views_cache: dict[SymbolSourceSnapshot, VerifiedSourceView],
    ) -> NavigationEntity:
        body: SymbolBody | None = None
        if include_body:
            verified_view = self._ls._get_verified_source_view(snapshot, views_cache)
            ent_range = entity.range
            start_line, start_col, end_line, end_col = verified_view.resolve_analysis_range(
                ent_range.start.line,
                ent_range.start.character,
                ent_range.end.line,
                ent_range.end.character,
            )
            body = SymbolBody(verified_view.analysis_lines, start_line, start_col, end_line, end_col)

        return NavigationEntity(
            id=entity.id,
            entity_kind=entity.entity_kind,
            uri=snapshot.uri,
            relative_path=snapshot.relative_path,
            absolute_path=snapshot.absolute_path,
            name=entity.name,
            name_path=entity.name_path,
            container_name=entity.container_name,
            symbol_kind=entity.symbol_kind,
            range=entity.range,
            selection_range=entity.selection_range,
            source_snapshot=snapshot,
            qualified_name=entity.qualified_name,
            overload_index=entity.overload_index,
            declaration_role=entity.declaration_role,
            body=body,
        )

    # ------------------------------------------------------------------
    # Ambiguity candidate decoding & admission
    # ------------------------------------------------------------------

    @classmethod
    def _parse_ambiguity_codes(cls, raw: object, method: str, context: str) -> tuple[AmbiguityCode, ...]:
        if not isinstance(raw, list) or not raw:
            raise cls._proto_err(method, f"{context} must be a non-empty list of ambiguity codes.")
        codes: list[AmbiguityCode] = []
        for index, code in enumerate(raw):
            if not isinstance(code, str) or code not in _AMBIGUITY_EXPLANATIONS:
                raise cls._proto_err(method, f"{context}[{index}] has invalid ambiguity code {code!r}.")
            codes.append(cast(AmbiguityCode, code))
        if codes != sorted(set(codes)):
            raise cls._proto_err(method, f"{context} must contain distinct codes in lexical order.")
        return tuple(codes)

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
        if not isinstance(raw_candidates, list):
            raise cls._proto_err(method, f"{context} must be a list.")

        specs: list[_CandidateSpec] = []
        for index, raw_cand in enumerate(raw_candidates):
            cand_context = f"{context}[{index}]"
            if not isinstance(raw_cand, dict):
                raise cls._proto_err(method, f"{cand_context} must be an object.")
            cand = cast(dict[str, Any], raw_cand)
            kind = cand.get("kind")
            label = cand.get("label")
            if not isinstance(label, str) or not label.strip():
                raise cls._proto_err(method, f"{cand_context}.label must be a non-empty string.")

            if kind == "local":
                if set(cand.keys()) != {"kind", "label", "entityId"}:
                    raise cls._proto_err(method, f"{cand_context} local candidate has invalid keys.")
                entity_id = cand["entityId"]
                if not isinstance(entity_id, str) or entity_id not in files:
                    raise cls._proto_err(method, f"{cand_context}.entityId {entity_id!r} not found in files.")
                referenced_local_ids.add(entity_id)
                specs.append(_LocalCandidateSpec(label=label, entity_id=entity_id))
            elif kind == "external":
                if set(cand.keys()) != {"kind", "label", "externalTarget"}:
                    raise cls._proto_err(method, f"{cand_context} external candidate has invalid keys.")
                target = cls._parse_external_target(cand["externalTarget"], method, f"{cand_context}.externalTarget")
                specs.append(_ExternalCandidateSpec(label=label, target=target))
            elif kind == "label":
                if set(cand.keys()) != {"kind", "label"}:
                    raise cls._proto_err(method, f"{cand_context} label candidate has invalid keys.")
                specs.append(_LabelCandidateSpec(label=label))
            else:
                raise cls._proto_err(method, f"{cand_context}.kind must be 'local', 'external', or 'label'.")
        return tuple(specs)

    @staticmethod
    def _ambiguity_reason(codes: tuple[AmbiguityCode, ...]) -> str:
        return " ".join(_AMBIGUITY_EXPLANATIONS[code] for code in codes)

    def _admit_candidate_records(
        self,
        specs: tuple[_CandidateSpec, ...],
        *,
        files: MatlabNavigationFiles,
        admission: _SourceAdmission,
        views_cache: dict[SymbolSourceSnapshot, VerifiedSourceView],
        materialized_entities: dict[str, NavigationEntity],
        method: str,
        context: str,
        verify_ranges: bool,
    ) -> _CandidateAdmission:
        candidates: list[NavigationDefinitionCandidate] = []
        dropped: list[NavigationDroppedLocation] = []

        for index, spec in enumerate(specs):
            cand_context = f"{context}[{index}]"
            if isinstance(spec, _LocalCandidateSpec):
                wire_entity = files.entity(spec.entity_id)
                uri = files.entity_uri(spec.entity_id)
                if uri not in admission.snapshots:
                    dropped.append(NavigationDroppedLocation(uri="", path=None, reason=admission.rejected[uri]))
                    continue
                if spec.entity_id not in materialized_entities:
                    snapshot = admission.snapshots[uri]
                    if verify_ranges:
                        entity, _ = self._verify_and_materialize_outgoing_entity(
                            wire_entity,
                            snapshot,
                            views_cache=views_cache,
                            method=method,
                            ctx=cand_context,
                        )
                    else:
                        entity = self._materialize_entity(wire_entity, snapshot, include_body=False, views_cache=views_cache)
                    materialized_entities[spec.entity_id] = entity
                candidates.append(LocalDefinitionCandidate(label=spec.label, entity=materialized_entities[spec.entity_id]))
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
            raise self._proto_err(method, f"expected object, got {type(response).__name__}.")
        payload = cast(dict[str, Any], response)
        status = payload.get("status")
        if status not in ("resolved", "external", "ambiguous", "unsupported", "not_found"):
            raise self._proto_err(method, f"invalid status {status!r}.")
        keys = set(payload.keys())
        for k in keys:
            if payload[k] is None:
                raise self._proto_err(method, f"field '{k}' must not be null.")

        files = MatlabNavigationFiles(payload.get("files"), method, source)

        if status == "resolved":
            if keys != {"status", "declarationIds", "files"}:
                raise self._proto_err(method, f"resolved keys {sorted(keys)} do not match the response schema.")
            raw_decl_ids = payload["declarationIds"]
            if not isinstance(raw_decl_ids, list) or not raw_decl_ids or not all(isinstance(x, str) and x for x in raw_decl_ids):
                raise self._proto_err(method, "'declarationIds' must be a non-empty list of entity IDs.")
            if len(set(raw_decl_ids)) != len(raw_decl_ids):
                raise self._proto_err(method, "'declarationIds' contains duplicate entity IDs.")
            files.require_exact_coverage(raw_decl_ids)

            admission = self._admit_sources(files.sources, required_role="Resolved declaration")
            views_cache: dict[SymbolSourceSnapshot, VerifiedSourceView] = {}
            declarations = tuple(
                self._materialize_entity(
                    files.entity(eid),
                    admission.snapshots[files.entity_uri(eid)],
                    include_body=include_body,
                    views_cache=views_cache,
                )
                for eid in raw_decl_ids
            )
            return AuthoritativeDefinitionResult(status="resolved", declarations=declarations)

        if status == "external":
            if keys != {"status", "externalTarget", "reason", "files"}:
                raise self._proto_err(method, f"external keys {sorted(keys)} do not match the response schema.")
            if files:
                raise self._proto_err(method, "external status requires empty files.")
            reason = payload["reason"]
            if not isinstance(reason, str) or not reason.strip():
                raise self._proto_err(method, "external status requires a non-empty reason.")
            ext_target = self._parse_external_target(payload["externalTarget"], method, "externalTarget")
            self._check_external_target_admission(ext_target, method, "externalTarget", refuse_selected=True)
            return AuthoritativeDefinitionResult(status="external", reason=reason, external_target=ext_target)

        if status == "unsupported":
            if keys != {"status", "reason", "files"}:
                raise self._proto_err(method, f"unsupported keys {sorted(keys)} do not match the response schema.")
            if files:
                raise self._proto_err(method, "unsupported status requires empty files.")
            reason = payload["reason"]
            if not isinstance(reason, str) or not reason.strip():
                raise self._proto_err(method, "unsupported status requires a non-empty reason.")
            return AuthoritativeDefinitionResult(status="unsupported", reason=reason)

        if status == "not_found":
            allowed_nf = {"status", "files", "reason"}
            if not {"status", "files"}.issubset(keys) or not keys.issubset(allowed_nf):
                raise self._proto_err(method, f"not_found keys {sorted(keys)} do not match the response schema.")
            if files:
                raise self._proto_err(method, "not_found status requires empty files.")
            reason_nf: str | None = None
            if "reason" in payload:
                r = payload["reason"]
                if not isinstance(r, str) or not r.strip():
                    raise self._proto_err(method, "not_found.reason must be a non-empty string when present.")
                reason_nf = r
            return AuthoritativeDefinitionResult(status="not_found", reason=reason_nf)

        # status == "ambiguous"
        if keys != {"status", "ambiguityCodes", "candidates", "files"}:
            raise self._proto_err(method, f"ambiguous keys {sorted(keys)} do not match the response schema.")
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

        admission = self._admit_sources(files.sources)
        admitted = self._admit_candidate_records(
            specs,
            files=files,
            admission=admission,
            views_cache={},
            materialized_entities={},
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
            raise self._proto_err(method, f"invalid symbolScope {symbol_scope!r}.")
        target_entity_id = payload.get("targetEntityId")
        if target_entity_id is not None:
            if not isinstance(target_entity_id, str) or target_entity_id not in files:
                raise self._proto_err(method, f"targetEntityId {target_entity_id!r} not found in files.")
            self._validate_named_target_uri(method, submitted_target, files.entity_uri(target_entity_id))

        referenced_ids: set[str] = {target_entity_id} if target_entity_id is not None else set()
        for idx, group in enumerate(files.groups):
            if not group.sites and group.uri != (files.entity_uri(target_entity_id) if target_entity_id is not None else None):
                raise self._proto_err(method, f"files[{idx}] has no sites and does not contain the target.")
            if group.sites and analysis.unsupported_reason is not None:
                raise self._proto_err(method, "unsupported outcome forbids reference sites.")
            referenced_ids.update(site.owner for site in group.sites if isinstance(site.owner, str))
        files.require_exact_coverage(referenced_ids)

        coverage_causes = analysis.causes(
            {
                "unresolved_candidates": bool(unresolved_candidates),
                "unresolved_owners": any(isinstance(site.owner, MatlabUnresolvedOwner) for group in files.groups for site in group.sites),
            }
        )

        # refuse a rejected target and count other dropped references individually
        admission = self._admit_sources(files.sources)
        target_entity: NavigationEntity | None = None
        if target_entity_id is not None:
            target_uri = files.entity_uri(target_entity_id)
            if target_uri not in admission.snapshots:
                reject_reason = admission.rejected[target_uri]
                label = self._format_admission_refusal_target(target_uri, reject_reason)
                raise ValueError(f"Selected reference target at {label} was rejected by project admission policy ({reject_reason}).")
            target_entity = self._materialize_entity(
                files.entity(target_entity_id), admission.snapshots[target_uri], include_body=False, views_cache={}
            )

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

            views_cache: dict[SymbolSourceSnapshot, VerifiedSourceView] = {}
            owners: dict[str, NavigationEntity] = {}
            if target_entity is not None and target_entity.uri == group.uri and not include_body:
                owners[target_entity.id] = target_entity
            for site in group.sites:
                owner: NavigationEntity | None = None
                unresolved_reason: str | None = None
                if isinstance(site.owner, str):
                    if site.owner not in owners:
                        owners[site.owner] = self._materialize_entity(
                            files.entity(site.owner), snapshot, include_body=include_body, views_cache=views_cache
                        )
                    owner = owners[site.owner]
                else:
                    unresolved_reason = self._ls._sanitize_reference_reason_text(site.owner.reason)
                occurrences_out.append(
                    AuthoritativeReferenceOccurrence(
                        uri=group.uri,
                        relative_path=snapshot.relative_path,
                        absolute_path=snapshot.absolute_path,
                        range=site.range,
                        role=site.role,
                        source_snapshot=snapshot,
                        owner=owner,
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
            raise self._proto_err(method, "'implementationIds' must be a list of non-empty entity IDs.")
        if len(set(raw_impl_ids)) != len(raw_impl_ids):
            raise self._proto_err(method, "'implementationIds' contains duplicate entity IDs.")
        for eid in raw_impl_ids:
            if eid not in files:
                raise self._proto_err(method, f"implementationId {eid!r} not found in files.")
            kind = files.entity(eid).entity_kind
            if kind != "symbol":
                raise self._proto_err(method, f"implementation entity {eid!r} must have entityKind 'symbol', got {kind!r}.")

        target_entity_id: str | None = None
        target_external: ExternalNavigationTarget | None = None
        unsupported = analysis.unsupported_reason is not None
        if unsupported and raw_impl_ids:
            raise self._proto_err(method, "unsupported outcome forbids non-empty implementationIds.")
        if "target" in payload:
            target_entity_id, target_external = self._parse_implementation_target(payload["target"], files, method)
            if target_entity_id is not None:
                kind = files.entity(target_entity_id).entity_kind
                if kind not in (("symbol", "section", "file") if unsupported else ("symbol",)):
                    raise self._proto_err(method, f"invalid implementation target kind {kind!r} for {payload['outcome']}.")
        else:
            if raw_impl_ids or files:
                raise self._proto_err(method, "targetless outcome requires empty implementationIds and files.")
            if not unsupported and not unresolved_superclasses:
                raise self._proto_err(method, "targetless analysis requires at least one unresolvedSuperclasses diagnostic.")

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
        admission = self._admit_sources(files.sources)

        views_cache: dict[SymbolSourceSnapshot, VerifiedSourceView] = {}
        resolved_target: AuthoritativeImplementationTarget | None = target_external
        if target_external is not None:
            self._check_external_target_admission(target_external, method, "target.externalTarget", refuse_selected=True)
        if target_entity_id is not None:
            target_uri = files.entity_uri(target_entity_id)
            if target_uri not in admission.snapshots:
                reject_reason = admission.rejected[target_uri]
                label = self._format_admission_refusal_target(target_uri, reject_reason)
                raise ValueError(f"Selected implementation target at {label} was rejected by project admission policy ({reject_reason}).")
            resolved_target = self._materialize_entity(
                files.entity(target_entity_id),
                admission.snapshots[target_uri],
                include_body=False,
                views_cache=views_cache,
            )

        implementations_out: list[NavigationEntity] = []
        dropped_locations: list[DroppedReferenceLocation] = []

        for eid in raw_impl_ids:
            ent_uri = files.entity_uri(eid)
            if ent_uri not in admission.snapshots:
                dropped_locations.append(DroppedReferenceLocation(uri="", reason=admission.rejected[ent_uri]))
                continue
            implementations_out.append(
                self._materialize_entity(
                    files.entity(eid),
                    admission.snapshots[ent_uri],
                    include_body=include_body,
                    views_cache=views_cache,
                )
            )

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
                    reason=self._ls._sanitize_reference_reason_text(unresolved.reason),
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

    @staticmethod
    def _is_absolute_fs_path(fs_path: str) -> bool:
        return os.path.isabs(fs_path) or bool(_WINDOWS_ABS_PATH_RE.match(fs_path))

    def _validate_range_utf16_bounds(
        self,
        verified_view: VerifiedSourceView,
        nav_range: NavigationRange,
        method: str,
        ctx: str,
    ) -> None:
        try:
            verified_view.resolve_analysis_range(
                nav_range.start.line,
                nav_range.start.character,
                nav_range.end.line,
                nav_range.end.character,
            )
        except StaleSymbolSourceError as exc:
            raise self._proto_err(method, f"{ctx} has invalid UTF-16 boundaries: {exc}") from exc

    def _verify_and_materialize_outgoing_entity(
        self,
        wire_entity: MatlabNavigationEntity,
        snapshot: SymbolSourceSnapshot,
        *,
        views_cache: dict[SymbolSourceSnapshot, VerifiedSourceView],
        method: str,
        ctx: str,
    ) -> tuple[NavigationEntity, VerifiedSourceView]:
        # verify local source bytes/buffer once per URI (preserving StaleSymbolSourceError on local drift)
        verified_view = self._ls._get_verified_source_view(snapshot, views_cache)
        self._validate_range_utf16_bounds(verified_view, wire_entity.range, method, f"{ctx}.range")
        self._validate_range_utf16_bounds(verified_view, wire_entity.selection_range, method, f"{ctx}.selectionRange")
        entity = self._materialize_entity(wire_entity, snapshot, include_body=False, views_cache=views_cache)
        return entity, verified_view

    def _decode_and_admit_outgoing_response(
        self,
        response: object,
        *,
        submitted_target: OutgoingTarget,
    ) -> AuthoritativeOutgoingResult:
        method = self.METHOD_OUTGOING_CALLS
        if not isinstance(response, dict):
            raise self._proto_err(method, f"expected object, got {type(response).__name__}.")
        payload = cast(dict[str, Any], response)
        outcome = payload.get("outcome")
        if outcome == "unsupported":
            reason = payload.get("reason")
            if payload.keys() != {"outcome", "reason"} or not isinstance(reason, str) or not reason.strip():
                raise self._proto_err(method, "unsupported outcome requires only a non-blank reason.")
            return AuthoritativeOutgoingResult(unsupported_reason=self._ls._sanitize_reference_reason_text(reason))

        # validate the complete callee, site and file tables before applying project rules
        if outcome != "analyzed" or payload.keys() not in (_OUTGOING_ANALYZED_KEYS, _OUTGOING_ANALYZED_PROTOTYPE_KEYS):
            raise self._proto_err(method, "invalid outcome or analyzed fields.")
        files = MatlabNavigationFiles(payload["files"], method, submitted_target.source)
        raw_callees = payload["callees"]
        if not isinstance(raw_callees, list):
            raise self._proto_err(method, "'callees' must be a list.")
        raw_issues = payload["issues"]
        if not isinstance(raw_issues, list):
            raise self._proto_err(method, "'issues' must be a list.")
        raw_sites = payload["sites"]
        if not isinstance(raw_sites, list):
            raise self._proto_err(method, "'sites' must be a list.")

        caller_id = payload["callerId"]
        if not isinstance(caller_id, str) or caller_id not in files:
            raise self._proto_err(method, f"callerId {caller_id!r} not found in files.")
        caller_kind = payload["callerKind"]
        if not isinstance(caller_kind, str) or caller_kind not in _VALID_OUTGOING_CALLER_KINDS:
            raise self._proto_err(method, f"invalid callerKind {caller_kind!r}.")

        caller_wire = files.entity(caller_id)
        if caller_kind == "script":
            if caller_wire.entity_kind != "file":
                raise self._proto_err(method, f"script caller must have entityKind 'file', got {caller_wire.entity_kind!r}.")
        else:
            if caller_wire.entity_kind != "symbol" or caller_wire.symbol_kind not in _CALLABLE_CALLER_SYMBOL_KINDS:
                raise self._proto_err(
                    method,
                    f"callable caller must be a function/method/constructor symbol, got {caller_wire.entity_kind!r}/{caller_wire.symbol_kind!r}.",
                )
        if isinstance(submitted_target, ScriptTarget) and caller_kind != "script":
            raise self._proto_err(method, f"script request must resolve to callerKind 'script', got {caller_kind!r}.")
        if isinstance(submitted_target, BoundNameTarget) and caller_kind == "script":
            raise self._proto_err(method, "named outgoing request must not resolve to callerKind 'script'.")

        prototype_id: str | None = None
        proto_wire: MatlabNavigationEntity | None = None
        if "prototypeId" in payload:
            raw_proto_id = payload["prototypeId"]
            if not isinstance(raw_proto_id, str) or raw_proto_id not in files:
                raise self._proto_err(method, f"prototypeId {raw_proto_id!r} not found in files.")
            if raw_proto_id == caller_id:
                raise self._proto_err(method, "prototypeId must be distinct from callerId.")
            if isinstance(submitted_target, ScriptTarget) or caller_kind not in ("method", "static_method", "constructor"):
                raise self._proto_err(method, f"prototypeId is only valid for method/constructor callers, not {caller_kind!r}.")
            proto_ent = files.entity(raw_proto_id)
            if (
                proto_ent.entity_kind != "symbol"
                or proto_ent.declaration_role != "prototype"
                or proto_ent.symbol_kind not in _CALLABLE_CALLER_SYMBOL_KINDS
            ):
                raise self._proto_err(method, f"prototypeId {raw_proto_id!r} does not reference a valid method prototype entity.")
            prototype_id = raw_proto_id
            proto_wire = proto_ent

        # decode the response-level callee table once and collect all referenced entity IDs for pre-filter closure
        referenced_ids: set[str] = {caller_id}
        if prototype_id is not None:
            referenced_ids.add(prototype_id)

        callee_specs: list[_CalleeSpec] = []
        seen_callee_identities: set[tuple[str | None, ...]] = set()
        for cidx, raw_callee in enumerate(raw_callees):
            ctx = f"callees[{cidx}]"
            if not isinstance(raw_callee, dict):
                raise self._proto_err(method, f"{ctx} must be an object.")
            cobj = cast(dict[str, Any], raw_callee)
            if any(v is None for v in cobj.values()):
                raise self._proto_err(method, f"{ctx} fields must not be null.")
            ckind = cobj.get("kind")
            if ckind == "entity":
                if set(cobj.keys()) != {"kind", "entityId", "targetKind"}:
                    raise self._proto_err(method, f"{ctx} entity callee has invalid keys {sorted(cobj.keys())}.")
                eid = cobj["entityId"]
                if not isinstance(eid, str) or eid not in files:
                    raise self._proto_err(method, f"{ctx}.entityId {eid!r} not found in files.")
                target_kind = cobj["targetKind"]
                if not isinstance(target_kind, str) or target_kind not in _VALID_OUTGOING_TARGET_KINDS or target_kind == "unknown":
                    raise self._proto_err(method, f"{ctx}.targetKind invalid for a local entity: {target_kind!r}.")
                ent = files.entity(eid)
                if ent.entity_kind == "file":
                    if target_kind != "script":
                        raise self._proto_err(method, f"{ctx} file target requires targetKind 'script'.")
                elif ent.entity_kind == "symbol":
                    if ent.symbol_kind not in _CALLABLE_TARGET_SYMBOL_KINDS:
                        raise self._proto_err(method, f"{ctx} local symbol target must be callable.")
                    if target_kind in ("script", "builtin"):
                        raise self._proto_err(method, f"{ctx} local symbol target cannot have targetKind {target_kind!r}.")
                else:
                    raise self._proto_err(method, f"{ctx} local target cannot have entityKind {ent.entity_kind!r}.")
                identity: tuple[str | None, ...] = ("entity", eid)
                if identity in seen_callee_identities:
                    raise self._proto_err(method, f"{ctx} duplicates local callee entity {eid!r}.")
                seen_callee_identities.add(identity)
                referenced_ids.add(eid)
                callee_specs.append(_LocalCalleeSpec(entity_id=eid, target_kind=cast(OutgoingCallTargetKind, target_kind)))
            elif ckind == "external":
                if set(cobj.keys()) != {"kind", "externalTarget"}:
                    raise self._proto_err(method, f"{ctx} external callee has invalid keys {sorted(cobj.keys())}.")
                ext = self._parse_external_target(cobj["externalTarget"], method, f"{ctx}.externalTarget")
                if ext.kind not in _CALLABLE_EXTERNAL_KINDS:
                    raise self._proto_err(method, f"{ctx}.externalTarget.kind {ext.kind!r} is not callable.")
                ext_identity = self._external_callee_identity(ext)
                if ext_identity in seen_callee_identities:
                    raise self._proto_err(method, f"{ctx} duplicates an earlier external callee identity.")
                seen_callee_identities.add(ext_identity)
                callee_specs.append(_ExternalCalleeSpec(target=ext))
            else:
                raise self._proto_err(method, f"{ctx}.kind must be 'entity' or 'external', got {ckind!r}.")

        issue_specs: list[_ParsedOutgoingIssue] = []
        for idx, raw_issue in enumerate(raw_issues):
            ctx = f"issues[{idx}]"
            if not isinstance(raw_issue, dict):
                raise self._proto_err(method, f"{ctx} must be an object.")
            issue_obj = cast(dict[str, Any], raw_issue)
            if any(value is None for value in issue_obj.values()):
                raise self._proto_err(method, f"{ctx} fields must not be null.")
            issue = issue_obj.get("issue")
            if not isinstance(issue, str) or issue not in _VALID_WIRE_OUTGOING_UNRESOLVED_KINDS:
                raise self._proto_err(method, f"{ctx}.issue invalid: {issue!r}.")

            reason = ""
            ambiguity_codes: tuple[AmbiguityCode, ...] = ()
            if issue == "ambiguous":
                if set(issue_obj.keys()) != {"issue", "ambiguityCodes", "candidates"}:
                    raise self._proto_err(method, f"{ctx} ambiguous keys {sorted(issue_obj.keys())} are invalid.")
                ambiguity_codes = self._parse_ambiguity_codes(issue_obj["ambiguityCodes"], method, f"{ctx}.ambiguityCodes")
            else:
                if set(issue_obj.keys()) != {"issue", "reason", "candidates"}:
                    raise self._proto_err(method, f"{ctx} unresolved keys {sorted(issue_obj.keys())} are invalid.")
                reason = issue_obj["reason"]
                if not isinstance(reason, str) or not reason.strip():
                    raise self._proto_err(method, f"{ctx}.reason must be a non-blank string.")
            candidates = self._parse_candidate_records(
                issue_obj["candidates"],
                files=files,
                method=method,
                context=f"{ctx}.candidates",
                referenced_local_ids=referenced_ids,
            )
            if issue == "ambiguous":
                issue_specs.append(
                    _ParsedAmbiguousOutgoingIssue(
                        issue="ambiguous",
                        ambiguity_codes=ambiguity_codes,
                        candidates=candidates,
                    )
                )
            else:
                issue_specs.append(
                    _ParsedReasonOutgoingIssue(
                        issue=cast(_ReasonOutgoingIssueKind, issue),
                        reason=reason,
                        candidates=candidates,
                    )
                )

        used_callee_ids: list[int] = []
        seen_callee_ids: set[int] = set()
        used_issue_ids: list[int] = []
        seen_issue_ids: set[int] = set()
        parsed_sites: list[_ParsedOutgoingCallSite] = []
        for idx, raw_site in enumerate(raw_sites):
            if not isinstance(raw_site, dict):
                raise self._proto_err(method, f"sites[{idx}] must be an object.")
            site_obj = cast(dict[str, Any], raw_site)
            for key in site_obj:
                if site_obj[key] is None:
                    raise self._proto_err(method, f"sites[{idx}].{key} must not be null.")
            site_range = parse_range(site_obj.get("range"), method, f"sites[{idx}].range")
            expr = site_obj.get("expression")
            if not isinstance(expr, str) or not expr:
                raise self._proto_err(method, f"sites[{idx}].expression must be a non-empty string.")

            if "edges" in site_obj:
                if set(site_obj.keys()) != {"range", "expression", "edges"}:
                    raise self._proto_err(method, f"sites[{idx}] resolved keys {sorted(site_obj.keys())} are invalid.")
                raw_edges = site_obj["edges"]
                if not isinstance(raw_edges, list) or not raw_edges:
                    raise self._proto_err(method, f"sites[{idx}].edges must be a non-empty list.")
                parsed_edges: list[_ParsedCallEdge] = []
                for eidx, raw_edge in enumerate(raw_edges):
                    ectx = f"sites[{idx}].edges[{eidx}]"
                    if not isinstance(raw_edge, dict):
                        raise self._proto_err(method, f"{ectx} must be an object.")
                    eobj = cast(dict[str, Any], raw_edge)
                    if set(eobj.keys()) != {"calleeId", "edgeKind", "isVirtualDispatch"}:
                        raise self._proto_err(method, f"{ectx} has invalid keys {sorted(eobj.keys())}.")
                    callee_id = eobj["calleeId"]
                    edge_kind = eobj["edgeKind"]
                    is_virtual = eobj["isVirtualDispatch"]
                    if type(callee_id) is not int or not (0 <= callee_id < len(callee_specs)):
                        raise self._proto_err(method, f"{ectx}.calleeId out of bounds: {callee_id!r}.")
                    if not isinstance(edge_kind, str) or edge_kind not in _VALID_OUTGOING_EDGE_KINDS:
                        raise self._proto_err(method, f"{ectx}.edgeKind invalid: {edge_kind!r}.")
                    if type(is_virtual) is not bool:
                        raise self._proto_err(method, f"{ectx}.isVirtualDispatch must be bool.")

                    if callee_id not in seen_callee_ids:
                        seen_callee_ids.add(callee_id)
                        used_callee_ids.append(callee_id)
                    parsed_edges.append(
                        _ParsedCallEdge(
                            callee_id=callee_id,
                            edge_kind=cast(OutgoingCallEdgeKind, edge_kind),
                            is_virtual_dispatch=is_virtual,
                        )
                    )
                parsed_sites.append(_ParsedResolvedCallSite(range=site_range, expression=expr, edges=tuple(parsed_edges)))
            elif "issueId" in site_obj:
                if set(site_obj.keys()) != {"range", "expression", "issueId"}:
                    raise self._proto_err(method, f"sites[{idx}] unresolved keys {sorted(site_obj.keys())} are invalid.")
                issue_id = site_obj["issueId"]
                if type(issue_id) is not int or not (0 <= issue_id < len(issue_specs)):
                    raise self._proto_err(method, f"sites[{idx}].issueId out of bounds: {issue_id!r}.")
                if issue_id not in seen_issue_ids:
                    seen_issue_ids.add(issue_id)
                    used_issue_ids.append(issue_id)
                parsed_sites.append(_ParsedUnresolvedCallSite(range=site_range, expression=expr, issue_id=issue_id))
            else:
                raise self._proto_err(method, f"sites[{idx}] must contain exactly one of 'edges' or 'issueId'.")

        if len(seen_callee_ids) != len(callee_specs):
            raise self._proto_err(method, "every callee row must have at least one referring edge.")
        if used_callee_ids != list(range(len(callee_specs))):
            raise self._proto_err(method, "calleeIds must be assigned in first-use order.")
        if len(seen_issue_ids) != len(issue_specs):
            raise self._proto_err(method, "every issue row must have at least one referring site.")
        if used_issue_ids != list(range(len(issue_specs))):
            raise self._proto_err(method, "issueIds must be assigned in first-use order.")

        # validate exact file-group closure BEFORE any project-policy filtering
        files.require_exact_coverage(referenced_ids)

        # the submitted file can be the prototype of a method implemented in a separate file
        req_key = MatlabSourceTable.file_key(submitted_target.source.uri)
        caller_key = MatlabSourceTable.file_key(files.entity_uri(caller_id))
        proto_key = MatlabSourceTable.file_key(files.entity_uri(prototype_id)) if prototype_id is not None else None
        if req_key != caller_key and req_key != proto_key:
            raise self._proto_err(method, "outgoing response caller/prototype URI does not match the requested file URI.")

        # evaluate project admission on all local source URIs
        admission = self._admit_sources(files.sources)

        # refuse disallowed caller or prototype
        caller_uri = files.entity_uri(caller_id)
        if caller_uri not in admission.snapshots:
            reject_reason = admission.rejected[caller_uri]
            label = self._format_admission_refusal_target(caller_uri, reject_reason)
            raise ValueError(f"Selected outgoing-calls caller at {label} was rejected by project admission policy ({reject_reason}).")
        if prototype_id is not None and proto_wire is not None and files.entity_uri(prototype_id) not in admission.snapshots:
            proto_uri = files.entity_uri(prototype_id)
            reject_reason = admission.rejected[proto_uri]
            label = self._format_admission_refusal_target(proto_uri, reject_reason)
            raise ValueError(f"Linked method prototype at {label} was rejected by project admission policy ({reject_reason}).")

        # verify retained sources once per URI via request-local cache
        views_cache: dict[SymbolSourceSnapshot, VerifiedSourceView] = {}
        materialized_entities: dict[str, NavigationEntity] = {}

        def get_verified_entity(eid: str, ctx_label: str) -> tuple[NavigationEntity, VerifiedSourceView]:
            snap = admission.snapshots[files.entity_uri(eid)]
            if eid in materialized_entities:
                view = self._ls._get_verified_source_view(snap, views_cache)
                return materialized_entities[eid], view
            ent, view = self._verify_and_materialize_outgoing_entity(
                files.entity(eid),
                snap,
                views_cache=views_cache,
                method=method,
                ctx=ctx_label,
            )
            materialized_entities[eid] = ent
            return ent, view

        caller_entity, caller_view = get_verified_entity(caller_id, "caller")
        prototype_entity: NavigationEntity | None = None
        if prototype_id is not None:
            prototype_entity, _ = get_verified_entity(prototype_id, "prototype")

        # admit each callee row once; bind the SAME admitted value object to every referring edge
        admitted_callees: list[WorkspaceCallee | ExternalNavigationTarget | str] = []
        for cidx, spec in enumerate(callee_specs):
            if isinstance(spec, _LocalCalleeSpec):
                ent_uri = files.entity_uri(spec.entity_id)
                if ent_uri not in admission.snapshots:
                    admitted_callees.append(admission.rejected[ent_uri])
                else:
                    target_ent, _ = get_verified_entity(spec.entity_id, f"callees[{cidx}]")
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
                files=files,
                admission=admission,
                views_cache=views_cache,
                materialized_entities=materialized_entities,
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
            self._validate_range_utf16_bounds(caller_view, psite.range, method, f"sites[{idx}].range")
            if not range_within(psite.range, caller_entity.range):
                raise self._proto_err(method, f"sites[{idx}].range lies outside the physical caller range.")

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
            caller_kind=cast(OutgoingCallerKind, caller_kind),
            prototype=prototype_entity,
            sites=tuple(sites_out),
            dropped_locations=tuple(dropped_locations),
        )
