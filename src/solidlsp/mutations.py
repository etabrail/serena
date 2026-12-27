"""Workspace edit operations, source-bound mutation plans and their outcomes."""

# SPDX-License-Identifier: MIT

import dataclasses
from abc import ABC, abstractmethod
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any, Literal, Union, cast, get_args

from solidlsp import ls_types
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.navigation import (
    NON_DECLARATION_REFERENCE_ROLES,
    BoundSymbolTarget,
    DroppedLocationReason,
    DroppedNavigationDiagnostic,
    NavigationRange,
    NavigationUnresolvedCandidate,
    ReferenceRole,
)


class WorkspaceEditRollbackError(SolidLSPException):
    """Raised when rollback after a failed transactional workspace edit encounters one or more errors."""

    def __init__(self, original_error: Exception, rollback_errors: list[Exception]) -> None:
        self.original_error = original_error
        self.rollback_errors = rollback_errors
        details = "; ".join(f"{type(e).__name__}: {e}" for e in rollback_errors)
        super().__init__(f"Workspace edit failed ({type(original_error).__name__}: {original_error}) and rollback also failed: {details}")


class CommittedSyncFailedError(SolidLSPException):
    """Raised when disk mutations have already committed, but post-commit LS synchronization failed."""

    def __init__(self, executed_operations: list[str], failed_uris: list[str], reason: str) -> None:
        self.executed_operations = executed_operations
        self.failed_uris = failed_uris
        self.reason = reason
        super().__init__(
            f"Workspace edit committed to disk ({len(executed_operations)} operation(s)), "
            f"but post-commit language server synchronization failed: {reason}"
        )


@dataclass(frozen=True)
class MutationResourceInventory:
    """The server-owned inventory of files and directories bound into a mutation plan."""

    files: tuple[tuple[str, str], ...] = ()
    directories: tuple[str, ...] = ()

    @property
    def file_hashes(self) -> dict[str, str]:
        """The inventoried file URI mapped to its expected raw-byte SHA-256."""
        return dict(self.files)


@dataclass(frozen=True)
class MutationPlanToken:
    """Opaque server-issued mutation plan binding for freshness sealing."""

    plan_id: str
    edit_digest: str
    resources: MutationResourceInventory = dataclasses.field(default_factory=MutationResourceInventory)


@dataclass(frozen=True)
class DocumentTextEdit:
    """Ordered text replacements applied to one bound document revision."""

    uri: str
    version: int | None
    edits: tuple[ls_types.TextEdit, ...]


@dataclass(frozen=True)
class ResourceRename:
    """A file or folder move from one canonical URI to another."""

    old_uri: str
    new_uri: str
    overwrite: bool = False
    ignore_if_exists: bool = False


@dataclass(frozen=True)
class ResourceDelete:
    """Removal of one file or folder."""

    uri: str
    recursive: bool = False
    ignore_if_not_exists: bool = False


@dataclass(frozen=True)
class ResourceCreate:
    """Creation of one new file."""

    uri: str
    overwrite: bool = False
    ignore_if_exists: bool = False


MutationOperation = Union[DocumentTextEdit, ResourceRename, ResourceDelete, ResourceCreate]


@dataclass(frozen=True)
class WorkspaceEditPlan:
    """An ordered workspace edit for transactional application."""

    workspace_edit: ls_types.WorkspaceEdit
    expected_file_hashes: tuple[tuple[str, str], ...] | None = dataclasses.field(default=None, kw_only=True)

    def iter_operations(self) -> Iterator[MutationOperation]:
        """Decode operations in LSP order. A documentChanges array takes precedence over changes."""
        if "documentChanges" in self.workspace_edit and self.workspace_edit["documentChanges"] is not None:
            for change in self.workspace_edit["documentChanges"]:
                if not isinstance(change, dict):
                    raise ValueError(f"Invalid documentChange entry: {change!r}")
                has_text_doc_fields = "textDocument" in change or "edits" in change
                has_resource_fields = "kind" in change or "oldUri" in change or "newUri" in change or "uri" in change or "options" in change
                if has_text_doc_fields and has_resource_fields:
                    raise ValueError(f"Invalid documentChange entry mixing TextDocumentEdit and resource-operation fields: {change!r}")
                if "textDocument" in change and "edits" in change:
                    if change["edits"]:
                        document = change["textDocument"]
                        yield DocumentTextEdit(uri=document["uri"], version=document.get("version"), edits=tuple(change["edits"]))
                elif "kind" in change:
                    kind = change["kind"]
                    options = change.get("options")
                    if kind == "delete":
                        yield ResourceDelete(
                            uri=change["uri"],
                            recursive=self._parse_strict_bool_option(options, "recursive"),
                            ignore_if_not_exists=self._parse_strict_bool_option(options, "ignoreIfNotExists"),
                        )
                    elif kind == "rename":
                        yield ResourceRename(
                            old_uri=change["oldUri"],
                            new_uri=change["newUri"],
                            overwrite=self._parse_strict_bool_option(options, "overwrite"),
                            ignore_if_exists=self._parse_strict_bool_option(options, "ignoreIfExists"),
                        )
                    elif kind == "create":
                        yield ResourceCreate(
                            uri=change["uri"],
                            overwrite=self._parse_strict_bool_option(options, "overwrite"),
                            ignore_if_exists=self._parse_strict_bool_option(options, "ignoreIfExists"),
                        )
                    else:
                        raise ValueError(f"Unhandled document change kind: {change}; Please report to Serena developers.")
                else:
                    raise ValueError(f"Unhandled document change format: {change}; Please report to Serena developers.")
        elif "changes" in self.workspace_edit and self.workspace_edit["changes"] is not None:
            for uri, edits in self.workspace_edit["changes"].items():
                if edits:
                    yield DocumentTextEdit(uri=uri, version=None, edits=tuple(edits))

    @staticmethod
    def _parse_strict_bool_option(options: object, key: str) -> bool:
        if options is None:
            return False
        if not isinstance(options, dict):
            raise ValueError(f"WorkspaceEdit resource operation 'options' must be an object, got {type(options).__name__}")
        options_dict = cast(dict[str, Any], options)
        if key not in options_dict:
            return False
        value = options_dict[key]
        if type(value) is not bool:
            raise ValueError(f"WorkspaceEdit option '{key}' must be a boolean, got {value!r}")
        return value


@dataclass(frozen=True)
class MutationPlan(WorkspaceEditPlan):
    """
    A server-issued workspace edit with a mandatory freshness token and one immutable decoding.

    The unresolved candidates are places which the edit leaves unchanged and which need a check by the user,
    because the server could not verify them.
    """

    plan_token: MutationPlanToken
    operations: tuple[MutationOperation, ...] = ()
    summary: str | None = None
    unresolved_candidates: tuple[NavigationUnresolvedCandidate, ...] = ()
    dropped_diagnostics: tuple[DroppedNavigationDiagnostic, ...] = ()

    def iter_operations(self) -> Iterator[MutationOperation]:
        """Use the operation sequence admitted with this plan."""
        return iter(self.operations)


MutationDecision = Literal["partial", "unsupported", "rejected"]
ReferenceScan = Literal["not_run", "partial", "complete"]


@dataclass(frozen=True, kw_only=True)
class BlockingSite:
    """A confirmed non-declaration reference site admitted by the project."""

    relative_path: str
    range: NavigationRange
    role: ReferenceRole
    expression: str | None = None

    def __post_init__(self) -> None:
        if self.role not in NON_DECLARATION_REFERENCE_ROLES:
            raise ValueError(f"Blocking sites require a non-declaration role, got {self.role!r}.")
        requires_expression = self.role in ("string_dispatch", "run_script")
        if requires_expression:
            if not isinstance(self.expression, str) or not self.expression.strip():
                raise ValueError(f"Blocking site role {self.role!r} requires a non-blank expression.")
        elif self.expression is not None:
            raise ValueError(f"Blocking site role {self.role!r} forbids an expression.")


@dataclass(frozen=True, kw_only=True)
class MutationRefusal:
    """The decision and evidence for an operation that cannot proceed."""

    code: MutationDecision
    reason_code: str
    reason: str
    scan: ReferenceScan
    failed_files: tuple[str, ...] = ()
    skipped_files: tuple[str, ...] = ()
    unresolved_candidates: tuple[NavigationUnresolvedCandidate, ...] = ()
    blocking_sites: tuple[BlockingSite, ...] = ()
    dropped_diagnostics: tuple[DroppedNavigationDiagnostic, ...] = ()
    dropped_sites: tuple[DroppedLocationReason, ...] = ()

    def hidden_count(self, kind: Literal["failed_files", "skipped_files", "unresolved_candidates"]) -> int:
        """Count withheld diagnostics independently of the examples selected for display."""
        return sum(item.kind == kind for item in self.dropped_diagnostics)


RenameSiteConflictCause = Literal[
    "pre_r2026a_class_precedence",
    "shadows_bare_reference",
    "step1_variable_capture",
    "step2_exact_import_capture",
    "step2_import_hijack",
    "step3_nested_function_capture",
    "step4_local_function_capture",
    "step5_wildcard_import_capture",
    "step5_wildcard_reverse_capture",
    "step6_private_function_capture",
    "step7_object_function_capture",
    "step8_simulink_model_capture",
    "step9_current_folder_capture",
    "step10_builtin_capture",
    "step10_path_capture",
]

RenameDestinationConflictCause = Literal[
    "builtin_shadowing",
    "namespace_or_path_shadowing",
    "namespace_precedence_shadowing",
    "path_shadowing",
    "pre_r2026a_class_precedence",
    "simulink_model_shadowing",
]


@dataclass(frozen=True, kw_only=True)
class RenameSiteConflict:
    """A confirmed caller-site capture or reference conflict at an exact UTF-16 range."""

    relative_path: str
    cause: RenameSiteConflictCause
    range: NavigationRange
    message: str
    related_path: str | None = None
    kind: Literal["site_conflict"] = "site_conflict"

    def __post_init__(self) -> None:
        if self.kind != "site_conflict":
            raise ValueError(f"Rename site conflicts require kind 'site_conflict', got {self.kind!r}.")
        if self.cause not in get_args(RenameSiteConflictCause):
            raise ValueError(f"Rename site conflicts require a known cause, got {self.cause!r}.")
        if not isinstance(self.relative_path, str) or not self.relative_path.strip():
            raise ValueError("Rename site conflicts require a non-blank relative path.")
        if not isinstance(self.range, NavigationRange):
            raise ValueError("Rename site conflicts require a NavigationRange.")
        if not isinstance(self.message, str) or not self.message.strip():
            raise ValueError("Rename site conflicts require a non-blank message.")


@dataclass(frozen=True, kw_only=True)
class RenameDestinationConflict:
    """A confirmed destination conflict with a MATLAB built-in, model, namespace, or path entry."""

    relative_path: str
    cause: RenameDestinationConflictCause
    message: str
    related_path: str | None = None
    kind: Literal["destination_conflict"] = "destination_conflict"

    def __post_init__(self) -> None:
        if self.kind != "destination_conflict":
            raise ValueError(f"Rename destination conflicts require kind 'destination_conflict', got {self.kind!r}.")
        if self.cause not in get_args(RenameDestinationConflictCause):
            raise ValueError(f"Rename destination conflicts require a known cause, got {self.cause!r}.")
        if not isinstance(self.relative_path, str) or not self.relative_path.strip():
            raise ValueError("Rename destination conflicts require a non-blank relative path.")
        if not isinstance(self.message, str) or not self.message.strip():
            raise ValueError("Rename destination conflicts require a non-blank message.")


RenameResourceConflictCause = Literal["destination_exists", "filesystem_shadowing"]

RenameBindingKind = Literal[
    "variable",
    "explicit_import",
    "primary_function",
    "local_function",
    "nested_function",
    "class_name",
    "method",
    "property",
    "event",
    "enumeration_member",
]


@dataclass(frozen=True, kw_only=True)
class RenameResourceConflict:
    """A confirmed filesystem conflict at one resource, retaining every applicable cause."""

    relative_path: str
    causes: tuple[RenameResourceConflictCause, ...]
    message: str
    kind: Literal["resource_conflict"] = "resource_conflict"

    def __post_init__(self) -> None:
        if self.kind != "resource_conflict" or not self.relative_path.strip() or not self.message.strip():
            raise ValueError("Rename resource conflicts require kind 'resource_conflict' and non-blank path and message.")
        allowed = get_args(RenameResourceConflictCause)
        if (
            not isinstance(self.causes, tuple)
            or not self.causes
            or any(not isinstance(cause, str) or cause not in allowed for cause in self.causes)
            or len(set(self.causes)) != len(self.causes)
            or tuple(cause for cause in allowed if cause in self.causes) != self.causes
        ):
            raise ValueError(f"Rename resource conflicts require unique ordered causes, got {self.causes!r}.")


@dataclass(frozen=True, kw_only=True)
class RenameBindingConflict:
    """A confirmed conflict with a MATLAB variable, import, function declaration or class member."""

    relative_path: str
    binding_kind: RenameBindingKind
    range: NavigationRange
    message: str
    kind: Literal["binding_conflict"] = "binding_conflict"

    def __post_init__(self) -> None:
        if self.kind != "binding_conflict":
            raise ValueError(f"Rename binding conflicts require kind 'binding_conflict', got {self.kind!r}.")
        allowed = get_args(RenameBindingKind)
        if self.binding_kind not in allowed:
            raise ValueError(f"Rename binding conflicts require binding_kind in {allowed!r}, got {self.binding_kind!r}.")
        if not isinstance(self.relative_path, str) or not self.relative_path.strip():
            raise ValueError("Rename binding conflicts require a non-blank relative path.")
        if not isinstance(self.message, str) or not self.message.strip():
            raise ValueError("Rename binding conflicts require a non-blank message.")
        if not isinstance(self.range, NavigationRange):
            raise ValueError("Rename binding conflicts require a NavigationRange.")


@dataclass(frozen=True, kw_only=True)
class RenameRefusal(MutationRefusal):
    """A refused rename, including collisions known even with incomplete coverage."""

    collisions: tuple[RenameSiteConflict | RenameDestinationConflict | RenameResourceConflict | RenameBindingConflict, ...] = ()
    dropped_collisions: tuple[DroppedLocationReason, ...] = ()


@dataclass(frozen=True, kw_only=True)
class SafeDeleteRefusal(MutationRefusal):
    """A refused deletion, including references that would survive the deletion."""


@dataclass(frozen=True, kw_only=True)
class SealedPlan:
    """A plan whose identity and workspace evidence have been verified."""

    sealed_plan_id: str


@dataclass(frozen=True, kw_only=True)
class _MutationFailure:
    """Only admitted locations may be included in an explanation."""

    reason: str
    affected_paths: tuple[str, ...] = ()
    hidden: int = 0

    def describe(self) -> str:
        paths = f" Affected files: {', '.join(self.affected_paths)}" if self.affected_paths else ""
        hidden = f" hidden={self.hidden}" if self.hidden else ""
        return self.reason + paths + hidden


@dataclass(frozen=True, kw_only=True)
class StalePlan(_MutationFailure):
    """A failed freshness check that prevents a transaction from starting."""


@dataclass(frozen=True, kw_only=True)
class MutationSynced:
    """The index and path epochs after successful synchronization."""

    workspace_epoch: int
    path_epoch: int


@dataclass(frozen=True, kw_only=True)
class MutationSyncFailure(_MutationFailure):
    """A synchronization failure with admitted retry locations."""

    failed_uris: tuple[str, ...] = ()


class AuthoritativeMutations(ABC):
    """Plan complete workspace edits against an explicit source revision."""

    @abstractmethod
    def plan_rename(self, target: BoundSymbolTarget, new_name: str) -> MutationPlan | RenameRefusal:
        """Plan a rename or return the reason for refusing the request."""

    @abstractmethod
    def plan_safe_delete(self, target: BoundSymbolTarget) -> MutationPlan | SafeDeleteRefusal:
        """Plan a deletion or return the reason for refusing the request."""
