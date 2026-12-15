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
from collections import defaultdict
from typing import TYPE_CHECKING, Any, ClassVar, Literal, cast
from urllib.parse import unquote, urlparse

from solidlsp.ls import (
    DroppedLocationReason,
    DroppedReferenceLocation,
    SymbolBody,
    SymbolQueryNamePathSelector,
    SymbolQueryQualifiedNameSelector,
    UnresolvedReferenceCandidate,
)
from solidlsp.ls_exceptions import SolidLSPException, StaleSymbolSourceError
from solidlsp.ls_types import SymbolKind
from solidlsp.ls_utils import PathUtils
from solidlsp.lsp_protocol_handler.lsp_types import LSPErrorCodes
from solidlsp.lsp_protocol_handler.server import LSPError
from solidlsp.navigation import (
    AuthoritativeDefinitionResult,
    AuthoritativeImplementationsResult,
    AuthoritativeImplementationTarget,
    AuthoritativeNavigation,
    AuthoritativeOutgoingResult,
    AuthoritativeReferenceOccurrence,
    AuthoritativeReferencesResult,
    BoundNameTarget,
    BoundPositionTarget,
    BuiltinExternalTarget,
    CallEdge,
    ExternalDefinitionCandidate,
    ExternalFileTargetKind,
    ExternalMetadataTargetKind,
    ExternalNavigationTarget,
    FileExternalTarget,
    ImplementationCompletenessStatus,
    LabelOnlyDefinitionCandidate,
    LocalDefinitionCandidate,
    MetadataExternalTarget,
    MutationTarget,
    NamedNavigationSelector,
    NamedReferenceTarget,
    NavigationDeclarationRole,
    NavigationDefinitionCandidate,
    NavigationDroppedLocation,
    NavigationEntity,
    NavigationEntityKind,
    NavigationHierarchyCycle,
    NavigationNamePathSelector,
    NavigationPathSegment,
    NavigationPosition,
    NavigationQualifiedNameSelector,
    NavigationRange,
    NavigationReferenceTarget,
    NavigationUnresolvedCandidate,
    NavigationUnresolvedSuperclass,
    OutgoingCallEdgeKind,
    OutgoingCallerKind,
    OutgoingCallsCompletenessStatus,
    OutgoingCallSite,
    OutgoingCallTargetKind,
    OutgoingCallUnresolvedKind,
    OutgoingTarget,
    ReferenceCompletenessStatus,
    ReferenceOccurrenceSourceKind,
    ReferenceSymbolScope,
    ResolvedCallSite,
    ScriptTarget,
    UnresolvedCallSite,
)
from solidlsp.symbol_source import (
    LSP_INT32_MAX,
    LSP_INT32_MIN,
    DiskSourceEvidence,
    OpenSourceEvidence,
    SymbolSourceEvidence,
    SymbolSourceSnapshot,
    SymbolSourceVerifier,
    VerifiedSourceView,
)

if TYPE_CHECKING:
    from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer

_SHA256_HEX_RE = re.compile(r"[0-9a-f]{64}")
_VALID_EXTERNAL_FILE_KINDS = frozenset({"class", "function", "method", "property", "event", "script", "unknown"})
_VALID_EXTERNAL_METADATA_KINDS = frozenset({"class", "method", "property"})
_CALLABLE_EXTERNAL_KINDS = frozenset({"class", "function", "method", "builtin", "script", "unknown"})
_FILE_EXTERNAL_TARGET_KEYS = frozenset({"origin", "qualifiedName", "kind", "uri"})
_PATHLESS_EXTERNAL_TARGET_KEYS = frozenset({"origin", "qualifiedName", "kind"})
_VALID_DECLARATION_ROLES = frozenset({"definition", "prototype", "implementation"})
_VALID_OCCURRENCE_SOURCES = frozenset({"identifier", "import", "metaclass", "string_dispatch", "run_script"})
_VALID_SYMBOL_SCOPES = frozenset({"file", "class", "workspace"})
_VALID_SYMBOL_KIND_VALUES = frozenset(int(k) for k in SymbolKind)
_VALID_OUTGOING_CALLER_KINDS = frozenset(
    {"function", "local_function", "nested_function", "method", "static_method", "constructor", "script"}
)
_VALID_OUTGOING_TARGET_KINDS = frozenset(
    {
        "function",
        "local_function",
        "nested_function",
        "private_function",
        "method",
        "static_method",
        "constructor",
        "class",
        "script",
        "builtin",
        "unknown",
    }
)
_VALID_OUTGOING_EDGE_KINDS = frozenset(
    {"direct_call", "constructor", "superclass_call", "function_handle", "arguments_validator", "dynamic_literal_call"}
)
_VALID_WIRE_OUTGOING_UNRESOLVED_KINDS = frozenset(
    {
        "untyped_receiver",
        "indirect_handle_call",
        "dynamic_dispatch",
        "eval_taint",
        "ambiguous",
        "release_ambiguous",
        "unsupported",
        "not_found",
        "unverified_target",
    }
)
_CALLABLE_CALLER_SYMBOL_KINDS = frozenset({SymbolKind.Function, SymbolKind.Method, SymbolKind.Constructor})
_CALLABLE_TARGET_SYMBOL_KINDS = frozenset({SymbolKind.Function, SymbolKind.Method, SymbolKind.Constructor, SymbolKind.Class})
_WINDOWS_ABS_PATH_RE = re.compile(r"^[A-Za-z]:[\\/]|^\\\\")

_COMMON_ENTITY_KEYS = frozenset({"id", "entityKind", "uri", "name", "namePath", "containerName", "symbolKind", "range", "selectionRange"})
_OPTIONAL_ENTITY_KEYS_BY_KIND: dict[str, frozenset[str]] = {
    "symbol": frozenset({"qualifiedName", "overloadIndex", "declarationRole"}),
    "binding": frozenset(),
    "file": frozenset({"qualifiedName"}),
    "section": frozenset({"overloadIndex"}),
}
_OPEN_SOURCE_KEYS = frozenset({"uri", "lifecycleState", "openVersion", "textUtf8Sha256"})
_CLOSED_SOURCE_KEYS = frozenset({"uri", "lifecycleState", "rawByteSha256"})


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

        # enforce local input admission before sending any wire request
        self._admit_local_input_path(target.source.relative_path)

        payload = {"target": self._encode_bound_position_target(target)}
        raw_response = self._ls.server.send_request(self.METHOD_DEFINITION, payload)
        return self._decode_and_admit_definition_response(raw_response, include_body=include_body)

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
        target: NavigationReferenceTarget,
        *,
        include_declaration: bool = False,
        include_imports: bool = False,
        include_body: bool = False,
    ) -> AuthoritativeReferencesResult:
        session = self._ls._require_protocol_session()
        if not session.index_workspace:
            return AuthoritativeReferencesResult(
                status="unsupported",
                target=None,
                symbol_scope="workspace",
                reason="MATLAB workspace indexing (index_workspace) is disabled; cross-file reference search is unavailable.",
            )
        if type(include_declaration) is not bool:
            raise TypeError(f"include_declaration must be bool, got {include_declaration!r}.")
        if type(include_imports) is not bool:
            raise TypeError(f"include_imports must be bool, got {include_imports!r}.")

        if isinstance(target, BoundPositionTarget):
            self._admit_local_input_path(target.source.relative_path)
            wire_target = self._encode_bound_position_target(target)
        elif isinstance(target, NamedReferenceTarget):
            _abs_path, _rel_path, uri = self._admit_local_input_path(target.relative_path)
            wire_target = {
                "kind": "name",
                "uri": uri,
                "selector": self._encode_named_selector(target.selector),
            }
        else:
            raise TypeError(f"Expected BoundPositionTarget or NamedReferenceTarget, got {type(target).__name__}.")

        payload = {
            "target": wire_target,
            "includeDeclaration": include_declaration,
            "includeImports": include_imports,
        }
        try:
            raw_response = self._ls.server.send_request(self.METHOD_REFERENCES, payload)
        except SolidLSPException as exc:
            self.raise_if_target_selection_error(exc, method=self.METHOD_REFERENCES)
            raise

        return self._decode_and_admit_references_response(raw_response, include_body=include_body)

    def resolve_implementations(
        self,
        target: NavigationReferenceTarget,
        *,
        include_body: bool = False,
    ) -> AuthoritativeImplementationsResult:
        session = self._ls._require_protocol_session()
        if not session.index_workspace:
            return AuthoritativeImplementationsResult(
                status="unsupported",
                target=None,
                reason=self._ls.get_unsupported_implementation_reason(),
            )

        if isinstance(target, BoundPositionTarget):
            self._admit_local_input_path(target.source.relative_path)
            wire_target = self._encode_bound_position_target(target)
        elif isinstance(target, NamedReferenceTarget):
            _abs_path, _rel_path, uri = self._admit_local_input_path(target.relative_path)
            wire_target = {
                "kind": "name",
                "uri": uri,
                "selector": self._encode_named_selector(target.selector),
            }
        else:
            raise TypeError(f"Expected BoundPositionTarget or NamedReferenceTarget, got {type(target).__name__}.")

        payload = {"target": wire_target}
        try:
            raw_response = self._ls.server.send_request(self.METHOD_IMPLEMENTATIONS, payload)
        except SolidLSPException as exc:
            self.raise_if_target_selection_error(exc, method=self.METHOD_IMPLEMENTATIONS)
            raise

        return self._decode_and_admit_implementations_response(raw_response, include_body=include_body)

    def resolve_outgoing_calls(self, target: OutgoingTarget) -> AuthoritativeOutgoingResult:
        self._ls._require_protocol_session()

        # enforce local input admission before sending any wire request
        submitted_script_evidence: SymbolSourceEvidence | None = None
        if isinstance(target, NamedReferenceTarget):
            _abs_path, _rel_path, request_uri = self._admit_local_input_path(target.relative_path)
            wire_target: dict[str, Any] = {
                "kind": "name",
                "uri": request_uri,
                "selector": self._encode_named_selector(target.selector),
            }
        elif isinstance(target, ScriptTarget):
            if not isinstance(target.source, SymbolSourceSnapshot):
                raise TypeError(f"Expected SymbolSourceSnapshot on ScriptTarget.source, got {type(target.source).__name__}.")
            _abs_path, _rel_path, admitted_uri = self._admit_local_input_path(target.source.relative_path)
            if self._canonical_file_uri_key(target.source.uri) != self._canonical_file_uri_key(admitted_uri):
                raise ValueError(f"ScriptTarget source URI does not match admitted relative_path {target.source.relative_path!r}.")
            request_uri = target.source.uri
            submitted_script_evidence = target.source.evidence
            wire_target = {
                "kind": "script",
                "source": self._encode_source_record(target.source),
            }
        else:
            raise TypeError(f"Expected NamedReferenceTarget or ScriptTarget, got {type(target).__name__}.")

        payload = {"target": wire_target}
        try:
            raw_response = self._ls.server.send_request(self.METHOD_OUTGOING_CALLS, payload)
        except SolidLSPException as exc:
            self.raise_if_target_selection_error(exc, method=self.METHOD_OUTGOING_CALLS)
            raise

        return self._decode_and_admit_outgoing_response(
            raw_response,
            request_uri=request_uri,
            submitted_script_evidence=submitted_script_evidence,
        )

    # ------------------------------------------------------------------
    # Wire encoding
    # ------------------------------------------------------------------

    def encode_mutation_target(self, target: MutationTarget) -> dict[str, Any]:
        """Bind the original selection to one admitted physical file without re-reading its source."""
        if not isinstance(target, BoundNameTarget | BoundPositionTarget):
            raise TypeError("Expected a source-bound MATLAB mutation target.")
        source = target.source
        path, _, admitted_uri = self._admit_local_input_path(source.relative_path)
        uri = urlparse(source.uri)
        if (
            uri.scheme != "file"
            or uri.query
            or uri.fragment
            or self._canonical_file_uri_key(source.uri) != self._canonical_file_uri_key(admitted_uri)
            or self._ls._norm_platform_path(source.absolute_path) != self._ls._norm_platform_path(path)
        ):
            raise ValueError(f"Mutation source does not identify the admitted file {source.relative_path!r}.")
        if isinstance(target, BoundPositionTarget):
            return self._encode_bound_position_target(target)
        return {"kind": "name", "source": self._encode_source_record(source), "selector": self._encode_named_selector(target.selector)}

    @classmethod
    def _encode_source_record(cls, source: SymbolSourceSnapshot) -> dict[str, Any]:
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

    @classmethod
    def _encode_bound_position_target(cls, target: BoundPositionTarget) -> dict[str, Any]:
        return {
            "kind": "position",
            "source": cls._encode_source_record(target.source),
            "position": target.position.to_lsp_position(),
        }

    @staticmethod
    def _encode_path_segment(segment: NavigationPathSegment) -> dict[str, Any]:
        encoded: dict[str, Any] = {"name": segment.name}
        if segment.overload_index is not None:
            encoded["overloadIndex"] = segment.overload_index
        return encoded

    @classmethod
    def _encode_named_selector(cls, selector: NamedNavigationSelector) -> dict[str, Any]:
        if isinstance(selector, NavigationNamePathSelector):
            return {
                "kind": "namePath",
                "segments": [cls._encode_path_segment(seg) for seg in selector.segments],
                "matchMode": selector.match_mode,
            }
        encoded: dict[str, Any] = {
            "kind": "qualifiedName",
            "qualifiedPath": selector.qualified_path,
            "matchMode": selector.match_mode,
        }
        if selector.overload_index is not None:
            encoded["overloadIndex"] = selector.overload_index
        if selector.local_segments:
            encoded["localSegments"] = [cls._encode_path_segment(seg) for seg in selector.local_segments]
        return encoded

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
        raw_posix = relative_file_path.replace("\\", "/")
        if not relative_file_path or os.path.isabs(relative_file_path) or ".." in pathlib.PurePosixPath(raw_posix).parts:
            raise ValueError(f"relative_file_path must be a clean repository-relative path without '..': {relative_file_path!r}")

        repo_root = self._ls.repository_root_path
        abs_path = os.path.normpath(os.path.join(repo_root, relative_file_path))
        is_trusted = bool(getattr(self._ls.config, "is_project_trusted", False))

        if not self._ls._is_path_within_folder(abs_path, repo_root):
            raise ValueError(f"Path {relative_file_path!r} resolves outside the repository root.")

        if not is_trusted and self._ls._has_symlink_or_junction_on_path(repo_root, abs_path):
            raise ValueError(f"Path {relative_file_path!r} traverses a symlink/junction in an untrusted project.")

        try:
            resolved_abs = str(pathlib.Path(abs_path).resolve())
            resolved_root = str(pathlib.Path(repo_root).resolve())
            if not self._ls._is_path_within_folder(resolved_abs, resolved_root):
                raise ValueError(f"Path {relative_file_path!r} resolves outside the repository root.")
        except OSError as exc:
            raise ValueError(f"Path {relative_file_path!r} cannot be resolved safely: {exc}") from exc

        rel_clean = os.path.relpath(abs_path, repo_root)
        if self._ls.is_ignored_path(rel_clean, check_path_for_ignored_dirnames=True):
            raise ValueError(f"Path {relative_file_path!r} is ignored by project policy.")

        uri = pathlib.Path(abs_path).as_uri()
        return abs_path, rel_clean, uri

    def _check_uri_admission(self, uri: str) -> tuple[tuple[str, str] | None, str | None]:
        """
        Checks Serena's project admission policy for a response ``file://`` URI by delegating to
        :meth:`SolidLanguageServer._normalize_workspace_file_uri`, which guards against non-local
        SMB/UNC probes and arbitrary outside-repository existence checks before touching the filesystem.

        :return: ``((abs_path, rel_path), None)`` if admitted, or ``(None, rejection_reason)``
        """
        abs_path, rel_path, drop_reason = self._ls._normalize_workspace_file_uri(uri, require_exists=True)
        if drop_reason is not None or abs_path is None or rel_path is None:
            return None, drop_reason or "outside_repository"
        return (abs_path, rel_path), None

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
    def _parse_pos(cls, raw: object, method: str, ctx: str) -> NavigationPosition:
        if not isinstance(raw, dict):
            raise cls._proto_err(method, f"{ctx} must have exact keys ['character', 'line'].")
        obj = cast(dict[str, Any], raw)
        if set(obj.keys()) != {"line", "character"}:
            raise cls._proto_err(method, f"{ctx} must have exact keys ['character', 'line'].")
        line = obj["line"]
        character = obj["character"]
        if type(line) is not int or line < 0 or type(character) is not int or character < 0:
            raise cls._proto_err(method, f"{ctx} coordinates must be non-negative integers.")
        return NavigationPosition(line=line, character=character)

    @classmethod
    def _parse_range(cls, raw: object, method: str, ctx: str) -> NavigationRange:
        if not isinstance(raw, dict):
            raise cls._proto_err(method, f"{ctx} must have exact keys ['end', 'start'].")
        obj = cast(dict[str, Any], raw)
        if set(obj.keys()) != {"start", "end"}:
            raise cls._proto_err(method, f"{ctx} must have exact keys ['end', 'start'].")
        start = cls._parse_pos(obj["start"], method, f"{ctx}.start")
        end = cls._parse_pos(obj["end"], method, f"{ctx}.end")
        if (start.line, start.character) > (end.line, end.character):
            raise cls._proto_err(method, f"{ctx} is reversed.")
        return NavigationRange(start=start, end=end)

    @classmethod
    def _parse_sources_table(cls, raw_sources: object, method: str) -> dict[str, tuple[str, SymbolSourceEvidence]]:
        if not isinstance(raw_sources, list):
            raise cls._proto_err(method, "'sources' must be a list.")
        parsed: dict[str, tuple[str, SymbolSourceEvidence]] = {}
        for idx, raw_item in enumerate(raw_sources):
            if not isinstance(raw_item, dict):
                raise cls._proto_err(method, f"sources[{idx}] must be an object.")
            item = cast(dict[str, Any], raw_item)
            uri = item.get("uri")
            if not isinstance(uri, str) or not uri.lower().startswith("file://"):
                raise cls._proto_err(method, f"sources[{idx}].uri must be a file:// URI.")
            if uri in parsed:
                raise cls._proto_err(method, f"duplicate source record for URI {uri!r}.")
            lifecycle = item.get("lifecycleState")
            keys = set(item.keys())
            if lifecycle == "open":
                if keys != _OPEN_SOURCE_KEYS:
                    raise cls._proto_err(method, f"sources[{idx}] open keys {sorted(keys)} != {sorted(_OPEN_SOURCE_KEYS)}.")
                ver = item["openVersion"]
                if type(ver) is not int or not (LSP_INT32_MIN <= ver <= LSP_INT32_MAX):
                    raise cls._proto_err(method, f"sources[{idx}].openVersion must be int32.")
                sha = item["textUtf8Sha256"]
                if not isinstance(sha, str) or not _SHA256_HEX_RE.fullmatch(sha):
                    raise cls._proto_err(method, f"sources[{idx}].textUtf8Sha256 must be 64-char lowercase hex.")
                evidence: SymbolSourceEvidence = OpenSourceEvidence(open_version=ver, text_utf8_sha256=sha)
            elif lifecycle == "closed":
                if keys != _CLOSED_SOURCE_KEYS:
                    raise cls._proto_err(method, f"sources[{idx}] closed keys {sorted(keys)} != {sorted(_CLOSED_SOURCE_KEYS)}.")
                sha = item["rawByteSha256"]
                if not isinstance(sha, str) or not _SHA256_HEX_RE.fullmatch(sha):
                    raise cls._proto_err(method, f"sources[{idx}].rawByteSha256 must be 64-char lowercase hex.")
                evidence = DiskSourceEvidence(raw_byte_sha256=sha)
            else:
                raise cls._proto_err(method, f"sources[{idx}].lifecycleState must be 'open' or 'closed'.")
            parsed[uri] = (uri, evidence)
        return parsed

    @classmethod
    def _parse_entities_table(cls, raw_entities: object, method: str) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
        if not isinstance(raw_entities, list):
            raise cls._proto_err(method, "'entities' must be a list.")
        ordered: list[dict[str, Any]] = []
        by_id: dict[str, dict[str, Any]] = {}
        for idx, raw_item in enumerate(raw_entities):
            if not isinstance(raw_item, dict):
                raise cls._proto_err(method, f"entities[{idx}] must be an object.")
            item = cast(dict[str, Any], raw_item)
            kind = item.get("entityKind")
            if not isinstance(kind, str) or kind not in _OPTIONAL_ENTITY_KEYS_BY_KIND:
                raise cls._proto_err(method, f"entities[{idx}].entityKind invalid: {kind!r}.")

            keys = set(item.keys())
            missing = _COMMON_ENTITY_KEYS - keys
            if missing:
                raise cls._proto_err(method, f"entities[{idx}] missing required keys {sorted(missing)}.")
            allowed = _COMMON_ENTITY_KEYS | _OPTIONAL_ENTITY_KEYS_BY_KIND[kind]
            extra = keys - allowed
            if extra:
                raise cls._proto_err(method, f"entities[{idx}] ({kind}) has disallowed keys {sorted(extra)}.")

            for k in keys:
                if item[k] is None:
                    raise cls._proto_err(method, f"entities[{idx}].{k} must not be null.")

            eid = item["id"]
            if not isinstance(eid, str) or not eid:
                raise cls._proto_err(method, f"entities[{idx}].id must be a non-empty string.")
            if eid in by_id:
                raise cls._proto_err(method, f"duplicate entity id {eid!r}.")

            uri = item["uri"]
            if not isinstance(uri, str) or not uri.lower().startswith("file://"):
                raise cls._proto_err(method, f"entities[{idx}].uri must be a file:// URI.")
            name = item["name"]
            name_path = item["namePath"]
            container_name = item["containerName"]
            if (
                not isinstance(name, str)
                or not name
                or not isinstance(name_path, str)
                or not name_path
                or not isinstance(container_name, str)
            ):
                raise cls._proto_err(method, f"entities[{idx}] has invalid name/namePath/containerName.")

            sym_kind = item["symbolKind"]
            if type(sym_kind) is not int or sym_kind not in _VALID_SYMBOL_KIND_VALUES:
                raise cls._proto_err(method, f"entities[{idx}].symbolKind invalid: {sym_kind!r}.")

            ent_range = cls._parse_range(item["range"], method, f"entities[{idx}].range")
            sel_range = cls._parse_range(item["selectionRange"], method, f"entities[{idx}].selectionRange")
            if (ent_range.start.line, ent_range.start.character) > (sel_range.start.line, sel_range.start.character) or (
                sel_range.end.line,
                sel_range.end.character,
            ) > (ent_range.end.line, ent_range.end.character):
                raise cls._proto_err(method, f"entities[{idx}].selectionRange must lie within range.")

            qual_name: str | None = None
            if "qualifiedName" in item:
                if not isinstance(item["qualifiedName"], str) or not item["qualifiedName"]:
                    raise cls._proto_err(method, f"entities[{idx}].qualifiedName must be a non-empty string.")
                qual_name = item["qualifiedName"]

            overload_idx: int | None = None
            if "overloadIndex" in item:
                ov = item["overloadIndex"]
                if type(ov) is not int or ov < 0:
                    raise cls._proto_err(method, f"entities[{idx}].overloadIndex must be a non-negative int.")
                overload_idx = ov

            decl_role: NavigationDeclarationRole | None = None
            if "declarationRole" in item:
                dr = item["declarationRole"]
                if not isinstance(dr, str) or dr not in _VALID_DECLARATION_ROLES:
                    raise cls._proto_err(method, f"entities[{idx}].declarationRole invalid: {dr!r}.")
                decl_role = cast(NavigationDeclarationRole, dr)

            parsed_ent = {
                "id": eid,
                "entityKind": cast(NavigationEntityKind, kind),
                "uri": uri,
                "name": name,
                "namePath": name_path,
                "containerName": container_name,
                "symbolKind": SymbolKind(sym_kind),
                "range": ent_range,
                "selectionRange": sel_range,
                "qualifiedName": qual_name,
                "overloadIndex": overload_idx,
                "declarationRole": decl_role,
            }
            ordered.append(parsed_ent)
            by_id[eid] = parsed_ent
        return ordered, by_id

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

    @classmethod
    def _parse_string_list(cls, raw: object, method: str, field_name: str) -> list[str]:
        if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
            raise cls._proto_err(method, f"'{field_name}' must be a list of strings.")
        return [cast(str, x) for x in raw]

    @classmethod
    def _parse_unresolved_candidates(cls, raw: object, method: str) -> list[NavigationUnresolvedCandidate]:
        if not isinstance(raw, list):
            raise cls._proto_err(method, "'unresolvedCandidates' must be a list.")
        out: list[NavigationUnresolvedCandidate] = []
        for idx, raw_item in enumerate(raw):
            if not isinstance(raw_item, dict):
                raise cls._proto_err(method, f"unresolvedCandidates[{idx}] has invalid keys.")
            item = cast(dict[str, Any], raw_item)
            if set(item.keys()) != {"uri", "range", "expression", "reason"}:
                raise cls._proto_err(method, f"unresolvedCandidates[{idx}] has invalid keys.")
            uri = item["uri"]
            expr = item["expression"]
            reason = item["reason"]
            if not isinstance(uri, str) or not isinstance(expr, str) or not isinstance(reason, str):
                raise cls._proto_err(method, f"unresolvedCandidates[{idx}] has non-string fields.")
            rng = cls._parse_range(item["range"], method, f"unresolvedCandidates[{idx}].range")
            out.append(NavigationUnresolvedCandidate(uri=uri, range=rng, expression=expr, reason=reason))
        return out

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
            out.append(NavigationHierarchyCycle(classes=tuple(classes), uris=tuple(uris)))
        return out

    @classmethod
    def _parse_implementation_target(
        cls,
        raw: object,
        entities_by_id: dict[str, dict[str, Any]],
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
            if not isinstance(eid, str) or eid not in entities_by_id:
                raise cls._proto_err(method, f"target.entityId {eid!r} not found in entities.")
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

    @staticmethod
    def _reconstruct_partial_implementation_reason(
        *,
        retained_failed_files: list[str],
        retained_skipped_files: list[str],
        retained_unresolved_superclasses: list[NavigationUnresolvedSuperclass],
        retained_cycles: list[NavigationHierarchyCycle],
        dropped_locations: list[NavigationDroppedLocation],
    ) -> str:
        counts_by_reason: dict[str, int] = defaultdict(int)
        for dropped in dropped_locations:
            counts_by_reason[dropped.reason] += 1
        breakdown = ", ".join(f"{drop_reason}={count}" for drop_reason, count in sorted(counts_by_reason.items()))
        parts: list[str] = []
        if dropped_locations:
            parts.append(f"Dropped {len(dropped_locations)} implementation location(s) during SolidLSP normalization ({breakdown}).")
        if retained_failed_files:
            parts.append(f"{len(retained_failed_files)} file(s) failed to index.")
        if retained_skipped_files:
            parts.append(f"{len(retained_skipped_files)} file(s) skipped due to size limits.")
        if retained_unresolved_superclasses:
            parts.append(f"{len(retained_unresolved_superclasses)} unresolved superclass(es) encountered.")
        if retained_cycles:
            parts.append(f"{len(retained_cycles)} inheritance cycle(s) detected.")
        return " ".join(parts) if parts else "Implementation search is partial."

    # ------------------------------------------------------------------
    # Materialization with source verification
    # ------------------------------------------------------------------

    def _materialize_entity(
        self,
        raw_ent: dict[str, Any],
        snapshot: SymbolSourceSnapshot,
        *,
        include_body: bool,
        views_cache: dict[str, VerifiedSourceView],
    ) -> NavigationEntity:
        body: SymbolBody | None = None
        if include_body:
            verified_view = self._ls._get_verified_source_view(snapshot, views_cache)
            ent_range: NavigationRange = raw_ent["range"]
            start_line, start_col, end_line, end_col = verified_view.resolve_analysis_range(
                ent_range.start.line,
                ent_range.start.character,
                ent_range.end.line,
                ent_range.end.character,
            )
            body = SymbolBody(verified_view.analysis_lines, start_line, start_col, end_line, end_col)

        return NavigationEntity(
            id=raw_ent["id"],
            entity_kind=raw_ent["entityKind"],
            uri=raw_ent["uri"],
            relative_path=snapshot.relative_path,
            absolute_path=snapshot.absolute_path,
            name=raw_ent["name"],
            name_path=raw_ent["namePath"],
            container_name=raw_ent["containerName"],
            symbol_kind=raw_ent["symbolKind"],
            range=raw_ent["range"],
            selection_range=raw_ent["selectionRange"],
            source_snapshot=snapshot,
            qualified_name=raw_ent["qualifiedName"],
            overload_index=raw_ent["overloadIndex"],
            declaration_role=raw_ent["declarationRole"],
            body=body,
        )

    # ------------------------------------------------------------------
    # Definition v6 response decoding & admission
    # ------------------------------------------------------------------

    def _decode_and_admit_definition_response(
        self,
        response: object,
        *,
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

        sources_raw = self._parse_sources_table(payload.get("sources"), method)
        entities_ordered, entities_by_id = self._parse_entities_table(payload.get("entities"), method)

        if status == "resolved":
            if keys != {"status", "declarationIds", "entities", "sources"}:
                raise self._proto_err(method, f"resolved keys {sorted(keys)} do not match exact v6 schema.")
            raw_decl_ids = payload["declarationIds"]
            if not isinstance(raw_decl_ids, list) or not raw_decl_ids or not all(isinstance(x, str) and x for x in raw_decl_ids):
                raise self._proto_err(method, "'declarationIds' must be a non-empty list of entity IDs.")
            if len(set(raw_decl_ids)) != len(raw_decl_ids):
                raise self._proto_err(method, "'declarationIds' contains duplicate entity IDs.")
            referenced_ids = set(raw_decl_ids)
            if referenced_ids != set(entities_by_id.keys()):
                raise self._proto_err(method, "entity table must match referenced declarationIds 1-to-1.")
            needed_uris = {entities_by_id[eid]["uri"] for eid in raw_decl_ids}
            if needed_uris != set(sources_raw.keys()):
                raise self._proto_err(method, "sources table must cover all referenced entity URIs with no unused entries.")

            # enforce project admission on EVERY resolved declaration (refusal is terminal ValueError, never not_found)
            snapshots_by_uri: dict[str, SymbolSourceSnapshot] = {}
            for uri, (_, evidence) in sources_raw.items():
                admitted, reject_reason = self._check_uri_admission(uri)
                if admitted is None:
                    label = self._format_admission_refusal_target(uri, reject_reason)
                    raise ValueError(f"Resolved declaration at {label} was rejected by project admission policy ({reject_reason}).")
                abs_path, rel_path = admitted
                snapshots_by_uri[uri] = SymbolSourceSnapshot(
                    uri=uri,
                    absolute_path=abs_path,
                    relative_path=rel_path,
                    evidence=evidence,
                )

            views_cache: dict[str, VerifiedSourceView] = {}
            declarations = tuple(
                self._materialize_entity(
                    entities_by_id[eid],
                    snapshots_by_uri[entities_by_id[eid]["uri"]],
                    include_body=include_body,
                    views_cache=views_cache,
                )
                for eid in raw_decl_ids
            )
            return AuthoritativeDefinitionResult(status="resolved", declarations=declarations)

        if status == "external":
            if keys != {"status", "externalTarget", "reason", "entities", "sources"}:
                raise self._proto_err(method, f"external keys {sorted(keys)} do not match exact v6 schema.")
            if entities_ordered or sources_raw:
                raise self._proto_err(method, "external status requires empty entities and sources.")
            reason = payload["reason"]
            if not isinstance(reason, str) or not reason.strip():
                raise self._proto_err(method, "external status requires a non-empty reason.")
            ext_target = self._parse_external_target(payload["externalTarget"], method, "externalTarget")
            self._check_external_target_admission(ext_target, method, "externalTarget", refuse_selected=True)
            return AuthoritativeDefinitionResult(status="external", reason=reason, external_target=ext_target)

        if status == "unsupported":
            if keys != {"status", "reason", "entities", "sources"}:
                raise self._proto_err(method, f"unsupported keys {sorted(keys)} do not match exact v6 schema.")
            if entities_ordered or sources_raw:
                raise self._proto_err(method, "unsupported status requires empty entities and sources.")
            reason = payload["reason"]
            if not isinstance(reason, str) or not reason.strip():
                raise self._proto_err(method, "unsupported status requires a non-empty reason.")
            return AuthoritativeDefinitionResult(status="unsupported", reason=reason)

        if status == "not_found":
            allowed_nf = {"status", "entities", "sources", "reason"}
            if not {"status", "entities", "sources"}.issubset(keys) or not keys.issubset(allowed_nf):
                raise self._proto_err(method, f"not_found keys {sorted(keys)} do not match exact v6 schema.")
            if entities_ordered or sources_raw:
                raise self._proto_err(method, "not_found status requires empty entities and sources.")
            reason_nf: str | None = None
            if "reason" in payload:
                r = payload["reason"]
                if not isinstance(r, str) or not r.strip():
                    raise self._proto_err(method, "not_found.reason must be a non-empty string when present.")
                reason_nf = r
            return AuthoritativeDefinitionResult(status="not_found", reason=reason_nf)

        # status == "ambiguous"
        if keys != {"status", "reason", "candidates", "entities", "sources"}:
            raise self._proto_err(method, f"ambiguous keys {sorted(keys)} do not match exact v6 schema.")
        reason = payload["reason"]
        if not isinstance(reason, str) or not reason.strip():
            raise self._proto_err(method, "ambiguous status requires a non-empty reason.")
        raw_candidates = payload["candidates"]
        if not isinstance(raw_candidates, list) or not raw_candidates:
            raise self._proto_err(method, "ambiguous status requires a non-empty candidates list.")

        referenced_local_ids: set[str] = set()
        parsed_cand_specs: list[tuple[str, Any]] = []
        for idx, raw_cand in enumerate(raw_candidates):
            if not isinstance(raw_cand, dict):
                raise self._proto_err(method, f"candidates[{idx}] must be an object.")
            rc = cast(dict[str, Any], raw_cand)
            ckind = rc.get("kind")
            label = rc.get("label")
            if not isinstance(label, str) or not label.strip():
                raise self._proto_err(method, f"candidates[{idx}].label must be a non-empty string.")
            if ckind == "local":
                if set(rc.keys()) != {"kind", "label", "entityId"}:
                    raise self._proto_err(method, f"candidates[{idx}] local candidate has invalid keys.")
                eid = rc["entityId"]
                if not isinstance(eid, str) or eid not in entities_by_id:
                    raise self._proto_err(method, f"candidates[{idx}].entityId {eid!r} not found in entities.")
                referenced_local_ids.add(eid)
                parsed_cand_specs.append(("local", (label, eid)))
            elif ckind == "external":
                if set(rc.keys()) != {"kind", "label", "externalTarget"}:
                    raise self._proto_err(method, f"candidates[{idx}] external candidate has invalid keys.")
                ext = self._parse_external_target(rc["externalTarget"], method, f"candidates[{idx}].externalTarget")
                self._check_external_target_admission(ext, method, f"candidates[{idx}].externalTarget", refuse_selected=True)
                parsed_cand_specs.append(("external", (label, ext)))
            elif ckind == "label":
                if set(rc.keys()) != {"kind", "label"}:
                    raise self._proto_err(method, f"candidates[{idx}] label candidate has invalid keys.")
                parsed_cand_specs.append(("label", label))
            else:
                raise self._proto_err(method, f"candidates[{idx}].kind must be 'local', 'external', or 'label'.")

        if referenced_local_ids != set(entities_by_id.keys()):
            raise self._proto_err(method, "ambiguous entities table must match local candidate entityIds 1-to-1.")
        needed_uris = {entities_by_id[eid]["uri"] for eid in referenced_local_ids}
        if needed_uris != set(sources_raw.keys()):
            raise self._proto_err(method, "ambiguous sources table must match local candidate entity URIs 1-to-1.")

        snapshots_by_uri = {}
        for uri, (_, evidence) in sources_raw.items():
            admitted, reject_reason = self._check_uri_admission(uri)
            if admitted is None:
                label = self._format_admission_refusal_target(uri, reject_reason)
                raise ValueError(f"Ambiguous local candidate at {label} was rejected by project admission policy ({reject_reason}).")
            abs_path, rel_path = admitted
            snapshots_by_uri[uri] = SymbolSourceSnapshot(uri=uri, absolute_path=abs_path, relative_path=rel_path, evidence=evidence)

        views_cache = {}
        mat_by_id: dict[str, NavigationEntity] = {}
        candidates_out: list[NavigationDefinitionCandidate] = []
        for kind_tag, spec in parsed_cand_specs:
            if kind_tag == "local":
                label, eid = spec
                if eid not in mat_by_id:
                    raw_ent = entities_by_id[eid]
                    mat_by_id[eid] = self._materialize_entity(
                        raw_ent,
                        snapshots_by_uri[raw_ent["uri"]],
                        include_body=False,
                        views_cache=views_cache,
                    )
                candidates_out.append(LocalDefinitionCandidate(label=label, entity=mat_by_id[eid]))
            elif kind_tag == "external":
                label, ext = spec
                candidates_out.append(ExternalDefinitionCandidate(label=label, target=ext))
            else:
                candidates_out.append(LabelOnlyDefinitionCandidate(label=spec))

        return AuthoritativeDefinitionResult(status="ambiguous", reason=reason, candidates=tuple(candidates_out))

    # ------------------------------------------------------------------
    # References v6 response decoding & admission
    # ------------------------------------------------------------------

    def _decode_and_admit_references_response(
        self,
        response: object,
        *,
        include_body: bool,
    ) -> AuthoritativeReferencesResult:
        method = self.METHOD_REFERENCES
        if not isinstance(response, dict):
            raise self._proto_err(method, f"expected object, got {type(response).__name__}.")
        payload = cast(dict[str, Any], response)
        status = payload.get("status")
        if status not in ("complete", "partial", "unsupported"):
            raise self._proto_err(method, f"invalid status {status!r}.")
        keys = set(payload.keys())
        for k in keys:
            if payload[k] is None:
                raise self._proto_err(method, f"field '{k}' must not be null.")

        sources_raw = self._parse_sources_table(payload.get("sources"), method)
        entities_ordered, entities_by_id = self._parse_entities_table(payload.get("entities"), method)
        failed_files = self._parse_string_list(payload.get("failedFiles"), method, "failedFiles")
        skipped_files = self._parse_string_list(payload.get("skippedFiles"), method, "skippedFiles")
        unresolved_candidates = self._parse_unresolved_candidates(payload.get("unresolvedCandidates"), method)

        raw_occurrences = payload.get("occurrences")
        if not isinstance(raw_occurrences, list):
            raise self._proto_err(method, "'occurrences' must be a list.")

        # validate top-level closed key sets per status variant
        target_entity_id: str | None = None
        symbol_scope: ReferenceSymbolScope | None = None
        reason: str | None = None

        if status == "complete":
            expected_keys = {
                "status",
                "targetEntityId",
                "symbolScope",
                "entities",
                "sources",
                "occurrences",
                "failedFiles",
                "skippedFiles",
                "unresolvedCandidates",
            }
            if keys != expected_keys:
                raise self._proto_err(method, f"complete keys {sorted(keys)} != {sorted(expected_keys)}.")
            if failed_files or skipped_files or unresolved_candidates:
                raise self._proto_err(method, "complete status forbids non-empty failedFiles/skippedFiles/unresolvedCandidates.")
            target_entity_id = payload["targetEntityId"]
            symbol_scope = payload["symbolScope"]
        elif status == "partial":
            expected_keys = {
                "status",
                "targetEntityId",
                "symbolScope",
                "reason",
                "entities",
                "sources",
                "occurrences",
                "failedFiles",
                "skippedFiles",
                "unresolvedCandidates",
            }
            if keys != expected_keys:
                raise self._proto_err(method, f"partial keys {sorted(keys)} != {sorted(expected_keys)}.")
            r = payload["reason"]
            if not isinstance(r, str) or not r.strip():
                raise self._proto_err(method, "partial status requires a non-empty reason.")
            reason = r
            target_entity_id = payload["targetEntityId"]
            symbol_scope = payload["symbolScope"]
        else:
            # unsupported: either targetless (forbids targetEntityId and symbolScope) or target-verified
            base_unsup = {"status", "reason", "entities", "sources", "occurrences", "failedFiles", "skippedFiles", "unresolvedCandidates"}
            r = payload.get("reason")
            if not isinstance(r, str) or not r.strip():
                raise self._proto_err(method, "unsupported status requires a non-empty reason.")
            reason = r
            if raw_occurrences:
                raise self._proto_err(method, "unsupported status forbids non-empty occurrences.")
            if "targetEntityId" in keys:
                allowed_unsup = base_unsup | {"targetEntityId", "symbolScope"}
                if not (base_unsup | {"targetEntityId"}).issubset(keys) or not keys.issubset(allowed_unsup):
                    raise self._proto_err(method, f"target-verified unsupported keys {sorted(keys)} are invalid.")
                target_entity_id = payload["targetEntityId"]
                if "symbolScope" in keys:
                    symbol_scope = payload["symbolScope"]
            else:
                if keys != base_unsup:
                    raise self._proto_err(method, f"targetless unsupported keys {sorted(keys)} != {sorted(base_unsup)}.")
                if entities_ordered or sources_raw:
                    raise self._proto_err(method, "targetless unsupported requires empty entities and sources.")

        if symbol_scope is not None and symbol_scope not in _VALID_SYMBOL_SCOPES:
            raise self._proto_err(method, f"invalid symbolScope {symbol_scope!r}.")
        if target_entity_id is not None and (not isinstance(target_entity_id, str) or target_entity_id not in entities_by_id):
            raise self._proto_err(method, f"targetEntityId {target_entity_id!r} not found in entities.")

        # validate every occurrence and compute exact closure sets
        referenced_entity_ids: set[str] = set()
        referenced_uris: set[str] = set()
        if target_entity_id is not None:
            referenced_entity_ids.add(target_entity_id)
            referenced_uris.add(entities_by_id[target_entity_id]["uri"])

        parsed_occs: list[dict[str, Any]] = []
        for idx, raw_occ_obj in enumerate(raw_occurrences):
            if not isinstance(raw_occ_obj, dict):
                raise self._proto_err(method, f"occurrences[{idx}] does not match exact v6 keys.")
            raw_occ = cast(dict[str, Any], raw_occ_obj)
            if set(raw_occ.keys()) != {"uri", "range", "source", "isDeclaration", "owner"}:
                raise self._proto_err(method, f"occurrences[{idx}] does not match exact v6 keys.")
            occ_uri = raw_occ["uri"]
            if not isinstance(occ_uri, str) or not occ_uri.lower().startswith("file://"):
                raise self._proto_err(method, f"occurrences[{idx}].uri must be a file:// URI.")
            occ_range = self._parse_range(raw_occ["range"], method, f"occurrences[{idx}].range")
            occ_source = raw_occ["source"]
            if not isinstance(occ_source, str) or occ_source not in _VALID_OCCURRENCE_SOURCES:
                raise self._proto_err(method, f"occurrences[{idx}].source invalid: {occ_source!r}.")
            is_decl = raw_occ["isDeclaration"]
            if type(is_decl) is not bool:
                raise self._proto_err(method, f"occurrences[{idx}].isDeclaration must be bool.")
            raw_owner_obj = raw_occ["owner"]
            if not isinstance(raw_owner_obj, dict):
                raise self._proto_err(method, f"occurrences[{idx}].owner must be an object.")
            raw_owner = cast(dict[str, Any], raw_owner_obj)
            owner_kind = raw_owner.get("kind")
            owner_id: str | None = None
            unresolved_owner_reason: str | None = None
            if owner_kind == "entity":
                if set(raw_owner.keys()) != {"kind", "entityId"}:
                    raise self._proto_err(method, f"occurrences[{idx}].owner entity keys invalid.")
                eid = raw_owner["entityId"]
                if not isinstance(eid, str) or eid not in entities_by_id:
                    raise self._proto_err(method, f"occurrences[{idx}].owner.entityId {eid!r} not found in entities.")
                if entities_by_id[eid]["uri"] != occ_uri:
                    raise self._proto_err(
                        method,
                        f"occurrences[{idx}] owner entity URI {entities_by_id[eid]['uri']!r} != occurrence URI {occ_uri!r}.",
                    )
                owner_id = eid
                referenced_entity_ids.add(eid)
                referenced_uris.add(entities_by_id[eid]["uri"])
            elif owner_kind == "unresolved":
                if set(raw_owner.keys()) != {"kind", "reason"}:
                    raise self._proto_err(method, f"occurrences[{idx}].owner unresolved keys invalid.")
                or_reason = raw_owner["reason"]
                if not isinstance(or_reason, str) or not or_reason.strip():
                    raise self._proto_err(method, f"occurrences[{idx}].owner.reason must be a non-empty string.")
                if status == "complete":
                    raise self._proto_err(method, "complete status forbids occurrences with unresolved owners.")
                unresolved_owner_reason = or_reason
            else:
                raise self._proto_err(method, f"occurrences[{idx}].owner.kind must be 'entity' or 'unresolved'.")

            referenced_uris.add(occ_uri)
            parsed_occs.append(
                {
                    "uri": occ_uri,
                    "range": occ_range,
                    "source": cast(ReferenceOccurrenceSourceKind, occ_source),
                    "isDeclaration": is_decl,
                    "ownerId": owner_id,
                    "unresolvedOwnerReason": unresolved_owner_reason,
                }
            )

        if referenced_entity_ids != set(entities_by_id.keys()):
            raise self._proto_err(method, "references entity table must match referenced target/owner IDs 1-to-1.")
        if referenced_uris != set(sources_raw.keys()):
            raise self._proto_err(method, "references sources table must match referenced URIs 1-to-1.")

        # enforce project admission: target rejection is a terminal local ValueError;
        # non-target occurrence/owner rejection retains drop evidence and downgrades to partial
        admitted_snapshots: dict[str, SymbolSourceSnapshot] = {}
        rejected_reasons: dict[str, str] = {}
        for uri, (_, evidence) in sources_raw.items():
            admitted, reject_reason = self._check_uri_admission(uri)
            if admitted is None:
                rejected_reasons[uri] = reject_reason or "outside_repository"
            else:
                abs_path, rel_path = admitted
                admitted_snapshots[uri] = SymbolSourceSnapshot(
                    uri=uri,
                    absolute_path=abs_path,
                    relative_path=rel_path,
                    evidence=evidence,
                )

        views_cache: dict[str, VerifiedSourceView] = {}
        target_entity: NavigationEntity | None = None
        if target_entity_id is not None:
            target_raw = entities_by_id[target_entity_id]
            target_uri = target_raw["uri"]
            if target_uri not in admitted_snapshots:
                reject_reason = rejected_reasons.get(target_uri, "outside_repository")
                label = self._format_admission_refusal_target(target_uri, reject_reason)
                raise ValueError(f"Selected reference target at {label} was rejected by project admission policy ({reject_reason}).")
            target_entity = self._materialize_entity(
                target_raw,
                admitted_snapshots[target_uri],
                include_body=False,
                views_cache=views_cache,
            )

        mat_owners: dict[str, NavigationEntity] = {}
        if target_entity is not None and not include_body:
            mat_owners[target_entity.id] = target_entity

        occurrences_out: list[AuthoritativeReferenceOccurrence] = []
        dropped_locations: list[NavigationDroppedLocation] = []

        # normalize failedFiles, skippedFiles, and unresolvedCandidates through project admission
        normalized_failed: list[str] = []
        seen_failed: set[str] = set()
        for raw_entry in failed_files:
            _abs, rel_path, drop_reason = self._ls._normalize_workspace_file_uri(raw_entry, require_exists=False)
            if drop_reason is not None or rel_path is None:
                dropped_locations.append(NavigationDroppedLocation(uri="", path=None, reason=drop_reason or "invalid_item"))
                continue
            key = os.path.normcase(rel_path)
            if key not in seen_failed:
                seen_failed.add(key)
                normalized_failed.append(rel_path)

        normalized_skipped: list[str] = []
        seen_skipped: set[str] = set()
        for raw_entry in skipped_files:
            _abs, rel_path, drop_reason = self._ls._normalize_workspace_file_uri(raw_entry, require_exists=False)
            if drop_reason is not None or rel_path is None:
                dropped_locations.append(NavigationDroppedLocation(uri="", path=None, reason=drop_reason or "invalid_item"))
                continue
            key = os.path.normcase(rel_path)
            if key not in seen_skipped:
                seen_skipped.add(key)
                normalized_skipped.append(rel_path)

        normalized_candidates: list[NavigationUnresolvedCandidate] = []
        for cand in unresolved_candidates:
            _abs, rel_path, drop_reason = self._ls._normalize_workspace_file_uri(cand.uri, require_exists=True)
            if drop_reason is not None or rel_path is None:
                dropped_locations.append(NavigationDroppedLocation(uri="", path=None, reason=drop_reason or "invalid_item"))
                continue
            normalized_candidates.append(
                NavigationUnresolvedCandidate(
                    uri=cand.uri,
                    relative_path=rel_path,
                    range=cand.range,
                    expression=cand.expression,
                    reason=self._ls._sanitize_reference_reason_text(cand.reason),
                )
            )

        for occ in parsed_occs:
            occ_uri = occ["uri"]
            if occ_uri not in admitted_snapshots:
                reject_reason = rejected_reasons.get(occ_uri, "outside_repository")
                dropped_locations.append(
                    NavigationDroppedLocation(
                        uri="",
                        path=None,
                        reason=reject_reason,
                    )
                )
                continue
            occ_snapshot = admitted_snapshots[occ_uri]
            owner_entity: NavigationEntity | None = None
            if occ["ownerId"] is not None:
                oid = occ["ownerId"]
                if oid not in mat_owners:
                    mat_owners[oid] = self._materialize_entity(
                        entities_by_id[oid],
                        occ_snapshot,
                        include_body=include_body,
                        views_cache=views_cache,
                    )
                owner_entity = mat_owners[oid]
            occurrences_out.append(
                AuthoritativeReferenceOccurrence(
                    uri=occ_uri,
                    relative_path=occ_snapshot.relative_path,
                    absolute_path=occ_snapshot.absolute_path,
                    range=occ["range"],
                    source_kind=occ["source"],
                    is_declaration=occ["isDeclaration"],
                    source_snapshot=occ_snapshot,
                    owner=owner_entity,
                    unresolved_owner_reason=(
                        self._ls._sanitize_reference_reason_text(occ["unresolvedOwnerReason"])
                        if occ["unresolvedOwnerReason"] is not None
                        else None
                    ),
                )
            )

        final_status: ReferenceCompletenessStatus = cast(ReferenceCompletenessStatus, status)
        if dropped_locations:
            if final_status == "unsupported":
                final_reason = self._ls._sanitize_reference_reason_text(reason) if reason is not None else None
            else:
                final_status = "partial"
                retained_cands_for_reason = [
                    UnresolvedReferenceCandidate(
                        uri=c.uri,
                        relative_path=c.relative_path,
                        range=c.range.to_lsp_range(),
                        expression=c.expression,
                        reason=c.reason,
                    )
                    for c in normalized_candidates
                ]
                for occ in occurrences_out:
                    if occ.owner is None:
                        retained_cands_for_reason.append(
                            UnresolvedReferenceCandidate(
                                uri=occ.uri,
                                relative_path=occ.relative_path,
                                range=occ.range.to_lsp_range(),
                                expression="",
                                reason=occ.unresolved_owner_reason or "Physical owner symbol could not be determined.",
                            )
                        )
                reconstructed = self._ls._reconstruct_partial_reference_reason(
                    retained_candidates=retained_cands_for_reason,
                    retained_failed_files=normalized_failed,
                    retained_skipped_files=normalized_skipped,
                    dropped_locations=[
                        DroppedReferenceLocation(
                            uri=d.uri,
                            reason=cast(DroppedLocationReason, d.reason),
                            path=d.path,
                        )
                        for d in dropped_locations
                    ],
                )
                extra_owner_reasons = [
                    occ.unresolved_owner_reason for occ in occurrences_out if occ.owner is None and occ.unresolved_owner_reason
                ]
                if extra_owner_reasons:
                    unique_owner_reasons = list(dict.fromkeys(extra_owner_reasons))
                    final_reason = f"{reconstructed} Unresolved owners: {'; '.join(unique_owner_reasons)}"
                elif reason is not None and not failed_files and not skipped_files and not unresolved_candidates:
                    sanitized_server_reason = self._ls._sanitize_reference_reason_text(reason)
                    final_reason = f"{reconstructed} {sanitized_server_reason}" if sanitized_server_reason else reconstructed
                else:
                    final_reason = reconstructed
        else:
            final_reason = self._ls._sanitize_reference_reason_text(reason) if reason is not None else None

        return AuthoritativeReferencesResult(
            status=final_status,
            target=target_entity,
            symbol_scope=symbol_scope,
            occurrences=tuple(occurrences_out),
            reason=final_reason,
            failed_files=tuple(normalized_failed),
            skipped_files=tuple(normalized_skipped),
            unresolved_candidates=tuple(normalized_candidates),
            dropped_locations=tuple(dropped_locations),
        )

    # ------------------------------------------------------------------
    # Implementations v7 response decoding & admission
    # ------------------------------------------------------------------

    def _decode_and_admit_implementations_response(
        self,
        response: object,
        *,
        include_body: bool,
    ) -> AuthoritativeImplementationsResult:
        method = self.METHOD_IMPLEMENTATIONS
        if not isinstance(response, dict):
            raise self._proto_err(method, f"expected object, got {type(response).__name__}.")
        payload = cast(dict[str, Any], response)
        status = payload.get("status")
        if status not in ("complete", "partial", "unsupported"):
            raise self._proto_err(method, f"invalid status {status!r}.")
        keys = set(payload.keys())
        for k in keys:
            if payload[k] is None:
                raise self._proto_err(method, f"field '{k}' must not be null.")

        sources_raw = self._parse_sources_table(payload.get("sources"), method)
        entities_ordered, entities_by_id = self._parse_entities_table(payload.get("entities"), method)
        failed_files = self._parse_string_list(payload.get("failedFiles"), method, "failedFiles")
        skipped_files = self._parse_string_list(payload.get("skippedFiles"), method, "skippedFiles")
        unresolved_superclasses = self._parse_unresolved_superclasses(payload.get("unresolvedSuperclasses"), method)
        cycles = self._parse_cycles(payload.get("cycles"), method)

        raw_impl_ids = payload.get("implementationIds")
        if not isinstance(raw_impl_ids, list) or not all(isinstance(x, str) and x for x in raw_impl_ids):
            raise self._proto_err(method, "'implementationIds' must be a list of non-empty entity IDs.")
        if len(set(raw_impl_ids)) != len(raw_impl_ids):
            raise self._proto_err(method, "'implementationIds' contains duplicate entity IDs.")
        for eid in raw_impl_ids:
            if eid not in entities_by_id:
                raise self._proto_err(method, f"implementationId {eid!r} not found in entities.")
            if entities_by_id[eid]["entityKind"] != "symbol":
                raise self._proto_err(
                    method,
                    f"implementation entity {eid!r} must have entityKind 'symbol', got {entities_by_id[eid]['entityKind']!r}.",
                )

        target_entity_id: str | None = None
        target_external: ExternalNavigationTarget | None = None
        reason: str | None = None

        if status == "complete":
            expected_keys = {
                "status",
                "target",
                "implementationIds",
                "entities",
                "sources",
                "failedFiles",
                "skippedFiles",
                "unresolvedSuperclasses",
                "cycles",
            }
            if keys != expected_keys:
                raise self._proto_err(method, f"complete keys {sorted(keys)} != {sorted(expected_keys)}.")
            if failed_files or skipped_files or unresolved_superclasses or cycles:
                raise self._proto_err(
                    method,
                    "complete status forbids non-empty failedFiles/skippedFiles/unresolvedSuperclasses/cycles.",
                )
            target_entity_id, target_external = self._parse_implementation_target(payload["target"], entities_by_id, method)
            if target_entity_id is not None and entities_by_id[target_entity_id]["entityKind"] != "symbol":
                raise self._proto_err(
                    method,
                    f"complete local target entity must have entityKind 'symbol', got {entities_by_id[target_entity_id]['entityKind']!r}.",
                )
        elif status == "partial":
            base_partial = {
                "status",
                "reason",
                "implementationIds",
                "entities",
                "sources",
                "failedFiles",
                "skippedFiles",
                "unresolvedSuperclasses",
                "cycles",
            }
            r = payload.get("reason")
            if not isinstance(r, str) or not r.strip():
                raise self._proto_err(method, "partial status requires a non-empty reason.")
            reason = r
            if "target" in keys:
                expected_keys = base_partial | {"target"}
                if keys != expected_keys:
                    raise self._proto_err(method, f"partial keys {sorted(keys)} != {sorted(expected_keys)}.")
                target_entity_id, target_external = self._parse_implementation_target(payload["target"], entities_by_id, method)
                if target_entity_id is not None and entities_by_id[target_entity_id]["entityKind"] != "symbol":
                    raise self._proto_err(
                        method,
                        f"partial local target entity must have entityKind 'symbol', got {entities_by_id[target_entity_id]['entityKind']!r}.",
                    )
            else:
                if keys != base_partial:
                    raise self._proto_err(method, f"targetless partial keys {sorted(keys)} != {sorted(base_partial)}.")
                if raw_impl_ids or entities_ordered or sources_raw:
                    raise self._proto_err(method, "targetless partial requires empty implementationIds, entities, and sources.")
                if not unresolved_superclasses:
                    raise self._proto_err(method, "targetless partial requires at least one unresolvedSuperclasses diagnostic.")
        else:
            # unsupported: either targetless (forbids target, requires empty entities/sources) or target-verified
            base_unsup = {
                "status",
                "reason",
                "implementationIds",
                "entities",
                "sources",
                "failedFiles",
                "skippedFiles",
                "unresolvedSuperclasses",
                "cycles",
            }
            r = payload.get("reason")
            if not isinstance(r, str) or not r.strip():
                raise self._proto_err(method, "unsupported status requires a non-empty reason.")
            reason = r
            if raw_impl_ids:
                raise self._proto_err(method, "unsupported status forbids non-empty implementationIds.")
            if "target" in keys:
                if keys != (base_unsup | {"target"}):
                    raise self._proto_err(method, f"target-verified unsupported keys {sorted(keys)} are invalid.")
                target_entity_id, target_external = self._parse_implementation_target(payload["target"], entities_by_id, method)
                if target_entity_id is not None and entities_by_id[target_entity_id]["entityKind"] not in ("symbol", "section", "file"):
                    raise self._proto_err(
                        method,
                        f"unsupported local target entityKind invalid: {entities_by_id[target_entity_id]['entityKind']!r}.",
                    )
            else:
                if keys != base_unsup:
                    raise self._proto_err(method, f"targetless unsupported keys {sorted(keys)} != {sorted(base_unsup)}.")
                if entities_ordered or sources_raw:
                    raise self._proto_err(method, "targetless unsupported requires empty entities and sources.")

        # verify exact 1-to-1 closure across entities and sources
        referenced_entity_ids: set[str] = {cast(str, eid) for eid in raw_impl_ids}
        if target_entity_id is not None:
            referenced_entity_ids.add(target_entity_id)
        if referenced_entity_ids != set(entities_by_id.keys()):
            raise self._proto_err(method, "implementations entity table must match referenced target/implementation IDs 1-to-1.")
        referenced_uris = {entities_by_id[eid]["uri"] for eid in referenced_entity_ids}
        if referenced_uris != set(sources_raw.keys()):
            raise self._proto_err(method, "implementations sources table must match referenced entity URIs 1-to-1.")

        # enforce project admission before reading any source file
        admitted_snapshots: dict[str, SymbolSourceSnapshot] = {}
        rejected_reasons: dict[str, str] = {}
        for uri, (_, evidence) in sources_raw.items():
            admitted, reject_reason = self._check_uri_admission(uri)
            if admitted is None:
                rejected_reasons[uri] = reject_reason or "outside_repository"
            else:
                abs_path, rel_path = admitted
                admitted_snapshots[uri] = SymbolSourceSnapshot(
                    uri=uri,
                    absolute_path=abs_path,
                    relative_path=rel_path,
                    evidence=evidence,
                )

        views_cache: dict[str, VerifiedSourceView] = {}
        resolved_target: AuthoritativeImplementationTarget | None = target_external
        if target_external is not None:
            self._check_external_target_admission(target_external, method, "target.externalTarget", refuse_selected=True)
        if target_entity_id is not None:
            target_raw = entities_by_id[target_entity_id]
            target_uri = target_raw["uri"]
            if target_uri not in admitted_snapshots:
                reject_reason = rejected_reasons.get(target_uri, "outside_repository")
                label = self._format_admission_refusal_target(target_uri, reject_reason)
                raise ValueError(f"Selected implementation target at {label} was rejected by project admission policy ({reject_reason}).")
            resolved_target = self._materialize_entity(
                target_raw,
                admitted_snapshots[target_uri],
                include_body=False,
                views_cache=views_cache,
            )

        implementations_out: list[NavigationEntity] = []
        dropped_locations: list[NavigationDroppedLocation] = []

        for eid in raw_impl_ids:
            ent_raw = entities_by_id[eid]
            ent_uri = ent_raw["uri"]
            if ent_uri not in admitted_snapshots:
                reject_reason = rejected_reasons.get(ent_uri, "outside_repository")
                dropped_locations.append(NavigationDroppedLocation(uri="", path=None, reason=reject_reason))
                continue
            implementations_out.append(
                self._materialize_entity(
                    ent_raw,
                    admitted_snapshots[ent_uri],
                    include_body=include_body,
                    views_cache=views_cache,
                )
            )

        # normalize diagnostic metadata through project admission
        diagnostic_dropped = False
        normalized_failed: list[str] = []
        seen_failed: set[str] = set()
        for raw_entry in failed_files:
            _abs, rel_path, drop_reason = self._ls._normalize_workspace_file_uri(raw_entry, require_exists=False)
            if drop_reason is not None or rel_path is None:
                diagnostic_dropped = True
                dropped_locations.append(NavigationDroppedLocation(uri="", path=None, reason=drop_reason or "invalid_item"))
                continue
            key = os.path.normcase(rel_path)
            if key not in seen_failed:
                seen_failed.add(key)
                normalized_failed.append(rel_path)

        normalized_skipped: list[str] = []
        seen_skipped: set[str] = set()
        for raw_entry in skipped_files:
            _abs, rel_path, drop_reason = self._ls._normalize_workspace_file_uri(raw_entry, require_exists=False)
            if drop_reason is not None or rel_path is None:
                diagnostic_dropped = True
                dropped_locations.append(NavigationDroppedLocation(uri="", path=None, reason=drop_reason or "invalid_item"))
                continue
            key = os.path.normcase(rel_path)
            if key not in seen_skipped:
                seen_skipped.add(key)
                normalized_skipped.append(rel_path)

        normalized_unresolved: list[NavigationUnresolvedSuperclass] = []
        for unresolved in unresolved_superclasses:
            _abs, rel_path, drop_reason = self._ls._normalize_workspace_file_uri(unresolved.subclass_uri, require_exists=True)
            if drop_reason is not None or rel_path is None:
                diagnostic_dropped = True
                dropped_locations.append(NavigationDroppedLocation(uri="", path=None, reason=drop_reason or "invalid_item"))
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
                    diagnostic_dropped = True
                    dropped_locations.append(NavigationDroppedLocation(uri="", path=None, reason=drop_reason or "invalid_item"))
                    continue
                norm_key = os.path.normcase(rel_path)
                if norm_key not in seen_cycle_uris:
                    seen_cycle_uris.add(norm_key)
                    admitted_cycle_uris.append(cycle_uri)
            normalized_cycles.append(NavigationHierarchyCycle(classes=cycle.classes, uris=tuple(admitted_cycle_uris)))

        final_status: ImplementationCompletenessStatus = cast(ImplementationCompletenessStatus, status)
        if dropped_locations:
            if final_status == "unsupported":
                final_reason = self._ls._sanitize_reference_reason_text(reason) if reason is not None else None
            else:
                final_status = "partial"
                reconstructed = self._reconstruct_partial_implementation_reason(
                    retained_failed_files=normalized_failed,
                    retained_skipped_files=normalized_skipped,
                    retained_unresolved_superclasses=normalized_unresolved,
                    retained_cycles=normalized_cycles,
                    dropped_locations=dropped_locations,
                )
                if reason is not None and not diagnostic_dropped:
                    sanitized_server_reason = self._ls._sanitize_reference_reason_text(reason)
                    final_reason = f"{reconstructed} {sanitized_server_reason}" if sanitized_server_reason else reconstructed
                else:
                    final_reason = reconstructed
        else:
            final_reason = self._ls._sanitize_reference_reason_text(reason) if reason is not None else None

        return AuthoritativeImplementationsResult(
            status=final_status,
            target=resolved_target,
            implementations=tuple(implementations_out),
            reason=final_reason,
            failed_files=tuple(normalized_failed),
            skipped_files=tuple(normalized_skipped),
            unresolved_superclasses=tuple(normalized_unresolved),
            cycles=tuple(normalized_cycles),
            dropped_locations=tuple(dropped_locations),
        )

    # ------------------------------------------------------------------
    # Outgoing calls response decoding, verification & admission
    # ------------------------------------------------------------------

    @staticmethod
    def _canonical_file_uri_key(uri: str) -> str:
        try:
            fs_path = PathUtils.uri_to_path(uri)
            return os.path.normcase(os.path.normpath(fs_path))
        except (ValueError, OSError):
            return uri.lower()

    @staticmethod
    def _is_absolute_fs_path(fs_path: str) -> bool:
        return os.path.isabs(fs_path) or bool(_WINDOWS_ABS_PATH_RE.match(fs_path))

    @staticmethod
    def _range_within(inner: NavigationRange, outer: NavigationRange) -> bool:
        return (outer.start.line, outer.start.character) <= (inner.start.line, inner.start.character) and (
            inner.end.line,
            inner.end.character,
        ) <= (outer.end.line, outer.end.character)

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
        raw_ent: dict[str, Any],
        snapshot: SymbolSourceSnapshot,
        *,
        views_cache: dict[str, VerifiedSourceView],
        method: str,
        ctx: str,
    ) -> tuple[NavigationEntity, VerifiedSourceView]:
        # verify local source bytes/buffer once per URI (preserving StaleSymbolSourceError on local drift)
        verified_view = self._ls._get_verified_source_view(snapshot, views_cache)
        self._validate_range_utf16_bounds(verified_view, raw_ent["range"], method, f"{ctx}.range")
        self._validate_range_utf16_bounds(verified_view, raw_ent["selectionRange"], method, f"{ctx}.selectionRange")
        entity = self._materialize_entity(raw_ent, snapshot, include_body=False, views_cache=views_cache)
        return entity, verified_view

    def _decode_and_admit_outgoing_response(
        self,
        response: object,
        *,
        request_uri: str,
        submitted_script_evidence: SymbolSourceEvidence | None,
    ) -> AuthoritativeOutgoingResult:
        method = self.METHOD_OUTGOING_CALLS
        if not isinstance(response, dict):
            raise self._proto_err(method, f"expected object, got {type(response).__name__}.")
        payload = cast(dict[str, Any], response)
        keys = set(payload.keys())
        for k in keys:
            if payload[k] is None:
                raise self._proto_err(method, f"field '{k}' must not be null.")

        status = payload.get("status")
        if status not in ("complete", "partial", "unsupported"):
            raise self._proto_err(method, f"invalid status {status!r}.")

        sources_raw = self._parse_sources_table(payload.get("sources"), method)
        entities_ordered, entities_by_id = self._parse_entities_table(payload.get("entities"), method)

        raw_sites = payload.get("sites")
        if not isinstance(raw_sites, list):
            raise self._proto_err(method, "'sites' must be a list.")

        if status == "unsupported":
            expected_unsup = {"status", "reason", "sites", "entities", "sources"}
            if keys != expected_unsup:
                raise self._proto_err(method, f"unsupported keys {sorted(keys)} != {sorted(expected_unsup)}.")
            reason = payload["reason"]
            if not isinstance(reason, str) or not reason.strip():
                raise self._proto_err(method, "unsupported status requires a non-blank reason.")
            if raw_sites or entities_ordered or sources_raw:
                raise self._proto_err(method, "unsupported status requires empty sites, entities, and sources.")
            return AuthoritativeOutgoingResult(
                status="unsupported",
                reason=self._ls._sanitize_reference_reason_text(reason),
            )

        required_analyzed = {"status", "callerId", "callerKind", "sites", "entities", "sources"}
        if status == "partial":
            required_analyzed.add("reason")
        allowed_analyzed = required_analyzed | {"prototypeId"}
        missing_keys = required_analyzed - keys
        extra_keys = keys - allowed_analyzed
        if missing_keys or extra_keys:
            raise self._proto_err(
                method,
                f"{status} keys mismatch (missing={sorted(missing_keys)}, extra={sorted(extra_keys)}).",
            )

        server_reason: str | None = None
        if status == "partial":
            r = payload["reason"]
            if not isinstance(r, str) or not r.strip():
                raise self._proto_err(method, "partial status requires a non-blank reason.")
            server_reason = r

        caller_id = payload["callerId"]
        if not isinstance(caller_id, str) or caller_id not in entities_by_id:
            raise self._proto_err(method, f"callerId {caller_id!r} not found in entities.")
        caller_kind = payload["callerKind"]
        if not isinstance(caller_kind, str) or caller_kind not in _VALID_OUTGOING_CALLER_KINDS:
            raise self._proto_err(method, f"invalid callerKind {caller_kind!r}.")

        caller_raw = entities_by_id[caller_id]
        if caller_kind == "script":
            if caller_raw["entityKind"] != "file":
                raise self._proto_err(method, f"script caller must have entityKind 'file', got {caller_raw['entityKind']!r}.")
        else:
            if caller_raw["entityKind"] != "symbol" or caller_raw["symbolKind"] not in _CALLABLE_CALLER_SYMBOL_KINDS:
                raise self._proto_err(
                    method,
                    f"callable caller must be a function/method/constructor symbol, got {caller_raw['entityKind']!r}/{caller_raw['symbolKind']!r}.",
                )
        if submitted_script_evidence is not None and caller_kind != "script":
            raise self._proto_err(method, f"script request must resolve to callerKind 'script', got {caller_kind!r}.")
        if submitted_script_evidence is None and caller_kind == "script":
            raise self._proto_err(method, "named outgoing request must not resolve to callerKind 'script'.")

        prototype_id: str | None = None
        proto_raw: dict[str, Any] | None = None
        if "prototypeId" in payload:
            raw_proto_id = payload["prototypeId"]
            if not isinstance(raw_proto_id, str) or raw_proto_id not in entities_by_id:
                raise self._proto_err(method, f"prototypeId {raw_proto_id!r} not found in entities.")
            if raw_proto_id == caller_id:
                raise self._proto_err(method, "prototypeId must be distinct from callerId.")
            if submitted_script_evidence is not None or caller_kind not in ("method", "static_method", "constructor"):
                raise self._proto_err(method, f"prototypeId is only valid for method/constructor callers, not {caller_kind!r}.")
            proto_ent = entities_by_id[raw_proto_id]
            if (
                proto_ent["entityKind"] != "symbol"
                or proto_ent["declarationRole"] != "prototype"
                or proto_ent["symbolKind"] not in _CALLABLE_CALLER_SYMBOL_KINDS
            ):
                raise self._proto_err(method, f"prototypeId {raw_proto_id!r} does not reference a valid method prototype entity.")
            prototype_id = raw_proto_id
            proto_raw = proto_ent

        # parse sites strictly and collect all referenced entity IDs for pre-filter closure
        referenced_ids: set[str] = {caller_id}
        if prototype_id is not None:
            referenced_ids.add(prototype_id)

        parsed_sites: list[dict[str, Any]] = []
        for idx, raw_site in enumerate(raw_sites):
            if not isinstance(raw_site, dict):
                raise self._proto_err(method, f"sites[{idx}] must be an object.")
            site_obj = cast(dict[str, Any], raw_site)
            for k in site_obj:
                if site_obj[k] is None:
                    raise self._proto_err(method, f"sites[{idx}].{k} must not be null.")
            site_kind = site_obj.get("kind")
            site_range = self._parse_range(site_obj.get("range"), method, f"sites[{idx}].range")
            expr = site_obj.get("expression")
            if not isinstance(expr, str) or not expr:
                raise self._proto_err(method, f"sites[{idx}].expression must be a non-empty string.")

            if site_kind == "resolved":
                if set(site_obj.keys()) != {"range", "expression", "kind", "edges"}:
                    raise self._proto_err(method, f"sites[{idx}] resolved keys {sorted(site_obj.keys())} are invalid.")
                raw_edges = site_obj["edges"]
                if not isinstance(raw_edges, list) or not raw_edges:
                    raise self._proto_err(method, f"sites[{idx}].edges must be a non-empty list.")
                parsed_edges: list[dict[str, Any]] = []
                for eidx, raw_edge in enumerate(raw_edges):
                    if not isinstance(raw_edge, dict):
                        raise self._proto_err(method, f"sites[{idx}].edges[{eidx}] must be an object.")
                    eobj = cast(dict[str, Any], raw_edge)
                    if set(eobj.keys()) != {"target", "targetKind", "edgeKind", "isVirtualDispatch"}:
                        raise self._proto_err(method, f"sites[{idx}].edges[{eidx}] has invalid keys {sorted(eobj.keys())}.")
                    target_kind = eobj["targetKind"]
                    edge_kind = eobj["edgeKind"]
                    is_virtual = eobj["isVirtualDispatch"]
                    if not isinstance(target_kind, str) or target_kind not in _VALID_OUTGOING_TARGET_KINDS:
                        raise self._proto_err(method, f"sites[{idx}].edges[{eidx}].targetKind invalid: {target_kind!r}.")
                    if not isinstance(edge_kind, str) or edge_kind not in _VALID_OUTGOING_EDGE_KINDS:
                        raise self._proto_err(method, f"sites[{idx}].edges[{eidx}].edgeKind invalid: {edge_kind!r}.")
                    if type(is_virtual) is not bool:
                        raise self._proto_err(method, f"sites[{idx}].edges[{eidx}].isVirtualDispatch must be bool.")

                    raw_target = eobj["target"]
                    if not isinstance(raw_target, dict):
                        raise self._proto_err(method, f"sites[{idx}].edges[{eidx}].target must be an object.")
                    tobj = cast(dict[str, Any], raw_target)
                    tkind = tobj.get("kind")
                    if tkind == "entity":
                        if set(tobj.keys()) != {"kind", "entityId"}:
                            raise self._proto_err(method, f"sites[{idx}].edges[{eidx}].target has invalid keys.")
                        eid = tobj["entityId"]
                        if not isinstance(eid, str) or eid not in entities_by_id:
                            raise self._proto_err(method, f"sites[{idx}].edges[{eidx}].target.entityId {eid!r} not found in entities.")
                        ent = entities_by_id[eid]
                        if target_kind == "unknown":
                            raise self._proto_err(
                                method, f"sites[{idx}].edges[{eidx}] local entity target cannot have targetKind 'unknown'."
                            )
                        if ent["entityKind"] == "file":
                            if target_kind != "script":
                                raise self._proto_err(method, f"sites[{idx}].edges[{eidx}] file target requires targetKind 'script'.")
                        elif ent["entityKind"] == "symbol":
                            if ent["symbolKind"] not in _CALLABLE_TARGET_SYMBOL_KINDS:
                                raise self._proto_err(method, f"sites[{idx}].edges[{eidx}] local symbol target must be callable.")
                            if target_kind in ("script", "builtin"):
                                raise self._proto_err(
                                    method,
                                    f"sites[{idx}].edges[{eidx}] local symbol target cannot have targetKind {target_kind!r}.",
                                )
                        else:
                            raise self._proto_err(
                                method,
                                f"sites[{idx}].edges[{eidx}] local target cannot have entityKind {ent['entityKind']!r}.",
                            )
                        referenced_ids.add(eid)
                        parsed_edges.append(
                            {
                                "targetKindType": "entity",
                                "entityId": eid,
                                "targetKind": cast(OutgoingCallTargetKind, target_kind),
                                "edgeKind": cast(OutgoingCallEdgeKind, edge_kind),
                                "isVirtualDispatch": is_virtual,
                            }
                        )
                    elif tkind == "external":
                        if set(tobj.keys()) != {"kind", "externalTarget"}:
                            raise self._proto_err(method, f"sites[{idx}].edges[{eidx}].target has invalid keys.")
                        ext = self._parse_external_target(
                            tobj["externalTarget"],
                            method,
                            f"sites[{idx}].edges[{eidx}].target.externalTarget",
                        )
                        if ext.kind not in _CALLABLE_EXTERNAL_KINDS:
                            raise self._proto_err(
                                method,
                                f"sites[{idx}].edges[{eidx}].target.externalTarget.kind {ext.kind!r} is not callable.",
                            )
                        if target_kind != ext.kind:
                            raise self._proto_err(
                                method,
                                f"sites[{idx}].edges[{eidx}].targetKind {target_kind!r} disagrees with externalTarget.kind {ext.kind!r}.",
                            )
                        parsed_edges.append(
                            {
                                "targetKindType": "external",
                                "externalTarget": ext,
                                "targetKind": cast(OutgoingCallTargetKind, target_kind),
                                "edgeKind": cast(OutgoingCallEdgeKind, edge_kind),
                                "isVirtualDispatch": is_virtual,
                            }
                        )
                    else:
                        raise self._proto_err(method, f"sites[{idx}].edges[{eidx}].target.kind invalid: {tkind!r}.")
                parsed_sites.append({"kind": "resolved", "range": site_range, "expression": expr, "edges": parsed_edges})
            elif site_kind == "unresolved":
                if status == "complete":
                    raise self._proto_err(method, "complete outgoing result forbids unresolved sites.")
                if set(site_obj.keys()) != {"range", "expression", "kind", "issue", "reason", "candidates"}:
                    raise self._proto_err(method, f"sites[{idx}] unresolved keys {sorted(site_obj.keys())} are invalid.")
                issue = site_obj["issue"]
                if not isinstance(issue, str) or issue not in _VALID_WIRE_OUTGOING_UNRESOLVED_KINDS:
                    raise self._proto_err(method, f"sites[{idx}].issue invalid: {issue!r}.")
                s_reason = site_obj["reason"]
                if not isinstance(s_reason, str) or not s_reason.strip():
                    raise self._proto_err(method, f"sites[{idx}].reason must be a non-blank string.")
                raw_cands = site_obj["candidates"]
                if not isinstance(raw_cands, list):
                    raise self._proto_err(method, f"sites[{idx}].candidates must be a list.")
                parsed_cands: list[dict[str, Any]] = []
                for cidx, raw_cand in enumerate(raw_cands):
                    if not isinstance(raw_cand, dict):
                        raise self._proto_err(method, f"sites[{idx}].candidates[{cidx}] must be an object.")
                    cobj = cast(dict[str, Any], raw_cand)
                    ckind = cobj.get("kind")
                    clabel = cobj.get("label")
                    if not isinstance(clabel, str) or not clabel.strip():
                        raise self._proto_err(method, f"sites[{idx}].candidates[{cidx}].label must be a non-blank string.")
                    if ckind == "local":
                        if set(cobj.keys()) != {"kind", "label", "entityId"}:
                            raise self._proto_err(method, f"sites[{idx}].candidates[{cidx}] local candidate has invalid keys.")
                        ceid = cobj["entityId"]
                        if not isinstance(ceid, str) or ceid not in entities_by_id:
                            raise self._proto_err(method, f"sites[{idx}].candidates[{cidx}].entityId {ceid!r} not found in entities.")
                        referenced_ids.add(ceid)
                        parsed_cands.append({"kind": "local", "label": clabel, "entityId": ceid})
                    elif ckind == "external":
                        if set(cobj.keys()) != {"kind", "label", "externalTarget"}:
                            raise self._proto_err(method, f"sites[{idx}].candidates[{cidx}] external candidate has invalid keys.")
                        cext = self._parse_external_target(
                            cobj["externalTarget"],
                            method,
                            f"sites[{idx}].candidates[{cidx}].externalTarget",
                        )
                        parsed_cands.append({"kind": "external", "label": clabel, "externalTarget": cext})
                    elif ckind == "label":
                        if set(cobj.keys()) != {"kind", "label"}:
                            raise self._proto_err(method, f"sites[{idx}].candidates[{cidx}] label candidate has invalid keys.")
                        parsed_cands.append({"kind": "label", "label": clabel})
                    else:
                        raise self._proto_err(method, f"sites[{idx}].candidates[{cidx}].kind invalid: {ckind!r}.")
                parsed_sites.append(
                    {
                        "kind": "unresolved",
                        "range": site_range,
                        "expression": expr,
                        "issue": cast(OutgoingCallUnresolvedKind, issue),
                        "reason": s_reason,
                        "candidates": parsed_cands,
                    }
                )
            else:
                raise self._proto_err(method, f"sites[{idx}].kind must be 'resolved' or 'unresolved', got {site_kind!r}.")

        # validate exact table closure BEFORE any project-policy filtering
        if referenced_ids != set(entities_by_id.keys()):
            raise self._proto_err(method, "outgoing entity table must match referenced IDs 1-to-1.")
        referenced_uris = {entities_by_id[eid]["uri"] for eid in referenced_ids}
        if referenced_uris != set(sources_raw.keys()):
            raise self._proto_err(method, "outgoing sources table must match referenced entity URIs 1-to-1.")

        # require request URI to match caller or verified prototype; for scripts also match submitted revision
        req_key = self._canonical_file_uri_key(request_uri)
        caller_key = self._canonical_file_uri_key(caller_raw["uri"])
        proto_key = self._canonical_file_uri_key(proto_raw["uri"]) if proto_raw is not None else None
        if submitted_script_evidence is not None:
            if req_key != caller_key:
                raise self._proto_err(method, "script response caller URI does not match the requested script URI.")
            returned_script_ev = sources_raw[caller_raw["uri"]][1]
            if returned_script_ev != submitted_script_evidence:
                raise self._proto_err(method, "script response source evidence does not match the submitted revision.")
        elif req_key != caller_key and (proto_key is None or req_key != proto_key):
            raise self._proto_err(method, "outgoing response caller/prototype URI does not match the requested file URI.")

        # evaluate project admission on all local source URIs
        admitted_snapshots: dict[str, SymbolSourceSnapshot] = {}
        rejected_reasons: dict[str, str] = {}
        for uri, (_, evidence) in sources_raw.items():
            admitted, reject_reason = self._check_uri_admission(uri)
            if admitted is None:
                rejected_reasons[uri] = reject_reason or "outside_repository"
            else:
                abs_path, rel_path = admitted
                admitted_snapshots[uri] = SymbolSourceSnapshot(
                    uri=uri,
                    absolute_path=abs_path,
                    relative_path=rel_path,
                    evidence=evidence,
                )

        # refuse disallowed caller or prototype
        caller_uri = caller_raw["uri"]
        if caller_uri not in admitted_snapshots:
            reject_reason = rejected_reasons.get(caller_uri, "outside_repository")
            label = self._format_admission_refusal_target(caller_uri, reject_reason)
            raise ValueError(f"Selected outgoing-calls caller at {label} was rejected by project admission policy ({reject_reason}).")
        if proto_raw is not None and proto_raw["uri"] not in admitted_snapshots:
            reject_reason = rejected_reasons.get(proto_raw["uri"], "outside_repository")
            label = self._format_admission_refusal_target(proto_raw["uri"], reject_reason)
            raise ValueError(f"Linked method prototype at {label} was rejected by project admission policy ({reject_reason}).")

        # verify retained sources once per URI via request-local cache
        views_cache: dict[str, VerifiedSourceView] = {}
        materialized_entities: dict[str, NavigationEntity] = {}

        def get_verified_entity(eid: str, ctx_label: str) -> tuple[NavigationEntity, VerifiedSourceView]:
            ent_raw = entities_by_id[eid]
            snap = admitted_snapshots[ent_raw["uri"]]
            if eid in materialized_entities:
                view = self._ls._get_verified_source_view(snap, views_cache)
                return materialized_entities[eid], view
            ent, view = self._verify_and_materialize_outgoing_entity(
                ent_raw,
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

        # validate every site range against physical caller and filter secondary targets
        sites_out: list[OutgoingCallSite] = []
        dropped_locations: list[NavigationDroppedLocation] = []

        for idx, psite in enumerate(parsed_sites):
            site_range: NavigationRange = psite["range"]
            self._validate_range_utf16_bounds(caller_view, site_range, method, f"sites[{idx}].range")
            if not self._range_within(site_range, caller_entity.range):
                raise self._proto_err(method, f"sites[{idx}].range lies outside the physical caller range.")

            if psite["kind"] == "resolved":
                kept_edges: list[CallEdge] = []
                for eidx, pedge in enumerate(psite["edges"]):
                    if pedge["targetKindType"] == "entity":
                        eid = pedge["entityId"]
                        ent_uri = entities_by_id[eid]["uri"]
                        if ent_uri not in admitted_snapshots:
                            reject_reason = rejected_reasons.get(ent_uri, "outside_repository")
                            dropped_locations.append(NavigationDroppedLocation(uri="", path=None, reason=reject_reason))
                            continue
                        target_ent, _ = get_verified_entity(eid, f"sites[{idx}].edges[{eidx}]")
                        kept_edges.append(
                            CallEdge(
                                target=target_ent,
                                target_kind=pedge["targetKind"],
                                edge_kind=pedge["edgeKind"],
                                is_virtual_dispatch=pedge["isVirtualDispatch"],
                            )
                        )
                    else:
                        ext: ExternalNavigationTarget = pedge["externalTarget"]
                        ok, drop_reason = self._check_external_target_admission(
                            ext,
                            method,
                            f"sites[{idx}].edges[{eidx}].target.externalTarget",
                            refuse_selected=False,
                        )
                        if not ok:
                            dropped_locations.append(NavigationDroppedLocation(uri="", path=None, reason=drop_reason or "ignored_path"))
                            continue
                        kept_edges.append(
                            CallEdge(
                                target=ext,
                                target_kind=pedge["targetKind"],
                                edge_kind=pedge["edgeKind"],
                                is_virtual_dispatch=pedge["isVirtualDispatch"],
                            )
                        )

                if kept_edges:
                    sites_out.append(
                        ResolvedCallSite(
                            range=site_range,
                            expression=psite["expression"],
                            edges=tuple(kept_edges),
                        )
                    )
                else:
                    sites_out.append(
                        UnresolvedCallSite(
                            range=site_range,
                            expression=psite["expression"],
                            issue="filtered_target",
                            reason="Call target was omitted by project access policy.",
                            candidates=(),
                        )
                    )
            else:
                kept_cands: list[NavigationDefinitionCandidate] = []
                for cidx, pcand in enumerate(psite["candidates"]):
                    if pcand["kind"] == "local":
                        ceid = pcand["entityId"]
                        cand_uri = entities_by_id[ceid]["uri"]
                        if cand_uri not in admitted_snapshots:
                            reject_reason = rejected_reasons.get(cand_uri, "outside_repository")
                            dropped_locations.append(NavigationDroppedLocation(uri="", path=None, reason=reject_reason))
                            continue
                        cand_ent, _ = get_verified_entity(ceid, f"sites[{idx}].candidates[{cidx}]")
                        kept_cands.append(LocalDefinitionCandidate(label=pcand["label"], entity=cand_ent))
                    elif pcand["kind"] == "external":
                        cext: ExternalNavigationTarget = pcand["externalTarget"]
                        ok, drop_reason = self._check_external_target_admission(
                            cext,
                            method,
                            f"sites[{idx}].candidates[{cidx}].externalTarget",
                            refuse_selected=False,
                        )
                        if not ok:
                            dropped_locations.append(NavigationDroppedLocation(uri="", path=None, reason=drop_reason or "ignored_path"))
                            continue
                        kept_cands.append(ExternalDefinitionCandidate(label=pcand["label"], target=cext))
                    else:
                        kept_cands.append(LabelOnlyDefinitionCandidate(label=pcand["label"]))
                sites_out.append(
                    UnresolvedCallSite(
                        range=site_range,
                        expression=psite["expression"],
                        issue=psite["issue"],
                        reason=self._ls._sanitize_reference_reason_text(psite["reason"]),
                        candidates=tuple(kept_cands),
                    )
                )

        final_status: OutgoingCallsCompletenessStatus = cast(OutgoingCallsCompletenessStatus, status)
        final_reason: str | None = self._ls._sanitize_reference_reason_text(server_reason) if server_reason is not None else None
        if dropped_locations:
            final_status = "partial"
            counts_by_reason: dict[str, int] = defaultdict(int)
            for dropped in dropped_locations:
                counts_by_reason[dropped.reason] += 1
            breakdown = ", ".join(f"{r}={c}" for r, c in sorted(counts_by_reason.items()))
            drop_msg = f"Omitted {len(dropped_locations)} outgoing call target(s) by project access policy ({breakdown})."
            final_reason = f"{drop_msg} {final_reason}" if final_reason else drop_msg

        return AuthoritativeOutgoingResult(
            status=final_status,
            caller=caller_entity,
            caller_kind=cast(OutgoingCallerKind, caller_kind),
            prototype=prototype_entity,
            sites=tuple(sites_out),
            reason=final_reason,
            dropped_locations=tuple(dropped_locations),
        )
