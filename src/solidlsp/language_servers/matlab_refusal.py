"""Decode MATLAB mutation decisions and admit the evidence a project can display."""

# SPDX-License-Identifier: MIT

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, cast, get_args

from solidlsp.language_servers.matlab_diagnostics import (
    MatlabCandidateDiagnostics,
    MatlabEvidencePath,
    MatlabEvidencePaths,
    MatlabFileDiagnostics,
)
from solidlsp.language_servers.matlab_navigation_files import parse_range
from solidlsp.language_servers.matlab_sources import MatlabSourceTable
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.mutations import (
    BlockingSite,
    MutationDecision,
    ReferenceScan,
    RenameBindingConflict,
    RenameBindingKind,
    RenameDestinationConflict,
    RenameDestinationConflictCause,
    RenameRefusal,
    RenameResourceConflict,
    RenameResourceConflictCause,
    RenameSiteConflict,
    RenameSiteConflictCause,
    SafeDeleteRefusal,
)
from solidlsp.navigation import NON_DECLARATION_REFERENCE_ROLES, DroppedLocationReason, NavigationRange, ReferenceRole

if TYPE_CHECKING:
    from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer


@dataclass(frozen=True, kw_only=True)
class _SiteConflict:
    """A validated caller-site conflict before admission of its location."""

    uri: str
    cause: RenameSiteConflictCause
    range: NavigationRange
    related_uri: str | None


@dataclass(frozen=True, kw_only=True)
class _DestinationConflict:
    """A validated destination conflict before admission of its location."""

    uri: str
    cause: RenameDestinationConflictCause
    related_uri: str | None


@dataclass(frozen=True, kw_only=True)
class _ResourceConflict:
    """A validated resource conflict before admission of its location."""

    uri: str
    causes: tuple[RenameResourceConflictCause, ...]


@dataclass(frozen=True, kw_only=True)
class _BindingConflict:
    """A validated source binding conflict before admission of its location."""

    uri: str
    binding_kind: RenameBindingKind
    range: NavigationRange


@dataclass(frozen=True, kw_only=True)
class _Blocker:
    uri: str
    range: NavigationRange
    role: ReferenceRole
    expression: str | None


class MatlabMutationRefusal:
    """Keep the server decision independent of the evidence retained for display."""

    _FIELDS = frozenset({"outcome", "code", "reasonCode", "scan", "failedFiles", "skippedFiles", "unresolvedCandidates"})
    _REASONS = {
        "matlab_unavailable": "MATLAB is unavailable.",
        "indexing_disabled": "MATLAB workspace indexing (index_workspace) is disabled.",
        "edit_unsupported": "The client cannot apply the required workspace operations.",
        "release_unavailable": "The MATLAB release is unknown or older than R2026a, so import resolution cannot be verified.",
        "indexing_failed": "Workspace indexing failed.",
        "indexing_timeout": "Workspace indexing timed out.",
        "workspace_incomplete": "Workspace indexing is incomplete.",
        "global_variable": "MATLAB global variables can be shared across files.",
        "unsupported_target": "MATLAB cannot perform this operation on the selected target.",
        "references_incomplete": "Reference scan was partial.",
        "blocking_references": "Active references remain.",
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
        "external_restricts_subclassing": "An external superclass restricts subclassing.",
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
    _SITE_EXPLANATIONS: dict[RenameSiteConflictCause, str] = {
        "pre_r2026a_class_precedence": "A class folder takes precedence in this MATLAB release.",
        "shadows_bare_reference": "The rename would change an existing unqualified reference.",
        "step1_variable_capture": "A variable would take precedence.",
        "step2_exact_import_capture": "An explicit import would take precedence.",
        "step2_import_hijack": "The import would change an existing unqualified reference.",
        "step3_nested_function_capture": "A nested function would take precedence.",
        "step4_local_function_capture": "A local function would take precedence.",
        "step5_wildcard_import_capture": "A wildcard import would take precedence.",
        "step5_wildcard_reverse_capture": "A wildcard import would change an existing reference.",
        "step6_private_function_capture": "A private function would take precedence.",
        "step7_object_function_capture": "The rename could change method dispatch.",
        "step8_simulink_model_capture": "A Simulink model would take precedence.",
        "step9_current_folder_capture": "A file in the current folder would take precedence.",
        "step10_builtin_capture": "A MATLAB built-in would take precedence.",
        "step10_path_capture": "A MATLAB path entry would take precedence.",
    }
    _DESTINATION_EXPLANATIONS: dict[RenameDestinationConflictCause, str] = {
        "builtin_shadowing": "The name conflicts with a MATLAB built-in.",
        "namespace_or_path_shadowing": "The destination conflicts with a namespace or MATLAB path entry.",
        "namespace_precedence_shadowing": "A namespace member takes precedence.",
        "path_shadowing": "The destination conflicts with a symbol on the MATLAB path.",
        "pre_r2026a_class_precedence": "A class folder takes precedence in this MATLAB release.",
        "simulink_model_shadowing": "The name conflicts with a Simulink model.",
    }
    _RESOURCE_EXPLANATIONS: dict[tuple[RenameResourceConflictCause, ...], str] = {
        ("destination_exists",): "The destination already exists.",
        ("filesystem_shadowing",): "The destination conflicts with an existing file or folder.",
        ("destination_exists", "filesystem_shadowing"): "The destination exists and shadows the proposed name.",
    }
    _BINDING_EXPLANATIONS: dict[RenameBindingKind, str] = {
        "variable": "A variable or parameter uses this name.",
        "explicit_import": "An explicit import uses this name.",
        "primary_function": "The name conflicts with the primary function.",
        "local_function": "A local function uses this name.",
        "nested_function": "A nested function uses this name.",
        "class_name": "The name conflicts with the class name.",
        "method": "A method uses this name.",
        "property": "A property uses this name.",
        "event": "An event uses this name.",
        "enumeration_member": "An enumeration member uses this name.",
    }
    _BLOCKING_REFERENCE_REASONS = {
        "rename": "Some references cannot be updated automatically.",
        "safeDelete": "Active references remain.",
    }
    _PACKAGED_CODE_SUFFIXES = (".mlapp", ".mlx")
    _PACKAGED_CODE_ADVICE = (
        "Uses in apps (.mlapp) and live scripts (.mlx) must be changed in MATLAB; "
        "their positions count the lines of code and leave out formatted text."
    )

    def __init__(self, ls: MatlabLanguageServer, method: str) -> None:
        self._ls = ls
        self._method = method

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
        return parse_range(raw, self._method, context)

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

    def _blockers(self, raw: object) -> Iterator[_Blocker]:
        for item in self._records(raw, "blockingSites"):
            role = item.get("role")
            if not isinstance(role, str) or role not in NON_DECLARATION_REFERENCE_ROLES:
                raise self._invalid("malformed blocking site role")
            cast_role = cast(ReferenceRole, role)
            has_expression = cast_role in ("string_dispatch", "run_script")
            expected_keys = {"uri", "range", "role", "expression"} if has_expression else {"uri", "range", "role"}
            if item.keys() != expected_keys:
                raise self._invalid("malformed blocking site")
            yield _Blocker(
                uri=self._uri(item["uri"]),
                range=self._range(item["range"], "blockingSites"),
                role=cast_role,
                expression=self._expression(item["expression"]) if has_expression else None,
            )

    def _collisions(self, raw: object) -> Iterator[_SiteConflict | _DestinationConflict | _ResourceConflict | _BindingConflict]:
        for item in self._records(raw, "collisions"):
            kind = item.get("kind")
            if kind == "resource_conflict":
                if item.keys() != {"kind", "uri", "causes"}:
                    raise self._invalid("malformed resource conflict")
                raw_causes = item["causes"]
                if not isinstance(raw_causes, list) or any(not isinstance(cause, str) for cause in raw_causes):
                    raise self._invalid("malformed resource conflict causes")
                causes = cast(tuple[RenameResourceConflictCause, ...], tuple(raw_causes))
                if causes not in self._RESOURCE_EXPLANATIONS:
                    raise self._invalid("malformed resource conflict causes")
                yield _ResourceConflict(uri=self._uri(item["uri"]), causes=causes)
                continue
            if kind == "binding_conflict":
                if item.keys() != {"kind", "bindingKind", "uri", "range"}:
                    raise self._invalid("malformed binding conflict")
                binding_kind = item["bindingKind"]
                if not isinstance(binding_kind, str) or binding_kind not in self._BINDING_EXPLANATIONS:
                    raise self._invalid("malformed binding conflict kind")
                yield _BindingConflict(
                    uri=self._uri(item["uri"]),
                    binding_kind=cast(RenameBindingKind, binding_kind),
                    range=self._range(item["range"], "collisions"),
                )
                continue
            if kind == "site_conflict":
                required = {"kind", "uri", "range", "cause"}
                if not required <= item.keys() <= required | {"relatedUri"}:
                    raise self._invalid("malformed site conflict")
                cause = item["cause"]
                if not isinstance(cause, str) or cause not in self._SITE_EXPLANATIONS:
                    raise self._invalid("unknown site conflict cause")
                yield _SiteConflict(
                    uri=self._uri(item["uri"]),
                    cause=cast(RenameSiteConflictCause, cause),
                    range=self._range(item["range"], "collisions"),
                    related_uri=self._uri(item["relatedUri"]) if "relatedUri" in item else None,
                )
                continue
            if kind == "destination_conflict":
                required = {"kind", "uri", "cause"}
                if not required <= item.keys() <= required | {"relatedUri"}:
                    raise self._invalid("malformed destination conflict")
                cause = item["cause"]
                if not isinstance(cause, str) or cause not in self._DESTINATION_EXPLANATIONS:
                    raise self._invalid("unknown destination conflict cause")
                yield _DestinationConflict(
                    uri=self._uri(item["uri"]),
                    cause=cast(RenameDestinationConflictCause, cause),
                    related_uri=self._uri(item["relatedUri"]) if "relatedUri" in item else None,
                )
                continue
            raise self._invalid("unknown collision kind")

    def decode(self, payload: dict[str, object], operation: Literal["rename", "safeDelete"]) -> RenameRefusal | SafeDeleteRefusal:
        """Validate the entire response before applying project filters or example limits."""
        expected = self._FIELDS | {"blockingSites", "collisions"} if operation == "rename" else self._FIELDS | {"blockingSites"}
        if payload.keys() != expected:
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
        unresolved = MatlabCandidateDiagnostics.parse(payload["unresolvedCandidates"], self._method)
        sites = tuple(self._blockers(payload["blockingSites"]))
        conflicts = tuple(self._collisions(payload["collisions"])) if operation == "rename" else ()
        if scan == "not_run" and (unresolved or sites or conflicts):
            raise self._invalid("an unstarted scan cannot supply findings")
        if scan == "complete" and (failed or skipped or unresolved):
            raise self._invalid("a complete scan cannot have unresolved or missing files")
        if reason == "references_incomplete" and scan != "partial":
            raise self._invalid("incomplete references require a partial scan")
        if reason == "rename_collision" and operation != "rename":
            raise self._invalid("conflict does not apply to this operation")

        # count an excluded collision once even when it names two files
        paths = MatlabEvidencePaths(self._ls, ignore_unsupported_files=False)
        files = MatlabFileDiagnostics.admit(self._ls, failed, skipped)
        candidates = MatlabCandidateDiagnostics.admit(paths=paths, candidates=unresolved)
        dropped_sites: list[DroppedLocationReason] = []
        dropped_collisions: list[DroppedLocationReason] = []
        blockers: list[BlockingSite] = []
        collisions: list[RenameSiteConflict | RenameDestinationConflict | RenameResourceConflict | RenameBindingConflict] = []
        for site in sites:
            decision = paths.resolve(site.uri)
            if not isinstance(decision, MatlabEvidencePath):
                dropped_sites.append(decision)
                continue
            blockers.append(
                BlockingSite(relative_path=decision.relative_path, range=site.range, role=site.role, expression=site.expression)
            )

        for conflict in conflicts:
            decision = paths.resolve(conflict.uri)
            if not isinstance(decision, MatlabEvidencePath):
                dropped_collisions.append(decision)
                continue
            path = decision.relative_path
            if isinstance(conflict, _ResourceConflict):
                collisions.append(
                    RenameResourceConflict(
                        relative_path=path,
                        causes=conflict.causes,
                        message=self._RESOURCE_EXPLANATIONS[conflict.causes],
                    )
                )
                continue
            if isinstance(conflict, _BindingConflict):
                collisions.append(
                    RenameBindingConflict(
                        relative_path=path,
                        binding_kind=conflict.binding_kind,
                        range=conflict.range,
                        message=self._BINDING_EXPLANATIONS[conflict.binding_kind],
                    )
                )
                continue
            related = None
            if conflict.related_uri is not None:
                related_decision = paths.resolve(conflict.related_uri)
                if not isinstance(related_decision, MatlabEvidencePath):
                    dropped_collisions.append(related_decision)
                    continue
                related = related_decision.relative_path
            if isinstance(conflict, _SiteConflict):
                collisions.append(
                    RenameSiteConflict(
                        relative_path=path,
                        cause=conflict.cause,
                        range=conflict.range,
                        message=self._SITE_EXPLANATIONS[conflict.cause],
                        related_path=related,
                    )
                )
            else:
                collisions.append(
                    RenameDestinationConflict(
                        relative_path=path,
                        cause=conflict.cause,
                        message=self._DESTINATION_EXPLANATIONS[conflict.cause],
                        related_path=related,
                    )
                )

        # preserve the server's decision independently of admitted counts
        reason_text = self._BLOCKING_REFERENCE_REASONS[operation] if reason == "blocking_references" else self._REASONS[reason]
        if any(blocker.relative_path.lower().endswith(self._PACKAGED_CODE_SUFFIXES) for blocker in blockers):
            reason_text += f" {self._PACKAGED_CODE_ADVICE}"
        if operation == "rename":
            return RenameRefusal(
                code=code,
                reason_code=reason,
                reason=reason_text,
                scan=scan,
                failed_files=files.failed_files,
                skipped_files=files.skipped_files,
                unresolved_candidates=candidates.admitted,
                blocking_sites=tuple(blockers),
                dropped_diagnostics=files.dropped + candidates.dropped,
                dropped_sites=tuple(dropped_sites),
                collisions=tuple(collisions),
                dropped_collisions=tuple(dropped_collisions),
            )
        return SafeDeleteRefusal(
            code=code,
            reason_code=reason,
            reason=reason_text,
            scan=scan,
            failed_files=files.failed_files,
            skipped_files=files.skipped_files,
            unresolved_candidates=candidates.admitted,
            blocking_sites=tuple(blockers),
            dropped_diagnostics=files.dropped + candidates.dropped,
            dropped_sites=tuple(dropped_sites),
        )
