"""Source-bound MATLAB mutation planning and validation of operation-specific results."""

# SPDX-License-Identifier: MIT

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any, Literal, cast, overload

from solidlsp import ls_types
from solidlsp.ls import MutationPlan, MutationPlanToken, RenameCollision, RenameRefusal, SafeDeleteRefusal, UnresolvedReferenceCandidate
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.ls_utils import PathUtils
from solidlsp.navigation import AuthoritativeMutations, BoundSymbolTarget

if TYPE_CHECKING:
    from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer
    from solidlsp.language_servers.matlab_navigation import MatlabAuthoritativeNavigation


class MatlabAuthoritativeMutations(AuthoritativeMutations):
    """Plans a mutation against a specific source revision in one server request."""

    _METHOD = "matlab/planMutation"
    _REFUSAL_FIELDS = frozenset({"outcome", "code", "reason", "failedFiles", "skippedFiles", "unresolvedCandidates"})

    def __init__(self, language_server: MatlabLanguageServer, navigation: MatlabAuthoritativeNavigation) -> None:
        self._ls = language_server
        self._navigation = navigation

    def plan_rename(self, target: BoundSymbolTarget, new_name: str) -> MutationPlan | RenameRefusal:
        if not self._ls._require_protocol_session().index_workspace:
            return RenameRefusal(
                code="unsupported", reason="MATLAB workspace indexing (index_workspace) is disabled. Rename is unavailable."
            )
        if not isinstance(new_name, str) or not new_name.strip():
            raise ValueError("new_name must be a non-blank string.")
        return self._plan(target, "rename", new_name=new_name)

    def plan_safe_delete(self, target: BoundSymbolTarget) -> MutationPlan | SafeDeleteRefusal:
        if not self._ls._require_protocol_session().index_workspace:
            return SafeDeleteRefusal(
                code="unsupported", reason="MATLAB workspace indexing (index_workspace) is disabled. Safe delete is unavailable."
            )
        return self._plan(target, "safeDelete")

    @overload
    def _plan(self, target: BoundSymbolTarget, operation: Literal["rename"], *, new_name: str) -> MutationPlan | RenameRefusal: ...

    @overload
    def _plan(self, target: BoundSymbolTarget, operation: Literal["safeDelete"]) -> MutationPlan | SafeDeleteRefusal: ...

    def _plan(
        self, target: BoundSymbolTarget, operation: Literal["rename", "safeDelete"], *, new_name: str | None = None
    ) -> MutationPlan | RenameRefusal | SafeDeleteRefusal:
        # submit a single request against the selected revision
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
        payload = cast(dict[str, Any], response)
        outcome = payload.get("outcome")
        if outcome == "planned":
            return self._parse_plan(payload, "rename" if operation == "rename" else "delete")
        if outcome != "refused":
            raise self._invalid(f"unknown outcome {outcome!r}")

        # retain proven conflicts independently of incomplete analysis
        evidence = "collisions" if operation == "rename" else "blockingReferences"
        if payload.keys() != self._REFUSAL_FIELDS | {evidence}:
            raise self._invalid(f"invalid fields for {operation} refusal")
        code = payload["code"]
        if code not in ("partial", "unsupported", "rejected"):
            raise self._invalid(f"unknown refusal code {code!r}")
        reason = self._non_blank(payload["reason"], "reason")
        failed = self._paths(payload, "failedFiles")
        skipped = self._paths(payload, "skippedFiles")
        unresolved = self._parse_unresolved_candidates(payload["unresolvedCandidates"])
        if operation == "rename":
            return RenameRefusal(
                code=code,
                reason=reason,
                failed_files=failed,
                skipped_files=skipped,
                unresolved_candidates=unresolved,
                collisions=self._parse_rename_collisions(payload["collisions"]),
            )
        return SafeDeleteRefusal(
            code=code,
            reason=reason,
            failed_files=failed,
            skipped_files=skipped,
            unresolved_candidates=unresolved,
            blocking_references=self._parse_blocking_references(payload["blockingReferences"]),
        )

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

    def _paths(self, payload: dict[str, Any], name: str) -> tuple[str, ...]:
        return tuple(self._ls._MatlabWireValidators._parse_string_list(payload[name], name, allow_none=False, rpc_name=self._METHOD))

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

    def _parse_plan(self, payload: dict[str, Any], kind: Literal["rename", "delete"]) -> MutationPlan:
        self._require_allowed(payload, {"outcome", "workspaceEdit", "planToken", "summary"})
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
        return MutationPlan(workspace_edit=cast(ls_types.WorkspaceEdit, edit), plan_token=token, summary=summary)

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

    @classmethod
    def _diagnostic_records(cls, value: object, name: str) -> Iterator[dict[str, object]]:
        """Validate the container and object shape of a refusal evidence array."""
        if not isinstance(value, list):
            raise cls._invalid(f"{name} must be a list")
        for item in value:
            if not isinstance(item, dict):
                raise cls._invalid(f"{name} must contain objects")
            yield cast(dict[str, object], item)

    def _parse_unresolved_candidates(self, value: object) -> tuple[UnresolvedReferenceCandidate, ...]:
        parsed: list[UnresolvedReferenceCandidate] = []
        for item in self._diagnostic_records(value, "unresolvedCandidates"):
            if item.keys() != {"uri", "range", "expression", "reason"}:
                raise self._invalid("malformed unresolved candidate")
            parsed.append(
                UnresolvedReferenceCandidate(
                    uri=self._non_blank(item["uri"], "candidate URI"),
                    expression=self._non_blank(item["expression"], "candidate expression"),
                    reason=self._non_blank(item["reason"], "candidate reason"),
                    range=self._ls._MatlabWireValidators._validate_lsp_range(
                        item["range"], "unresolvedCandidates", rpc_name=self._METHOD, exact_keys=True
                    ),
                )
            )
        return tuple(parsed)

    def _parse_blocking_references(self, value: object) -> tuple[ls_types.Location, ...]:
        parsed: list[ls_types.Location] = []
        for item in self._diagnostic_records(value, "blockingReferences"):
            if item.keys() != {"uri", "range"}:
                raise self._invalid("malformed blocking reference")
            uri = self._non_blank(item["uri"], "blocking reference URI")
            absolute_path = PathUtils.uri_to_path(uri)
            parsed.append(
                ls_types.Location(
                    uri=uri,
                    range=self._ls._MatlabWireValidators._validate_lsp_range(
                        item["range"], "blockingReferences", rpc_name=self._METHOD, exact_keys=True
                    ),
                    absolutePath=absolute_path,
                    relativePath=PathUtils.get_relative_path(absolute_path, self._ls.repository_root_path),
                )
            )
        return tuple(parsed)

    def _parse_rename_collisions(self, value: object) -> tuple[RenameCollision, ...]:
        parsed: list[RenameCollision] = []
        for item in self._diagnostic_records(value, "collisions"):
            self._require_allowed(item, {"uri", "range", "kind", "message"})
            location = None
            if "range" in item:
                location = self._ls._MatlabWireValidators._validate_lsp_range(
                    item["range"], "collisions", rpc_name=self._METHOD, exact_keys=True
                )
            parsed.append(
                RenameCollision(
                    uri=self._non_blank(item.get("uri"), "collision URI"),
                    kind=self._non_blank(item.get("kind"), "collision kind"),
                    message=self._non_blank(item.get("message"), "collision message"),
                    range=location,
                )
            )
        return tuple(parsed)
