"""Project admission for MATLAB mutation plans and diagnostic evidence."""

# SPDX-License-Identifier: MIT

from __future__ import annotations

import os
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, cast

from solidlsp.language_servers.matlab_sources import MatlabSourceTable
from solidlsp.ls import (
    DocumentTextEdit,
    MutationPlan,
    MutationSynced,
    MutationSyncFailure,
    ResourceRename,
    SealedPlan,
    StalePlan,
)
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.ls_utils import PathUtils

if TYPE_CHECKING:
    from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer


class MatlabMutationPolicy:
    """Require all writes to be allowed and retain only admitted diagnostic locations."""

    FRESHNESS = "matlab/validatePlanFreshness"
    SYNC = "matlab/syncAfterWorkspaceMutation"

    _STALE = {
        "plan_inactive": "The plan expired or was invalidated.",
        "digest_mismatch": "The edit differs from the registered plan.",
        "path_changed": "The MATLAB search path changed.",
        "workspace_roots_changed": "The workspace folders changed.",
        "open_documents_changed": "The open documents or their contents changed.",
        "disk_content_changed": "File contents changed on disk.",
        "touched_file_mismatch": "Save and close the affected document before planning again.",
        "workspace_changed": "The workspace or index changed.",
        "unverified_symlink": "The server could not verify a symbolic link.",
        "file_set_changed": "The set of MATLAB files changed.",
        "directory_changed": "A directory affected by the operation changed.",
        "rename_destination_changed": "The source or destination of a rename changed.",
    }
    _FAILED = {
        "index_incomplete": "Workspace indexing is incomplete.",
        "index_mismatch": "The index does not match the files on disk.",
        "workspace_changed": "The workspace changed during synchronization.",
        "sync_failed": "MATLAB synchronization failed.",
    }

    def __init__(self, ls: MatlabLanguageServer) -> None:
        self._ls = ls

    def _resource_allowed(self, path: Path, *, directory: bool) -> bool:
        # apply project trust before checking lexical ignore patterns
        absolute, _, rejection = self._ls._normalize_workspace_abs_path(str(path), require_exists=False, skip_ignored=False)
        if rejection is not None or absolute is None:
            return False
        folder, matched = self._ls._match_workspace_folder(absolute)
        if folder is None:
            return False

        # evaluate repo-rooted ignore rules relative to repository_root_path when the path
        # resides inside the main repository, matching MATLAB LS's ignoredPathsBaseUri
        ignore_root = folder
        repo_root = self._ls.repository_root_path
        if self._ls._is_path_within_folder(matched, repo_root):
            ignore_root = repo_root
        else:
            try:
                resolved_repo_root = str(Path(repo_root).resolve())
                if self._ls._is_path_within_folder(matched, resolved_repo_root):
                    ignore_root = resolved_repo_root
            except OSError:
                pass

        # folder moves include non-MATLAB files and destinations that do not yet exist
        relative = os.path.relpath(matched, ignore_root)
        if directory:
            relative += os.sep
        return not self._ls.is_ignored_path(relative, root_path=ignore_root, ignore_unsupported_files=False)

    @staticmethod
    def _checked_path(uri: str) -> Path:
        try:
            MatlabSourceTable.checked_file_key(uri)
        except (ValueError, OSError) as exc:
            raise SolidLSPException("Invalid matlab/planMutation response: expected a file URI.") from exc
        return Path(PathUtils.uri_to_path(uri))

    def admit_plan(self, plan: MutationPlan) -> None:
        """Check the ordered edit, including intermediate names and implicit folder moves."""
        checked_path = cache(self._checked_path)
        paths = {checked_path(uri): False for uri, _ in plan.plan_token.resources.files}
        paths.update({checked_path(uri): True for uri in plan.plan_token.resources.directories})
        moves: list[tuple[Path, Path]] = []
        for operation in plan.operations:
            if isinstance(operation, DocumentTextEdit):
                source = checked_path(operation.uri)
            elif isinstance(operation, ResourceRename):
                source = checked_path(operation.old_uri)
                moves.append((source, checked_path(operation.new_uri)))
            else:
                source = checked_path(operation.uri)
            # every path the edit touches must come from the server's planned inventory
            if source not in paths:
                raise SolidLSPException("Invalid matlab/planMutation response: edit references a path outside the plan inventory.")

        # refuse moving or deleting any configured workspace root, including an ancestor of a nested root
        # or a rename destination targeting a workspace root
        resolved_roots = [os.path.realpath(folder) for folder in self._ls._get_configured_workspace_folders()]
        candidate_root_paths = list(paths.keys()) + [destination for _, destination in moves]
        for candidate in candidate_root_paths:
            resolved_candidate = os.path.realpath(candidate)
            if any(self._ls._is_path_within_folder(root, resolved_candidate) for root in resolved_roots):
                raise ValueError("Mutation refused. The operation would move or delete a workspace root.")

        # project each original entry through the ordered file and folder renames
        excluded: set[Path] = set()
        for path, directory in paths.items():
            if not self._resource_allowed(path, directory=directory):
                excluded.add(path)
            for source, destination in moves:
                if path.is_relative_to(source):
                    path = destination / path.relative_to(source)
                    if not self._resource_allowed(path, directory=directory):
                        excluded.add(path)

        if excluded:
            raise ValueError(f"Mutation refused. Project rules exclude required paths (hidden={len(excluded)}).")

    @staticmethod
    def _payload(raw: object, method: str) -> dict[str, object]:
        if not isinstance(raw, dict):
            raise SolidLSPException(f"Invalid {method} response: expected an object.")
        return cast(dict[str, object], raw)

    def decode_freshness(self, raw: object, plan_id: str) -> SealedPlan | StalePlan:
        """Accept a seal for the submitted plan or a structured stale result."""
        response = self._payload(raw, self.FRESHNESS)
        if response.get("outcome") == "fresh":
            if set(response) != {"outcome", "sealedPlanId"} or response["sealedPlanId"] != plan_id:
                raise SolidLSPException(f"Invalid {self.FRESHNESS} response: expected a seal for the submitted plan.")
            return SealedPlan(sealed_plan_id=plan_id)
        reason, paths, hidden = self._failure(response, self.FRESHNESS, "stale", self._STALE)
        return StalePlan(reason=reason, affected_paths=tuple(paths.values()), hidden=hidden)

    def decode_sync(self, raw: object) -> MutationSynced | MutationSyncFailure:
        """Keep retry identities separate from the paths shown to the user."""
        response = self._payload(raw, self.SYNC)
        if response.get("outcome") == "synced":
            workspace, path = response.get("workspaceEpoch"), response.get("pathEpoch")
            if set(response) != {"outcome", "workspaceEpoch", "pathEpoch"} or type(workspace) is not int or type(path) is not int:
                raise SolidLSPException(f"Invalid {self.SYNC} response: expected workspace and path epochs.")
            return MutationSynced(workspace_epoch=workspace, path_epoch=path)
        reason, paths, hidden = self._failure(response, self.SYNC, "failed", self._FAILED)
        return MutationSyncFailure(reason=reason, affected_paths=tuple(paths.values()), failed_uris=tuple(paths), hidden=hidden)

    def _failure(self, response: dict[str, object], method: str, outcome: str, reasons: dict[str, str]) -> tuple[str, dict[str, str], int]:
        if set(response) != {"outcome", "reasonCode", "affectedUris"}:
            raise SolidLSPException(f"Invalid {method} response: expected a structured {outcome} result.")
        code, uris = response["reasonCode"], response["affectedUris"]
        if response["outcome"] != outcome or not isinstance(code, str) or code not in reasons or not isinstance(uris, list):
            raise SolidLSPException(f"Invalid {method} response: unexpected outcome, reason code or affected URIs.")

        # check file identities before applying project rules
        seen: dict[str, str] = {}
        for uri in uris:
            if not isinstance(uri, str):
                raise SolidLSPException(f"Invalid {method} response: expected a file URI.")
            try:
                key = MatlabSourceTable.checked_file_key(uri)
            except (ValueError, OSError) as exc:
                raise SolidLSPException(f"Invalid {method} response: invalid affected URI.") from exc
            if key in seen:
                raise SolidLSPException(f"Invalid {method} response: duplicate affected file.")
            seen[key] = uri

        admitted: dict[str, str] = {}
        for uri in seen.values():
            _, path, rejection = self._ls._normalize_workspace_file_uri(uri, require_exists=False, ignore_unsupported_files=False)
            if rejection is None and path is not None:
                admitted[uri] = path
        return reasons[code], admitted, len(uris) - len(admitted)
