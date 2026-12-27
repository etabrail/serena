"""Source-bound MATLAB mutation planning and validation of operation-specific results."""

# SPDX-License-Identifier: MIT

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, Literal, cast, overload

from solidlsp import ls_types
from solidlsp.language_servers.matlab_diagnostics import MatlabCandidateDiagnostics, MatlabEvidencePaths
from solidlsp.language_servers.matlab_navigation_files import validate_lsp_range
from solidlsp.language_servers.matlab_refusal import MatlabMutationRefusal
from solidlsp.language_servers.matlab_sources import MatlabSourceTable
from solidlsp.ls import (
    DocumentTextEdit,
    MutationOperation,
    MutationPlan,
    MutationPlanToken,
    MutationResourceInventory,
    RenameRefusal,
    ResourceDelete,
    ResourceRename,
    SafeDeleteRefusal,
)
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.navigation import AuthoritativeMutations, BoundSymbolTarget

if TYPE_CHECKING:
    from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer
    from solidlsp.language_servers.matlab_navigation import MatlabAuthoritativeNavigation


class MatlabAuthoritativeMutations(AuthoritativeMutations):
    """Plans a mutation against a specific source revision in one server request."""

    _METHOD = "matlab/planMutation"

    def __init__(self, language_server: MatlabLanguageServer, navigation: MatlabAuthoritativeNavigation) -> None:
        self._ls = language_server
        self._navigation = navigation
        self._refusals = MatlabMutationRefusal(language_server, self._METHOD)

    def plan_rename(self, target: BoundSymbolTarget, new_name: str) -> MutationPlan | RenameRefusal:
        if not isinstance(new_name, str) or not new_name.strip():
            raise ValueError("new_name must be a non-blank string.")
        return self._plan(target, "rename", new_name=new_name)

    def plan_safe_delete(self, target: BoundSymbolTarget) -> MutationPlan | SafeDeleteRefusal:
        return self._plan(target, "safeDelete")

    @overload
    def _plan(self, target: BoundSymbolTarget, operation: Literal["rename"], *, new_name: str) -> MutationPlan | RenameRefusal: ...

    @overload
    def _plan(self, target: BoundSymbolTarget, operation: Literal["safeDelete"]) -> MutationPlan | SafeDeleteRefusal: ...

    def _plan(
        self, target: BoundSymbolTarget, operation: Literal["rename", "safeDelete"], *, new_name: str | None = None
    ) -> MutationPlan | RenameRefusal | SafeDeleteRefusal:
        if not self._ls._require_protocol_session().index_workspace:
            return self._refusals.indexing_disabled(operation)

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

        return self._refusals.decode(payload, operation)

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

    @classmethod
    def _digest(cls, value: object, name: str) -> str:
        if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
            raise cls._invalid(f"{name} must be a 64-character lowercase SHA-256 digest")
        return value

    @classmethod
    def _parse_plan_token(cls, value: object) -> MutationPlanToken:
        if not isinstance(value, dict) or set(value) != {"planId", "editDigest", "resources"}:
            raise cls._invalid("planToken requires exactly planId, editDigest and resources")
        token = cast(dict[str, object], value)
        resources = token["resources"]
        if not isinstance(resources, dict) or set(resources) != {"files", "directories"}:
            raise cls._invalid("resources requires exactly files and directories")
        entries = cast(dict[str, object], resources)

        hashes = entries["files"]
        if not isinstance(hashes, dict):
            raise cls._invalid("resources.files must be an object")
        files: list[tuple[str, str]] = []
        seen_file_keys: set[str] = set()
        for uri, digest in hashes.items():
            uri = cls._non_blank(uri, "inventoried file URI")
            try:
                key = MatlabSourceTable.checked_file_key(uri)
            except (ValueError, OSError) as exc:
                raise cls._invalid("resources.files must map canonical file URIs to digests") from exc
            if key in seen_file_keys:
                raise cls._invalid("resources.files must not contain duplicate file identities")
            seen_file_keys.add(key)
            files.append((uri, cls._digest(digest, "inventoried file hash")))

        directories = entries["directories"]
        if not isinstance(directories, list):
            raise cls._invalid("resources.directories must be an array")
        directory_uris = cls._parse_directory_uris(directories)
        directory_keys = {MatlabSourceTable.checked_file_key(uri) for uri in directory_uris}
        if seen_file_keys & directory_keys:
            raise cls._invalid("resources.files and resources.directories must not share the same path identity")
        return MutationPlanToken(
            plan_id=cls._non_blank(token["planId"], "planId"),
            edit_digest=cls._digest(token["editDigest"], "editDigest"),
            resources=MutationResourceInventory(files=tuple(files), directories=directory_uris),
        )

    @classmethod
    def _parse_directory_uris(cls, directories: Sequence[object]) -> tuple[str, ...]:
        seen: set[str] = set()
        uris: list[str] = []
        for entry in directories:
            uri = cls._non_blank(entry, "touched directory URI")
            try:
                key = MatlabSourceTable.checked_file_key(uri)
            except (ValueError, OSError) as exc:
                raise cls._invalid("resources.directories must contain canonical file URIs") from exc
            if key in seen:
                raise cls._invalid("resources.directories must not contain duplicate directories")
            seen.add(key)
            uris.append(uri)
        return tuple(uris)

    def _parse_plan(self, payload: dict[str, Any], kind: Literal["rename", "delete"]) -> MutationPlan:
        fields = {"outcome", "workspaceEdit", "planToken", "summary"}
        self._require_allowed(payload, fields | {"unresolvedCandidates"} if kind == "rename" else fields)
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

        # decode every entry once into the immutable execution plan shared by admission and execution
        operations: list[MutationOperation] = []
        for change in changes:
            if not isinstance(change, dict):
                raise self._invalid("documentChanges entries must be objects")
            if "kind" not in change:
                operations.append(self._parse_text_edits(change))
                continue
            if change["kind"] != kind:
                raise self._invalid(f"unexpected resource operation {change['kind']!r}")
            if kind == "rename":
                self._require_allowed(change, {"kind", "oldUri", "newUri", "options"})
                source_uri = self._non_blank(change.get("oldUri"), "oldUri")
                new_uri = self._non_blank(change.get("newUri"), "newUri")
                option_names = {"overwrite", "ignoreIfExists"}
            else:
                self._require_allowed(change, {"kind", "uri", "options"})
                source_uri = self._non_blank(change.get("uri"), "uri")
                new_uri = None
                option_names = {"recursive", "ignoreIfNotExists"}
            values = change.get("options", {})
            if not isinstance(values, dict) or any(k not in option_names or type(v) is not bool for k, v in values.items()):
                raise self._invalid(f"invalid {kind} options")
            if kind == "rename":
                operations.append(
                    ResourceRename(
                        old_uri=source_uri,
                        new_uri=cast(str, new_uri),
                        overwrite=cast(bool, values.get("overwrite", False)),
                        ignore_if_exists=cast(bool, values.get("ignoreIfExists", False)),
                    )
                )
            else:
                operations.append(
                    ResourceDelete(
                        uri=source_uri,
                        recursive=cast(bool, values.get("recursive", False)),
                        ignore_if_not_exists=cast(bool, values.get("ignoreIfNotExists", False)),
                    )
                )

        # apply the project rules to the places which need a check
        unresolved = MatlabCandidateDiagnostics.parse(payload.get("unresolvedCandidates", []), self._METHOD)
        paths = MatlabEvidencePaths(self._ls, ignore_unsupported_files=False)
        candidates = MatlabCandidateDiagnostics.admit(paths=paths, candidates=unresolved)
        return MutationPlan(
            workspace_edit=cast(ls_types.WorkspaceEdit, edit),
            plan_token=token,
            operations=tuple(operations),
            summary=summary,
            unresolved_candidates=candidates.admitted,
            dropped_diagnostics=candidates.dropped,
        )

    def _parse_text_edits(self, change: dict[str, Any]) -> DocumentTextEdit:
        if set(change) != {"textDocument", "edits"}:
            raise self._invalid("expected a TextDocumentEdit")
        doc = change["textDocument"]
        if not isinstance(doc, dict) or set(doc) != {"uri", "version"}:
            raise self._invalid("textDocument requires uri and version")
        uri = self._non_blank(doc["uri"], "textDocument.uri")
        version = doc["version"]
        if version is not None and (type(version) is not int or not -(2**31) <= version < 2**31):
            raise self._invalid("version must be a signed 32-bit integer or null")
        edits = change["edits"]
        if not isinstance(edits, list) or not edits:
            raise self._invalid("edits must be a non-empty list")
        decoded: list[ls_types.TextEdit] = []
        for edit in edits:
            if not isinstance(edit, dict) or set(edit) != {"range", "newText"} or not isinstance(edit["newText"], str):
                raise self._invalid("expected a TextEdit with range and newText")
            validate_lsp_range(edit["range"], self._METHOD, "documentChanges.edits", exact_keys=True)
            decoded.append(cast(ls_types.TextEdit, dict(edit)))
        return DocumentTextEdit(uri=uri, version=cast(int | None, version), edits=tuple(decoded))
