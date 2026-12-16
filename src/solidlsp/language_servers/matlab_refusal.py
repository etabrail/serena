"""Decode MATLAB mutation decisions and admit the evidence a project can display."""

# SPDX-License-Identifier: MIT

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, cast, get_args

from solidlsp.language_servers.matlab_diagnostics import MatlabCandidateDiagnostics, MatlabFileDiagnostics
from solidlsp.language_servers.matlab_mutation_policy import MatlabMutationPolicy
from solidlsp.language_servers.matlab_sources import MatlabSourceTable
from solidlsp.ls import (
    BlockingReference,
    MutationCandidate,
    MutationDecision,
    ReferenceScan,
    RenameCollision,
    RenameRefusal,
    SafeDeleteRefusal,
)
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.navigation import DroppedLocationReason, NavigationPosition, NavigationRange

if TYPE_CHECKING:
    from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer


@dataclass(frozen=True, kw_only=True)
class _Collision:
    """A validated conflict before admission of either location."""

    uri: str
    kind: str
    range: NavigationRange | None
    related_uri: str | None
    expression: str | None


@dataclass(frozen=True, kw_only=True)
class _Blocker:
    uri: str
    range: NavigationRange


class MatlabMutationRefusal:
    """Keep the server decision independent of the evidence retained for display."""

    _FIELDS = frozenset({"outcome", "code", "reasonCode", "scan", "failedFiles", "skippedFiles", "unresolvedCandidates"})
    _REASONS = {
        "matlab_unavailable": "MATLAB is unavailable.",
        "indexing_disabled": "MATLAB workspace indexing (index_workspace) is disabled.",
        "edit_unsupported": "The client cannot apply the required workspace operations.",
        "release_unavailable": "MATLAB release information is unavailable for import resolution.",
        "indexing_failed": "Workspace indexing failed.",
        "indexing_timeout": "Workspace indexing timed out.",
        "workspace_incomplete": "Workspace indexing is incomplete.",
        "global_variable": "MATLAB global variables can be shared across files.",
        "unsupported_target": "MATLAB cannot perform this operation on the selected target.",
        "references_incomplete": "Reference scan was partial.",
        "rename_collision": "The proposed name conflicts with existing code.",
        "same_name": "The proposed name is identical to the current name.",
        "invalid_identifier": "The proposed name is not a valid MATLAB identifier.",
        "name_too_long": "The proposed name exceeds MATLAB namelengthmax.",
        "reserved_keyword": "The proposed name is a reserved MATLAB keyword.",
        "context_keyword": "The proposed name is a context-sensitive MATLAB keyword.",
        "unsupported_layout": "The file or declaration layout prevents a safe edit.",
        "no_occurrences": "No editable occurrences were found.",
        "edit_unverified": "MATLAB could not verify the proposed text edits.",
        "validation_incomplete": "MATLAB could not verify that the new name is safe.",
        "variable_delete": "Safe delete does not support variables.",
        "blocking_references": "Active references remain.",
        "local_helpers": "Deleting this file would also remove local helper functions.",
        "symbolic_link": "The operation would affect a symbolic link.",
        "workspace_root_conflict": "The operation would move or delete a workspace root.",
        "plan_unverified": "MATLAB could not verify all files required by the edit.",
        "abstract_member": "The selected member is abstract.",
        "abstract_superclass_contract": "The member implements an abstract superclass contract.",
        "class_based_unit_test_class": "The class participates in a MATLAB unit test.",
        "class_based_unit_test_method": "The method participates in a MATLAB unit test.",
        "class_based_unit_test_property": "The property participates in a MATLAB unit test.",
        "class_has_subclasses": "The class has subclasses.",
        "constructor_only_delete": "A constructor cannot be deleted separately from its class.",
        "external_base_method": "The name conflicts with an external base-class method.",
        "external_base_property": "The name conflicts with an external base-class property.",
        "function_based_unit_test": "The function participates in a function-based test.",
        "function_based_unit_test_hook": "The function is a test hook.",
        "hierarchy_cycle": "The class hierarchy contains a cycle.",
        "matlab_special_method": "MATLAB uses this method name as an implicit contract.",
        "missing_class_hierarchy": "The class hierarchy is unavailable.",
        "missing_external_metadata": "External class metadata is unavailable.",
        "missing_workspace_class_node": "The selected class is missing from the workspace hierarchy.",
        "multiple_inheritance_collision": "The name conflicts with a member inherited through multiple inheritance.",
        "overridden_in_subclass": "A subclass overrides this method.",
        "overrides_superclass_method": "This method overrides a superclass method.",
        "property_accessor": "Change the property together with its accessors.",
        "subclass_member_collision": "The proposed name conflicts with a subclass member.",
        "superclass_member_collision": "The proposed name conflicts with a superclass member.",
        "unknown_hierarchy_legality": "MATLAB could not verify the class hierarchy.",
        "unknown_method_attributes": "MATLAB could not verify the method attributes.",
        "unknown_override_legality": "MATLAB could not verify the override rules.",
        "unknown_property_attributes": "MATLAB could not verify the property attributes.",
        "unknown_superclass_method_attributes": "MATLAB could not verify the superclass method attributes.",
        "unknown_superclass_property_attributes": "MATLAB could not verify the superclass property attributes.",
        "unknown_test_method_attribute": "MATLAB could not verify the test method attributes.",
        "unknown_test_property_attribute": "MATLAB could not verify the test property attributes.",
        "unresolved_function_test_dispatch": "MATLAB could not resolve function-based test dispatch.",
        "unresolved_superclass": "MATLAB could not resolve a superclass.",
    }
    _CAUSES = {
        "conditional_import": "A conditional or loop-scoped import prevents verification.",
        "dynamic_dispatch": "MATLAB could not verify a dynamic call.",
        "inheritance": "MATLAB could not verify an inherited reference.",
        "unverified_reference": "MATLAB could not verify the reference.",
        "ambiguous_reference": "The reference is ambiguous.",
        "script_execution": "MATLAB could not verify the script target.",
    }
    _COLLISIONS = {
        "accessor_collision": "The name conflicts with a property accessor.",
        "builtin_shadowing": "The name conflicts with a MATLAB built-in.",
        "class_member_collision": "The name conflicts with a class member.",
        "constructor_name_collision": "The name conflicts with the constructor.",
        "destination_exists": "The destination already exists.",
        "filesystem_shadowing": "The destination conflicts with an existing file or folder.",
        "import_collision": "An explicit import uses this name.",
        "local_function_collision": "A local function uses this name.",
        "local_scope_collision": "A local variable or parameter uses this name.",
        "namespace_or_path_shadowing": "The destination conflicts with a namespace or MATLAB path entry.",
        "namespace_precedence_shadowing": "A namespace member takes precedence.",
        "nested_function_collision": "A nested function uses this name.",
        "path_shadowing": "The destination conflicts with a symbol on the MATLAB path.",
        "pre_r2026a_class_precedence": "A class folder takes precedence in this MATLAB release.",
        "primary_function_collision": "The name conflicts with the primary function.",
        "shadows_bare_reference": "The rename would change an existing unqualified reference.",
        "simulink_model_shadowing": "The name conflicts with a Simulink model.",
        "step1_variable_capture": "A variable would take precedence.",
        "step10_builtin_capture": "A MATLAB built-in would take precedence.",
        "step10_path_capture": "A MATLAB path entry would take precedence.",
        "step2_exact_import_capture": "An explicit import would take precedence.",
        "step2_exact_import_conflict": "The new import conflicts with an existing import.",
        "step2_exact_import_nested_fn_conflict": "The new import conflicts with a nested function.",
        "step2_exact_import_variable_conflict": "The new import conflicts with a variable.",
        "step2_import_hijack": "The import would change an existing unqualified reference.",
        "step3_nested_function_capture": "A nested function would take precedence.",
        "step4_local_function_capture": "A local function would take precedence.",
        "step5_wildcard_import_capture": "A wildcard import would take precedence.",
        "step5_wildcard_reverse_capture": "A wildcard import would change an existing reference.",
        "step6_private_function_capture": "A private function would take precedence.",
        "step7_object_function_capture": "The rename could change method dispatch.",
        "step8_simulink_model_capture": "A Simulink model would take precedence.",
        "step9_current_folder_capture": "A file in the current folder would take precedence.",
        "string_dispatch_reference": "Literal string-dispatch reference",
        "run_script_reference": "Script execution by path",
    }

    def __init__(self, ls: MatlabLanguageServer, method: str) -> None:
        self._ls = ls
        self._method = method
        self._policy = MatlabMutationPolicy(ls)

    @classmethod
    def indexing_disabled(cls, operation: Literal["rename", "safeDelete"]) -> RenameRefusal | SafeDeleteRefusal:
        """Report the local indexing decision without issuing a request."""
        refusal = RenameRefusal if operation == "rename" else SafeDeleteRefusal
        return refusal(code="unsupported", reason_code="indexing_disabled", reason=cls._REASONS["indexing_disabled"], scan="not_run")

    def _invalid(self, detail: str) -> SolidLSPException:
        return SolidLSPException(f"Invalid {self._method} response: {detail}")

    def _uri(self, raw: object, seen: set[str] | None = None) -> str:
        if not isinstance(raw, str):
            raise self._invalid("expected a file URI")
        try:
            key = MatlabSourceTable.checked_file_key(raw)
        except (ValueError, OSError) as exc:
            raise self._invalid("invalid file URI") from exc
        if seen is not None:
            if key in seen:
                raise self._invalid("duplicate file diagnostic")
            seen.add(key)
        return raw

    def _files(self, raw: object, seen: set[str]) -> list[str]:
        if not isinstance(raw, list):
            raise self._invalid("expected a list of file diagnostics")
        return [self._uri(uri, seen) for uri in raw]

    def _range(self, raw: object, context: str) -> NavigationRange:
        value = self._ls._MatlabWireValidators._validate_lsp_range(raw, context, rpc_name=self._method, exact_keys=True)
        return NavigationRange(start=NavigationPosition(**value["start"]), end=NavigationPosition(**value["end"]))

    def _records(self, raw: object, name: str) -> Iterator[dict[str, object]]:
        if not isinstance(raw, list):
            raise self._invalid(f"{name} must be a list")
        for item in raw:
            if not isinstance(item, dict):
                raise self._invalid(f"{name} must contain objects")
            yield cast(dict[str, object], item)

    def _expression(self, value: object) -> str:
        if not isinstance(value, str) or not value.strip():
            raise self._invalid("expected a nonblank expression")
        return value

    def _candidates(self, raw: object) -> Iterator[MutationCandidate]:
        for item in self._records(raw, "unresolvedCandidates"):
            if item.keys() != {"uri", "range", "expression", "cause"}:
                raise self._invalid("malformed unresolved candidate")
            cause = item["cause"]
            if not isinstance(cause, str) or cause not in self._CAUSES:
                raise self._invalid("unknown candidate cause")
            yield MutationCandidate(
                uri=self._uri(item["uri"]),
                range=self._range(item["range"], "unresolvedCandidates"),
                expression=self._expression(item["expression"]),
                cause=cause,
                reason=self._CAUSES[cause],
            )

    def _blockers(self, raw: object) -> Iterator[_Blocker]:
        for item in self._records(raw, "blockingReferences"):
            if item.keys() != {"uri", "range"}:
                raise self._invalid("malformed blocking reference")
            yield _Blocker(uri=self._uri(item["uri"]), range=self._range(item["range"], "blockingReferences"))

    def _collisions(self, raw: object) -> Iterator[_Collision]:
        for item in self._records(raw, "collisions"):
            kind = item.get("kind")
            if not isinstance(kind, str) or kind not in self._COLLISIONS:
                raise self._invalid("unknown collision kind")
            literal = kind in ("string_dispatch_reference", "run_script_reference")
            required = {"uri", "kind", "range", "expression"} if literal else {"uri", "kind"}
            if not required <= item.keys() <= required | {"range", "relatedUri"}:
                raise self._invalid("malformed collision")
            yield _Collision(
                uri=self._uri(item["uri"]),
                kind=kind,
                range=self._range(item["range"], "collisions") if "range" in item else None,
                related_uri=self._uri(item["relatedUri"]) if "relatedUri" in item else None,
                expression=self._expression(item["expression"]) if literal else None,
            )

    def decode(self, payload: dict[str, object], operation: Literal["rename", "safeDelete"]) -> RenameRefusal | SafeDeleteRefusal:
        """Validate the entire response before applying project filters or example limits."""
        evidence = "collisions" if operation == "rename" else "blockingReferences"
        if payload.keys() != self._FIELDS | {evidence}:
            raise self._invalid(f"incorrect fields for {operation} refusal")
        code, reason, scan = payload["code"], payload["reasonCode"], payload["scan"]
        if code not in get_args(MutationDecision):
            raise self._invalid("unknown refusal decision")
        if not isinstance(reason, str) or reason not in self._REASONS:
            raise self._invalid("unknown refusal reason")
        if scan not in get_args(ReferenceScan):
            raise self._invalid("unknown scan state")

        code = cast(MutationDecision, code)
        scan = cast(ReferenceScan, scan)

        # validate each file identity before excluding any record
        seen: set[str] = set()
        failed = self._files(payload["failedFiles"], seen)
        skipped = self._files(payload["skippedFiles"], seen)
        unresolved = tuple(self._candidates(payload["unresolvedCandidates"]))
        conflicts = tuple(self._collisions(payload[evidence])) if operation == "rename" else tuple(self._blockers(payload[evidence]))
        if scan == "not_run" and (unresolved or conflicts):
            raise self._invalid("an unstarted scan cannot supply findings")
        if scan == "complete" and (failed or skipped or unresolved):
            raise self._invalid("a complete scan cannot have unresolved or missing files")
        if reason == "references_incomplete" and scan != "partial":
            raise self._invalid("incomplete references require a partial scan")
        if (reason == "blocking_references" and operation != "safeDelete") or (reason == "rename_collision" and operation != "rename"):
            raise self._invalid("conflict does not apply to this operation")

        # count an excluded conflict once even when it names two files
        files = MatlabFileDiagnostics.admit(self._ls, failed, skipped)
        candidates = MatlabCandidateDiagnostics.admit(self._ls, unresolved)
        dropped: list[DroppedLocationReason] = []
        blockers: list[BlockingReference] = []
        collisions: list[RenameCollision] = []
        for conflict in conflicts:
            path, rejection = self._policy.diagnostic_path(conflict.uri, require_exists=True)
            if rejection is not None or path is None:
                dropped.append(rejection or "invalid_item")
                continue
            if isinstance(conflict, _Blocker):
                blockers.append(BlockingReference(relative_path=path, range=conflict.range))
                continue
            related = None
            if conflict.related_uri is not None:
                related, rejection = self._policy.diagnostic_path(conflict.related_uri, require_exists=True)
                if rejection is not None or related is None:
                    dropped.append(rejection or "invalid_item")
                    continue
            collisions.append(
                RenameCollision(
                    relative_path=path,
                    kind=conflict.kind,
                    message=self._COLLISIONS[conflict.kind],
                    range=conflict.range,
                    related_path=related,
                    expression=conflict.expression,
                )
            )

        # preserve the server's decision independently of admitted counts
        if operation == "rename":
            return RenameRefusal(
                code=code,
                reason_code=reason,
                reason=self._REASONS[reason],
                scan=scan,
                failed_files=files.failed_files,
                skipped_files=files.skipped_files,
                unresolved_candidates=candidates.admitted,
                dropped_diagnostics=files.dropped + candidates.dropped,
                dropped_conflicts=tuple(dropped),
                collisions=tuple(collisions),
            )
        return SafeDeleteRefusal(
            code=code,
            reason_code=reason,
            reason=self._REASONS[reason],
            scan=scan,
            failed_files=files.failed_files,
            skipped_files=files.skipped_files,
            unresolved_candidates=candidates.admitted,
            dropped_diagnostics=files.dropped + candidates.dropped,
            dropped_conflicts=tuple(dropped),
            blocking_references=tuple(blockers),
        )
