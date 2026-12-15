"""Source-bound MATLAB mutation planning and validation of operation-specific results."""

# SPDX-License-Identifier: MIT

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Literal, Never, cast

from solidlsp import ls_types
from solidlsp.ls import MutationPlanToken, ReferenceCompletenessStatus, SafeDeletePlanResult, WorkspaceEditPlan
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.ls_utils import PathUtils
from solidlsp.navigation import AuthoritativeMutations, BoundSymbolTarget

if TYPE_CHECKING:
    from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer
    from solidlsp.language_servers.matlab_navigation import MatlabAuthoritativeNavigation


class MatlabAuthoritativeMutations(AuthoritativeMutations):
    """Plans a mutation against a specific source revision in one server request."""

    _METHOD = "matlab/planMutation"
    _REFUSAL_FIELDS = frozenset({"status", "reason", "failedFiles", "skippedFiles", "unresolvedCandidates"})

    def __init__(self, language_server: MatlabLanguageServer, navigation: MatlabAuthoritativeNavigation) -> None:
        self._ls = language_server
        self._navigation = navigation

    def plan_rename(self, target: BoundSymbolTarget, new_name: str) -> WorkspaceEditPlan:
        if not self._ls._require_protocol_session().index_workspace:
            raise SolidLSPException("MATLAB workspace indexing (index_workspace) is disabled. Rename is unavailable.")
        if not isinstance(new_name, str) or not new_name.strip():
            raise ValueError("new_name must be a non-blank string.")

        payload = self._request(target, "rename", new_name=new_name)
        if payload.get("status") == "complete":
            return self._parse_plan(payload, "rename")
        self._raise_rename_refusal(payload)

    def plan_safe_delete(self, target: BoundSymbolTarget) -> SafeDeletePlanResult:
        if not self._ls._require_protocol_session().index_workspace:
            return SafeDeletePlanResult(
                can_delete=False,
                status="unsupported",
                reason="MATLAB workspace indexing (index_workspace) is disabled. Safe delete is unavailable.",
            )

        payload = self._request(target, "safeDelete")
        can_delete = payload.get("canDelete")
        if type(can_delete) is not bool:
            raise self._invalid("canDelete must be a boolean")
        status = payload.get("status")
        if status not in ("complete", "partial", "unsupported"):
            raise self._invalid(f"unsupported status {status!r}")
        if can_delete != (status == "complete"):
            raise self._invalid("canDelete must match status='complete'")
        if can_delete:
            return SafeDeletePlanResult(can_delete=True, status="complete", plan=self._parse_plan(payload, "delete"))

        # preserve blockers even when the search was incomplete
        self._require_allowed(payload, self._REFUSAL_FIELDS | {"canDelete", "blockingReferences"})
        reason = self._non_blank(payload.get("reason"), "reason")
        blockers = self._normalize_safe_delete_blocking_locations(payload.get("blockingReferences", []))
        return SafeDeletePlanResult(
            can_delete=False,
            status=cast(ReferenceCompletenessStatus, status),
            reason=reason,
            blocking_references=blockers,
            failed_files=self._paths(payload, "failedFiles"),
            skipped_files=self._paths(payload, "skippedFiles"),
            unresolved_candidates=self._ls._MatlabWireValidators._parse_unresolved_candidates(
                payload.get("unresolvedCandidates", []), allow_none=False, rpc_name=self._METHOD
            ),
        )

    def _request(
        self, target: BoundSymbolTarget, operation: Literal["rename", "safeDelete"], *, new_name: str | None = None
    ) -> dict[str, Any]:
        if not isinstance(target, BoundSymbolTarget):
            raise TypeError("Expected a source-bound MATLAB symbol target.")
        params: dict[str, Any] = {"operation": operation, "target": self._navigation.encode_bound_target(target)}
        if operation == "rename":
            params["newName"] = new_name

        try:
            response = self._ls.server.send_request(self._METHOD, params)
        except SolidLSPException as exc:
            self._navigation.raise_if_target_selection_error(exc, method=self._METHOD)
            raise
        if not isinstance(response, dict):
            raise self._invalid("expected an object")
        return cast(dict[str, Any], response)

    @classmethod
    def _invalid(cls, detail: str) -> SolidLSPException:
        return SolidLSPException(f"Invalid {cls._METHOD} response: {detail}")

    @classmethod
    def _non_blank(cls, field: object, name: str) -> str:
        if not isinstance(field, str) or not field.strip():
            raise cls._invalid(f"{name} must be a non-blank string")
        return field

    @classmethod
    def _require_allowed(cls, payload: dict[str, Any], allowed: set[str] | frozenset[str]) -> None:
        if extra := payload.keys() - allowed:
            raise cls._invalid(f"unexpected fields {extra!r}")

    def _paths(self, payload: dict[str, Any], name: str) -> list[str]:
        return self._ls._MatlabWireValidators._parse_string_list(payload.get(name, []), name, allow_none=False, rpc_name=self._METHOD)

    @classmethod
    def _digest(cls, value: object, name: str) -> str:
        if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
            raise cls._invalid(f"{name} must be a 64-character lowercase SHA-256 digest")
        return value

    @classmethod
    def _parse_plan_token(cls, value: object) -> MutationPlanToken:
        if not isinstance(value, dict) or set(value) != {"planId", "editDigest", "touchedFileHashes"}:
            raise cls._invalid("planToken requires exactly planId, editDigest and touchedFileHashes")
        token = cast(dict[str, object], value)
        hashes = token["touchedFileHashes"]
        if not isinstance(hashes, dict):
            raise cls._invalid("touchedFileHashes must be an object")
        return MutationPlanToken(
            plan_id=cls._non_blank(token["planId"], "planId"),
            edit_digest=cls._digest(token["editDigest"], "editDigest"),
            touched_file_hashes={
                cls._non_blank(uri, "touched file URI"): cls._digest(digest, "touched file hash") for uri, digest in hashes.items()
            },
        )

    def _parse_plan(self, payload: dict[str, Any], kind: Literal["rename", "delete"]) -> WorkspaceEditPlan:
        allowed = {"status", "workspaceEdit", "planToken", "summary"}
        if kind == "delete":
            allowed.add("canDelete")
        self._require_allowed(payload, allowed)
        summary = payload.get("summary")
        if "summary" in payload and not isinstance(summary, str):
            raise self._invalid("summary must be a string")
        token = self._parse_plan_token(payload.get("planToken"))
        edit = payload.get("workspaceEdit")
        if not isinstance(edit, dict) or set(edit) != {"documentChanges"}:
            raise self._invalid("workspaceEdit requires documentChanges")
        changes = edit["documentChanges"]
        if not isinstance(changes, list) or not changes:
            raise self._invalid("documentChanges must be a non-empty list")

        # allow only text edits and the requested resource operation
        for change in changes:
            if not isinstance(change, dict):
                raise self._invalid("documentChanges entries must be objects")
            if "kind" not in change:
                self._validate_text_edits(change)
                continue
            if change["kind"] != kind:
                raise self._invalid(f"unexpected resource operation {change['kind']!r}")
            if kind == "rename":
                self._require_allowed(change, {"kind", "oldUri", "newUri", "options"})
                self._non_blank(change.get("oldUri"), "oldUri")
                self._non_blank(change.get("newUri"), "newUri")
                options = {"overwrite", "ignoreIfExists"}
            else:
                self._require_allowed(change, {"kind", "uri", "options"})
                self._non_blank(change.get("uri"), "uri")
                options = {"recursive", "ignoreIfNotExists"}
            values = change.get("options", {})
            if not isinstance(values, dict) or any(k not in options or type(v) is not bool for k, v in values.items()):
                raise self._invalid(f"invalid {kind} options")
        return WorkspaceEditPlan(workspace_edit=cast(ls_types.WorkspaceEdit, edit), plan_token=token, summary=summary)

    def _validate_text_edits(self, change: dict[str, Any]) -> None:
        if set(change) != {"textDocument", "edits"}:
            raise self._invalid("expected a TextDocumentEdit")
        doc = change["textDocument"]
        if not isinstance(doc, dict) or set(doc) != {"uri", "version"}:
            raise self._invalid("textDocument requires uri and version")
        self._non_blank(doc["uri"], "textDocument.uri")
        version = doc["version"]
        if version is not None and (type(version) is not int or not -(2**31) <= version < 2**31):
            raise self._invalid("version must be a signed 32-bit integer or null")
        edits = change["edits"]
        if not isinstance(edits, list) or not edits:
            raise self._invalid("edits must be a non-empty list")
        for edit in edits:
            if not isinstance(edit, dict) or set(edit) != {"range", "newText"} or not isinstance(edit["newText"], str):
                raise self._invalid("expected a TextEdit with range and newText")
            self._ls._MatlabWireValidators._validate_lsp_range(
                edit["range"], "documentChanges.edits", rpc_name=self._METHOD, exact_keys=True
            )

    def _normalize_safe_delete_blocking_locations(self, raw_locations: object) -> list[ls_types.Location]:
        if not isinstance(raw_locations, list):
            raise SolidLSPException("Invalid matlab/planMutation response: 'blockingReferences' must be a list")
        parsed: list[ls_types.Location] = []
        for raw_item in raw_locations:
            if not isinstance(raw_item, dict):
                raise SolidLSPException(f"Invalid matlab/planMutation response: malformed blocking reference {raw_item!r}")
            item = cast(dict[str, Any], raw_item)
            self._require_allowed(item, {"uri", "range"})
            uri = item.get("uri")
            if not isinstance(uri, str) or not uri:
                raise SolidLSPException(
                    f"Invalid matlab/planMutation response: blocking reference uri must be a non-empty string in {item!r}"
                )
            range_val = self._ls._MatlabWireValidators._validate_lsp_range(
                item.get("range"), "blockingReferences", rpc_name=self._METHOD, exact_keys=True
            )
            abs_path: str | None = None
            rel_path: str | None = None
            try:
                abs_path = PathUtils.uri_to_path(uri)
                rel_path = PathUtils.get_relative_path(abs_path, self._ls.repository_root_path)
            except Exception:
                abs_path = None
                rel_path = None
            loc: dict[str, Any] = {
                "uri": uri,
                "range": range_val,
                "absolutePath": abs_path or uri,
                "relativePath": rel_path,
            }
            parsed.append(cast(ls_types.Location, loc))
        return parsed

    def _parse_rename_collisions(self, value: object) -> list[dict[str, Any]]:
        if not isinstance(value, list):
            raise SolidLSPException("Invalid matlab/planMutation response: 'collisions' must be a list")
        parsed: list[dict[str, Any]] = []
        for raw_item in value:
            if not isinstance(raw_item, dict):
                raise SolidLSPException(f"Invalid matlab/planMutation response: collision entry must be an object, got {raw_item!r}")
            item = cast(dict[str, Any], raw_item)
            self._require_allowed(item, {"uri", "range", "kind", "message"})
            uri = item.get("uri")
            kind = item.get("kind")
            message = item.get("message")
            if not isinstance(uri, str) or not uri or not isinstance(kind, str) or not kind or not isinstance(message, str) or not message:
                raise SolidLSPException(f"Invalid matlab/planMutation response: malformed collision entry {item!r}")
            valid_range: ls_types.Range | None = None
            if "range" in item:
                valid_range = self._ls._MatlabWireValidators._validate_lsp_range(
                    item.get("range"), "collisions", rpc_name=self._METHOD, exact_keys=True
                )
            parsed.append({"uri": uri, "kind": kind, "message": message, "range": valid_range})
        return parsed

    def _raise_rename_refusal(self, payload: dict[str, Any]) -> Never:
        self._require_allowed(payload, self._REFUSAL_FIELDS | {"collisions"})
        status = payload.get("status")
        if status not in ("partial", "unsupported", "rejected"):
            raise self._invalid(f"unsupported status {status!r}")
        reason = self._non_blank(payload.get("reason"), "reason")
        failed_files = self._paths(payload, "failedFiles")
        skipped_files = self._paths(payload, "skippedFiles")
        unresolved_candidates = self._ls._MatlabWireValidators._parse_unresolved_candidates(
            payload.get("unresolvedCandidates", []), allow_none=False, rpc_name=self._METHOD
        )
        collisions = self._parse_rename_collisions(payload.get("collisions", []))

        detail_parts: list[str] = [reason]
        if collisions:
            formatted_collisions: list[str] = []
            for col in collisions[:5]:
                col_uri = col["uri"]
                col_label = col_uri
                try:
                    abs_p = PathUtils.uri_to_path(col_uri)
                    rel_p = PathUtils.get_relative_path(abs_p, self._ls.repository_root_path)
                    col_label = rel_p or abs_p
                except Exception:
                    col_label = col_uri
                col_range = col.get("range")
                loc_str = f"{col_label}:{col_range['start']['line'] + 1}" if col_range is not None else col_label
                formatted_collisions.append(f"[{col['kind']}] {loc_str}: {col['message']}")
            detail_parts.append("collisions: " + "; ".join(formatted_collisions))
        if failed_files:
            detail_parts.append(f"failed files: {', '.join(failed_files[:5])}")
        if skipped_files:
            detail_parts.append(f"skipped files: {', '.join(skipped_files[:5])}")
        if unresolved_candidates:
            first_cand = unresolved_candidates[0]
            detail_parts.append(f"unresolved candidate ({first_cand.expression}): {first_cand.reason}")

        raise SolidLSPException(f"Cannot safely rename MATLAB symbol ({status}): {'; '.join(detail_parts)}")
