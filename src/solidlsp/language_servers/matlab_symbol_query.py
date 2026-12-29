"""Revision-backed symbol queries and scope admission for the MATLAB analysis protocol."""

# SPDX-License-Identifier: MIT

from __future__ import annotations

import os
import pathlib
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, replace
from functools import cache
from typing import TYPE_CHECKING, Any, cast

from solidlsp import ls_types
from solidlsp.language_servers.matlab_diagnostics import MatlabFileDiagnostics
from solidlsp.language_servers.matlab_navigation_files import validate_lsp_range
from solidlsp.language_servers.matlab_selectors import MatlabSelectorEncoder
from solidlsp.language_servers.matlab_sources import MatlabSiblingResolver, MatlabSourceTable
from solidlsp.ls import (
    CatalogSymbolRecord,
    ResolvedWorkspacePath,
    SymbolQuery,
    SymbolQueryAllSelector,
    SymbolQueryCoverage,
    SymbolQueryFile,
    SymbolQueryResult,
)
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.ls_utils import PathUtils
from solidlsp.lsp_protocol_handler.lsp_types import LSPErrorCodes
from solidlsp.lsp_protocol_handler.server import LSPError
from solidlsp.navigation import DroppedLocationReason, DroppedReferenceLocation, SymbolQueryLimitation, SymbolQueryUnsupportedCode
from solidlsp.symbol_source import SymbolSourceSnapshot

if TYPE_CHECKING:
    from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer


@dataclass(frozen=True, kw_only=True)
class _CatalogGroup:
    """One validated wire file group before project admission."""

    uri: str
    symbols: tuple[CatalogSymbolRecord, ...]


@dataclass(frozen=True, kw_only=True)
class _Catalog:
    """Validated symbol forest before project admission."""

    matched_root_ids: Sequence[str]
    groups: tuple[_CatalogGroup, ...]
    symbols_by_id: dict[str, CatalogSymbolRecord]
    symbol_uri_by_id: dict[str, str]
    remaining_depths: dict[str, int]
    source_table: MatlabSourceTable


@dataclass(frozen=True, slots=True)
class _ResolvedSource:
    """A scoped file and its target before project admission."""

    uri: str
    path: str
    folder: str
    resolved_path: str
    entry: os.DirEntry[str] | None = None


class MatlabSymbolQuery:
    """Execute one query and project its verified catalog into the requested workspace scope."""

    _METHOD = "matlab/querySymbols"
    _COMMON = frozenset({"outcome", "scopeKind", "view"})
    _ANALYZED = _COMMON | {"matchedRootIds", "files", "failedFiles", "skippedFiles", "limitations"}
    _UNSUPPORTED = _COMMON | {"code"}
    _FILE_GROUP_KEYS = frozenset({"revision", "symbols"})
    _SYMBOL_REQUIRED_KEYS = frozenset({"id", "name", "kind", "namePath", "containerName", "range", "selectionRange"})
    _SYMBOL_OPTIONAL_KEYS = frozenset({"qualifiedName", "overloadIndex", "childIds"})
    _CODES = ("matlab_unavailable", "indexing_disabled", "outside_workspace", "not_indexed")
    _LIMITATIONS = ("workspace_discovery", "indexing_failed", "indexing_timeout")

    def __init__(self, ls: MatlabLanguageServer, query: SymbolQuery) -> None:
        self._ls = ls
        self._query = query
        self._depth = max(0, int(query.depth))

        # share alias resolution across the overlapping folder lists for this request
        @cache
        def normalize(folder: str) -> str:
            try:
                return str(pathlib.Path(folder).resolve())
            except OSError:
                return os.path.normpath(folder)

        self._all_folders = [normalize(f) for f in getattr(ls, "_abs_workspace_folders_all", None) or [ls.repository_root_path]]
        self._indexed_folders = [normalize(f) for f in getattr(ls, "_abs_workspace_folders_indexed", None) or [ls.repository_root_path]]
        self._additional_folders = [normalize(f) for f in getattr(ls, "_abs_workspace_folders_additional", None) or []]
        self._repo_prefix = os.path.join(ls.repository_root_path, "")
        self._trusted = bool(getattr(ls.config, "is_project_trusted", False))
        self._scope, self._scope_path = self._validate_and_resolve_query_scope()

    def execute(self, *, index_workspace: bool) -> SymbolQueryResult:
        """Send one request and retain scope, view and depth even when analysis cannot complete."""
        query = self._query
        if query.scope_kind in ("workspace", "directory") and not index_workspace:
            return self._empty(SymbolQueryCoverage(unsupported_codes=("indexing_disabled",)))

        params: dict[str, Any] = {
            "scope": self._scope,
            "selector": MatlabSelectorEncoder.encode_query(query.selector),
            "view": query.view,
            "depth": self._depth,
        }
        if query.include_kinds is not None:
            params["includeKinds"] = [int(k) for k in query.include_kinds]
        if query.exclude_kinds is not None:
            params["excludeKinds"] = [int(k) for k in query.exclude_kinds]

        # keep transport errors separate from the server's indexing evidence
        try:
            response = self._ls.server.send_request(self._METHOD, params)
        except SolidLSPException as exc:
            if isinstance(exc.cause, LSPError) and exc.cause.code == LSPErrorCodes.ContentModified:
                return self._empty(SymbolQueryCoverage(limitations=("content_modified",)))
            if isinstance(exc.cause, TimeoutError):
                return self._empty(SymbolQueryCoverage(limitations=("timeout",)))
            raise
        except TimeoutError:
            return self._empty(SymbolQueryCoverage(limitations=("timeout",)))
        return self._decode(response)

    @classmethod
    def _error(cls, message: str) -> SolidLSPException:
        return SolidLSPException(f"Invalid {cls._METHOD} response: {message}")

    def _empty(self, coverage: SymbolQueryCoverage) -> SymbolQueryResult:
        return SymbolQueryResult(coverage=coverage, scope_kind=self._query.scope_kind, view=self._query.view, depth=self._depth)

    def _decode(self, response: object) -> SymbolQueryResult:
        """Validate the complete wire evidence before applying any project filters."""
        if not isinstance(response, dict):
            raise self._error(f"expected object, got {type(response).__name__}.")
        payload = cast(dict[str, Any], response)
        if payload.get("scopeKind") != self._query.scope_kind:
            raise self._error("scopeKind does not match request.")
        if payload.get("view") != self._query.view:
            raise self._error("view does not match request.")

        if payload.get("outcome") == "unsupported":
            if payload.keys() != self._UNSUPPORTED or payload["code"] not in self._CODES:
                raise self._error("invalid unsupported response or code.")
            code = cast(SymbolQueryUnsupportedCode, payload["code"])
            return self._empty(SymbolQueryCoverage(unsupported_codes=(code,)))
        if payload.get("outcome") != "analyzed" or payload.keys() != self._ANALYZED:
            raise self._error("invalid outcome or fields for analyzed response.")

        raw = self._parse_string_list(payload["limitations"], "limitations")
        if len(set(raw)) != len(raw) or any(item not in self._LIMITATIONS for item in raw):
            raise self._error("duplicate or unknown limitations.")
        failed, skipped = self._diagnostic_uris(payload)
        catalog = self._decode_catalog(payload)

        # preserve exclusions independently of the available symbol paths
        diagnostics = MatlabFileDiagnostics.admit(self._ls, failed, skipped, scope=self)
        sources, dropped = self._admit_sources(catalog.source_table)
        roots, files = self._prune_view(catalog, sources, dropped)
        coverage = SymbolQueryCoverage(
            limitations=cast(tuple[SymbolQueryLimitation, ...], tuple(raw)),
            failed_files=diagnostics.failed_files,
            skipped_files=diagnostics.skipped_files,
            dropped_diagnostics=diagnostics.dropped,
            dropped_locations=tuple(dropped),
        )
        return SymbolQueryResult(
            coverage=coverage,
            scope_kind=self._query.scope_kind,
            view=self._query.view,
            depth=self._depth,
            matched_root_ids=roots,
            files=files,
        )

    @classmethod
    def _diagnostic_uris(cls, payload: dict[str, Any]) -> tuple[Sequence[str], Sequence[str]]:
        """Check each file identity once across both categories before filtering paths."""
        seen: set[str] = set()

        def parse(field_name: str) -> Sequence[str]:
            uris = cls._parse_string_list(payload[field_name], field_name)
            for uri in uris:
                try:
                    key = MatlabSourceTable.checked_file_key(uri)
                except (ValueError, OSError) as exc:
                    raise cls._error(f"{field_name} requires absolute file URIs.") from exc
                if key in seen:
                    raise cls._error(f"duplicate file in {field_name}.")
                seen.add(key)
            return uris

        return parse("failedFiles"), parse("skippedFiles")

    @classmethod
    def _parse_string_list(cls, raw: object, field_name: str) -> Sequence[str]:
        """Return a read-only view of a validated wire string list."""
        if not isinstance(raw, list):
            raise cls._error(f"'{field_name}' must be a list.")
        for idx, item in enumerate(raw):
            if not isinstance(item, str) or not item:
                raise cls._error(f"'{field_name}[{idx}]' must be a non-empty string.")
        return cast(list[str], raw)

    def _validate_and_resolve_query_scope(self) -> tuple[dict[str, Any], str | None]:
        """Validate the requested scope before any server request."""
        query = self._query
        ls = self._ls
        if query.scope_kind == "workspace":
            if query.scope_relative_path is not None:
                raise ValueError("scope_relative_path must be None when scope_kind is 'workspace'.")
            return ({"kind": "workspace"}, None)

        if not query.scope_relative_path:
            raise ValueError(f"scope_relative_path is required when scope_kind is {query.scope_kind!r}.")

        scope_abs_path = os.path.normpath(os.path.join(ls.repository_root_path, query.scope_relative_path))
        unc_authority = ls._extract_unc_authority(scope_abs_path)
        if unc_authority is not None and unc_authority not in ls._get_configured_unc_authorities():
            raise ValueError(f"Path {scope_abs_path} is outside of configured workspaces.")

        matched_folder = next((folder for folder in self._all_folders if ls._is_path_within_folder(scope_abs_path, folder)), None)
        if matched_folder is None:
            matched_folder, scope_abs_path = ls._match_workspace_folder(scope_abs_path)
        if matched_folder is None:
            raise ValueError(f"Path {scope_abs_path} is outside of configured workspaces.")

        # Align scope_abs_path onto the matched folder's canonical resolved root so symlinked OS
        # ancestors (macOS /var -> /private/var) and Windows 8.3 short paths agree with self._all_folders.
        resolved_matched_folder = str(pathlib.Path(matched_folder).resolve())
        try:
            rel_in_folder = os.path.relpath(scope_abs_path, matched_folder)
        except ValueError:
            rel_in_folder = ""
        if rel_in_folder and rel_in_folder != "." and not PathUtils.has_parent_segment(rel_in_folder):
            scope_abs_path = os.path.normpath(os.path.join(resolved_matched_folder, rel_in_folder))
        elif rel_in_folder == ".":
            scope_abs_path = resolved_matched_folder

        if not self._trusted and ls._has_symlink_or_junction_on_path(resolved_matched_folder, scope_abs_path, include_root=True):
            raise ValueError(f"Path {scope_abs_path} is outside of configured workspaces or traverses a symlink/junction.")

        if not os.path.exists(scope_abs_path):
            raise FileNotFoundError(f"Target path does not exist: {scope_abs_path}")

        if query.scope_kind == "file" and not os.path.isfile(scope_abs_path):
            raise ValueError(f"Expected file path for file-scoped symbol query, got: {query.scope_relative_path}")
        if query.scope_kind == "directory" and not os.path.isdir(scope_abs_path):
            raise ValueError(f"Expected directory path for directory-scoped symbol query, got: {query.scope_relative_path}")

        ls.PathWorkspaceStatus.from_abs_resolved_path(pathlib.Path(scope_abs_path).resolve(), ls).check_within_workspace_or_raise()

        rel_check = query.scope_relative_path
        if rel_check not in ("", "."):
            repo_rel, outside_repo = self._repo_relative_path(scope_abs_path)
            if not outside_repo and repo_rel is not None:
                if repo_rel != "." and ls.is_ignored_path(repo_rel, check_path_for_ignored_dirnames=True):
                    raise ValueError(f"Path is ignored: {query.scope_relative_path}")
            else:
                try:
                    ws_rel = os.path.relpath(scope_abs_path, resolved_matched_folder)
                except ValueError:
                    ws_rel = ""
                if ws_rel and ws_rel != "." and not PathUtils.has_parent_segment(ws_rel):
                    if ls.is_ignored_path(ws_rel, check_path_for_ignored_dirnames=True, root_path=resolved_matched_folder):
                        raise ValueError(f"Path is ignored: {query.scope_relative_path}")

        scope_uri = pathlib.Path(scope_abs_path).as_uri()
        return ({"kind": query.scope_kind, "uri": scope_uri}, scope_abs_path)

    @staticmethod
    def _compute_symbol_view_remaining_depths(
        root_ids: Sequence[str],
        symbols_by_id: dict[str, CatalogSymbolRecord],
        *,
        max_depth: int,
        allowed_ids: set[str] | None = None,
    ) -> dict[str, int]:
        """Compute maximum remaining traversal depth per reachable symbol ID via multi-source BFS."""
        # seed multi-source frontier with every permitted matched root
        max_remaining: dict[str, int] = {}
        queue: deque[tuple[str, int]] = deque()
        for root_id in root_ids:
            if allowed_ids is not None and root_id not in allowed_ids:
                continue
            if root_id not in symbols_by_id or root_id in max_remaining:
                continue
            max_remaining[root_id] = max_depth
            queue.append((root_id, max_depth))

        # expand frontier in monotone non-increasing order of remaining depth
        while queue:
            current_id, rem = queue.popleft()
            if rem <= 0:
                continue
            rec = symbols_by_id[current_id]
            if rec.child_ids is None:
                continue
            next_rem = rem - 1
            for child_id in rec.child_ids:
                if allowed_ids is not None and child_id not in allowed_ids:
                    continue
                if child_id not in symbols_by_id or child_id in max_remaining:
                    continue
                max_remaining[child_id] = next_rem
                queue.append((child_id, next_rem))

        return max_remaining

    @staticmethod
    def _position_key(position: ls_types.Position) -> tuple[int, int]:
        """Order validated LSP positions by line and then UTF-16 column."""
        return position["line"], position["character"]

    def _decode_catalog(self, payload: dict[str, Any]) -> _Catalog:
        """Verify file groups, symbol identities, forest structure and traversal depth before admission."""
        matched_root_ids = self._parse_string_list(payload.get("matchedRootIds"), "matchedRootIds")
        if len(set(matched_root_ids)) != len(matched_root_ids):
            raise self._error("duplicate IDs in 'matchedRootIds'.")

        raw_files = payload.get("files")
        if not isinstance(raw_files, list):
            raise self._error("'files' must be a list.")

        raw_groups: list[dict[str, Any]] = []
        for idx, raw_group in enumerate(raw_files):
            if not isinstance(raw_group, dict):
                raise self._error(f"files[{idx}] must be an object.")
            group = cast(dict[str, Any], raw_group)
            if set(group.keys()) != self._FILE_GROUP_KEYS:
                raise self._error(f"files[{idx}] must contain exactly {sorted(self._FILE_GROUP_KEYS)}.")
            raw_group_symbols = group["symbols"]
            if not isinstance(raw_group_symbols, list) or not raw_group_symbols:
                raise self._error(f"files[{idx}].symbols must be a non-empty list.")
            raw_groups.append(group)

        # decode all group revisions once before indexing the cross-file forest
        source_table = MatlabSourceTable([group["revision"] for group in raw_groups], self._METHOD)

        parsed_groups: list[_CatalogGroup] = []
        symbols_by_id: dict[str, CatalogSymbolRecord] = {}
        symbol_uri_by_id: dict[str, str] = {}
        for gidx, group in enumerate(raw_groups):
            group_uri = cast(str, cast(dict[str, Any], group["revision"])["uri"])
            group_symbols: list[CatalogSymbolRecord] = []
            for idx, raw_sym in enumerate(cast(list[object], group["symbols"])):
                ctx = f"files[{gidx}].symbols[{idx}]"
                if not isinstance(raw_sym, dict):
                    raise self._error(f"{ctx} must be an object.")
                sym_dict = cast(dict[str, Any], raw_sym)
                keys = set(sym_dict.keys())
                missing = self._SYMBOL_REQUIRED_KEYS - keys
                if missing:
                    raise self._error(f"{ctx} missing required keys {sorted(missing)}.")
                extra = keys - self._SYMBOL_REQUIRED_KEYS - self._SYMBOL_OPTIONAL_KEYS
                if extra:
                    raise self._error(f"{ctx} has disallowed keys {sorted(extra)}.")
                if any(val is None for val in sym_dict.values()):
                    raise self._error(f"{ctx} must not contain null field values.")

                sym_id = sym_dict.get("id")
                name = sym_dict.get("name")
                raw_kind = sym_dict.get("kind")
                name_path = sym_dict.get("namePath")
                container_name = sym_dict.get("containerName")
                if not isinstance(sym_id, str) or not sym_id:
                    raise self._error(f"{ctx}.id must be a non-empty string.")
                if sym_id in symbols_by_id:
                    raise self._error(f"duplicate symbol id {sym_id!r}.")
                if not isinstance(name, str) or not name:
                    raise self._error(f"{ctx}.name must be a non-empty string.")
                if type(raw_kind) is not int:
                    raise self._error(f"{ctx}.kind must be an integer.")
                try:
                    sym_kind = ls_types.SymbolKind(raw_kind)
                except ValueError as exc:
                    raise self._error(f"{ctx}.kind={raw_kind!r} is not a valid SymbolKind.") from exc
                if not isinstance(name_path, str) or not name_path:
                    raise self._error(f"{ctx}.namePath must be a non-empty string.")
                if not isinstance(container_name, str):
                    raise self._error(f"{ctx}.containerName must be a string.")

                raw_overload: int | None = None
                if "overloadIndex" in sym_dict:
                    raw_overload_val = sym_dict["overloadIndex"]
                    if type(raw_overload_val) is not int or raw_overload_val < 0:
                        raise self._error(f"{ctx}.overloadIndex must be a non-negative integer.")
                    raw_overload = raw_overload_val

                raw_qname: str | None = None
                if "qualifiedName" in sym_dict:
                    raw_qname_val = sym_dict["qualifiedName"]
                    if not isinstance(raw_qname_val, str) or not raw_qname_val:
                        raise self._error(f"{ctx}.qualifiedName must be a non-empty string.")
                    raw_qname = raw_qname_val

                child_ids: tuple[str, ...] | None = None
                if "childIds" in sym_dict:
                    parsed_child_ids = self._parse_string_list(sym_dict["childIds"], f"{ctx}.childIds")
                    if len(set(parsed_child_ids)) != len(parsed_child_ids):
                        raise self._error(f"duplicate IDs in {ctx}.childIds.")
                    child_ids = tuple(parsed_child_ids)

                sym_range = validate_lsp_range(sym_dict.get("range"), self._METHOD, f"{ctx}.range", exact_keys=True)
                sel_range = validate_lsp_range(sym_dict.get("selectionRange"), self._METHOD, f"{ctx}.selectionRange", exact_keys=True)
                if self._position_key(sel_range["start"]) < self._position_key(sym_range["start"]) or self._position_key(
                    sel_range["end"]
                ) > self._position_key(sym_range["end"]):
                    raise self._error(f"{ctx}.selectionRange must lie within range.")

                rec = CatalogSymbolRecord(
                    id=sym_id,
                    name=name,
                    kind=sym_kind,
                    name_path=name_path,
                    qualified_name=raw_qname,
                    container_name=container_name,
                    range=sym_range,
                    selection_range=sel_range,
                    overload_index=raw_overload,
                    child_ids=child_ids,
                )
                group_symbols.append(rec)
                symbols_by_id[sym_id] = rec
                symbol_uri_by_id[sym_id] = group_uri
            parsed_groups.append(_CatalogGroup(uri=group_uri, symbols=tuple(group_symbols)))

        # verify root references and strict forest structure
        for root_id in matched_root_ids:
            if root_id not in symbols_by_id:
                raise self._error(f"matchedRootId {root_id!r} missing from 'files'.")

        parent_by_id: dict[str, str] = {}
        for rec in symbols_by_id.values():
            if rec.child_ids is None:
                continue
            for ref_id in rec.child_ids:
                if ref_id not in symbols_by_id:
                    raise self._error(f"dangling childIds entry {ref_id!r} on symbol {rec.id!r}.")
                if ref_id == rec.id:
                    raise self._error(f"self-loop in childIds on symbol {rec.id!r}.")
                if ref_id in parent_by_id:
                    raise self._error(f"symbol {ref_id!r} has multiple parents ({parent_by_id[ref_id]!r} and {rec.id!r}).")
                parent_by_id[ref_id] = rec.id

        verified_acyclic: set[str] = set()
        for sym_id in symbols_by_id:
            if sym_id in verified_acyclic:
                continue
            walk: set[str] = set()
            curr: str | None = sym_id
            while curr is not None and curr not in verified_acyclic:
                if curr in walk:
                    raise self._error(f"cycle detected in 'childIds' involving {curr!r}.")
                walk.add(curr)
                curr = parent_by_id.get(curr)
            verified_acyclic.update(walk)

        # verify exact reachability within requested depth and bidirectional childIds presence
        raw_max_rem = self._compute_symbol_view_remaining_depths(
            matched_root_ids,
            symbols_by_id,
            max_depth=self._depth,
        )
        if set(raw_max_rem.keys()) != set(symbols_by_id.keys()):
            raise self._error("'files' contains records unreachable from 'matchedRootIds' within requested depth.")
        for rec in symbols_by_id.values():
            rem = raw_max_rem[rec.id]
            if (rec.child_ids is None) != (rem == 0):
                if rem == 0:
                    raise self._error(f"unexpanded boundary symbol {rec.id!r} must omit 'childIds'.")
                raise self._error(f"expanded symbol {rec.id!r} is missing required 'childIds'.")

        return _Catalog(
            matched_root_ids=matched_root_ids,
            groups=tuple(parsed_groups),
            symbols_by_id=symbols_by_id,
            symbol_uri_by_id=symbol_uri_by_id,
            remaining_depths=raw_max_rem,
            source_table=source_table,
        )

    def _canonicalize_for_scope(self, path: str) -> str:
        """Align a path under an OS-symlinked or 8.3-short workspace root to its resolved root."""
        ls = self._ls
        if any(ls._is_path_within_folder(path, f) for f in self._all_folders):
            return path
        matched, aligned = ls._match_workspace_folder(path)
        if matched is None:
            return path
        resolved_matched = str(pathlib.Path(matched).resolve())
        try:
            rel = os.path.relpath(aligned, matched)
        except ValueError:
            return aligned
        if rel == ".":
            return resolved_matched
        if not PathUtils.has_parent_segment(rel):
            return os.path.normpath(os.path.join(resolved_matched, rel))
        return aligned

    def _scope_folder(self, canonical_path: str) -> str | None:
        """Find the configured folder that permits this canonical path in the requested view."""
        ls = self._ls
        if self._query.scope_kind == "workspace":
            return next((f for f in self._indexed_folders if ls._is_path_within_folder(canonical_path, f)), None)

        scope = self._scope_path
        assert scope is not None
        if self._query.scope_kind == "directory":
            if not ls._is_path_within_folder(canonical_path, scope):
                return None
        elif ls._norm_platform_path(canonical_path) != ls._norm_platform_path(scope):
            if self._query.view != "logical" or ls._norm_platform_path(os.path.dirname(canonical_path)) != ls._norm_platform_path(
                os.path.dirname(scope)
            ):
                return None
        return next((f for f in self._all_folders if ls._is_path_within_folder(canonical_path, f)), None)

    def _repo_relative_path(self, abs_path: str) -> tuple[str | None, bool]:
        """Compute repository-relative path accounting for OS-level symlinked repository root ancestors."""
        # use the lexical suffix of a normalized path under the repository root
        if abs_path.startswith(self._repo_prefix) and len(abs_path) > len(self._repo_prefix):
            return abs_path[len(self._repo_prefix) :], False

        ls = self._ls
        try:
            rel_path = os.path.relpath(abs_path, ls.repository_root_path)
            if not PathUtils.has_parent_segment(rel_path):
                return rel_path, False
        except ValueError:
            rel_path = None
        try:
            resolved_repo_root = str(pathlib.Path(ls.repository_root_path).resolve())
        except OSError:
            resolved_repo_root = ls.repository_root_path
        if ls._is_path_within_folder(abs_path, resolved_repo_root):
            try:
                resolved_rel = os.path.relpath(abs_path, resolved_repo_root)
                if not PathUtils.has_parent_segment(resolved_rel):
                    return resolved_rel, False
            except ValueError:
                pass
        return rel_path, True

    def diagnostic_rejection(self, absolute_path: str, relative_path: str) -> DroppedLocationReason | None:
        """Apply scope and project ignore rules to a normalized diagnostic path."""
        ls = self._ls
        canonical_path = self._canonicalize_for_scope(absolute_path)
        folder = self._scope_folder(canonical_path)
        if folder is None:
            return "outside_repository"
        repo_rel, outside_repository = self._repo_relative_path(canonical_path)
        if self._query.scope_kind == "workspace" and outside_repository:
            return "outside_repository"
        if not self._trusted and ls._has_symlink_or_junction_on_path(folder, canonical_path, include_root=True):
            return "outside_repository"
        if not outside_repository and repo_rel is not None:
            if ls.is_ignored_path(repo_rel):
                return "ignored_path"
            return None
        try:
            ws_rel = os.path.relpath(canonical_path, folder)
        except ValueError:
            return "outside_repository"
        if ws_rel and ws_rel != "." and not PathUtils.has_parent_segment(ws_rel):
            if ls.is_ignored_path(ws_rel, root_path=folder):
                return "ignored_path"
        return None

    def _resolve_sources(self, table: MatlabSourceTable) -> list[_ResolvedSource | DroppedReferenceLocation | None]:
        """Resolve scoped files in wire order before checking target containment and ignore rules."""
        ls = self._ls
        configured_unc = ls._get_configured_unc_authorities()
        siblings = {}
        if self._query.scope_kind == "workspace" and self._trusted:
            query = self._query
            full_catalog = (
                isinstance(query.selector, SymbolQueryAllSelector)
                and not query.selector.top_level_only
                and query.include_kinds is None
                and query.exclude_kinds is None
            )
            resolver = MatlabSiblingResolver(ls, minimum=4 if full_catalog else 16)
            siblings = resolver.resolve(table, cache(ResolvedWorkspacePath.resolve_folder))

        def resolve(uri: str) -> _ResolvedSource | DroppedReferenceLocation | None:
            # check the authority before probing the file system
            source = table.record(uri)
            if source.authority and source.authority != "localhost" and source.authority not in configured_unc:
                return DroppedReferenceLocation(uri=uri, reason="outside_repository")
            path = source.path

            # align aliases only when the indexed roots do not already match
            folder = self._scope_folder(path) if self._query.scope_kind == "workspace" else None
            if folder is None:
                path = self._canonicalize_for_scope(path)
                folder = self._scope_folder(path)
            if folder is None:
                if self._query.scope_kind == "workspace" and any(ls._is_path_within_folder(path, f) for f in self._additional_folders):
                    return None
                return DroppedReferenceLocation(uri=uri, reason="outside_repository")

            # exclude links in untrusted projects before resolving the target
            if not self._trusted and ls._has_symlink_or_junction_on_path(folder, path, include_root=True):
                return DroppedReferenceLocation(uri=uri, path=path, reason="outside_repository")
            sibling = siblings.get(path)
            if sibling is not None:
                return _ResolvedSource(uri, path, folder, sibling.resolved_path, sibling.entry)
            try:
                return _ResolvedSource(uri, path, folder, os.path.realpath(path))
            except OSError:
                return DroppedReferenceLocation(uri=uri, path=path, reason="nonexistent_path")

        return table.resolve_paths(resolve, parallel_threshold=32 + len(siblings))

    def _admit_sources(self, source_table: MatlabSourceTable) -> tuple[dict[str, SymbolSourceSnapshot], list[DroppedReferenceLocation]]:
        """Filter sources before projecting the retained symbols and child links."""
        ls = self._ls
        admitted_sources: dict[str, SymbolSourceSnapshot] = {}
        dropped_locations: list[DroppedReferenceLocation] = []

        # resolve each workspace root once for this response
        @cache
        def resolve_folder(folder: str) -> str:
            return str(pathlib.Path(folder).resolve())

        for source in self._resolve_sources(source_table):
            if source is None:
                continue
            if isinstance(source, DroppedReferenceLocation):
                dropped_locations.append(source)
                continue

            # trusted projects may follow links between workspaces
            src_uri, canonical_path = source.uri, source.path
            matched_folder, resolved_abs = source.folder, source.resolved_path
            if self._trusted:
                for folder in self._all_folders:
                    try:
                        resolved_ws = resolve_folder(folder)
                    except OSError:
                        continue
                    if ls._is_path_within_folder(resolved_abs, resolved_ws):
                        break
                else:
                    dropped_locations.append(DroppedReferenceLocation(uri=src_uri, path=canonical_path, reason="outside_repository"))
                    continue
            else:
                try:
                    resolved_ws = resolve_folder(matched_folder)
                except OSError:
                    dropped_locations.append(DroppedReferenceLocation(uri=src_uri, path=canonical_path, reason="nonexistent_path"))
                    continue
                if not ls._is_path_within_folder(resolved_abs, resolved_ws):
                    dropped_locations.append(DroppedReferenceLocation(uri=src_uri, path=canonical_path, reason="outside_repository"))
                    continue

            rel_path, outside_repository = self._repo_relative_path(canonical_path)
            if self._query.scope_kind == "workspace" and outside_repository:
                dropped_locations.append(DroppedReferenceLocation(uri=src_uri, path=canonical_path, reason="outside_repository"))
                continue

            if rel_path is None:
                # Cross-drive external workspace folder on a non-workspace query scope: fall back to
                # the canonical absolute path (matching SolidLanguageServer._normalize_workspace_abs_path).
                rel_path = canonical_path

            if not outside_repository:
                if ls.is_ignored_path(rel_path, check_path_for_ignored_dirnames=True, dir_entry=source.entry):
                    dropped_locations.append(DroppedReferenceLocation(uri=src_uri, path=rel_path, reason="ignored_path"))
                    continue
            else:
                try:
                    ws_rel_path = os.path.relpath(canonical_path, matched_folder)
                except ValueError:
                    ws_rel_path = ""
                if ws_rel_path and not PathUtils.has_parent_segment(ws_rel_path):
                    if ls.is_ignored_path(ws_rel_path, check_path_for_ignored_dirnames=True, root_path=matched_folder):
                        dropped_locations.append(DroppedReferenceLocation(uri=src_uri, path=ws_rel_path, reason="ignored_path"))
                        continue

            admitted_sources[src_uri] = source_table.admit(src_uri, canonical_path, rel_path, resolved_path=resolved_abs)

        return admitted_sources, dropped_locations

    def _prune_view(
        self,
        decoded: _Catalog,
        admitted_sources: dict[str, SymbolSourceSnapshot],
        dropped_locations: list[DroppedReferenceLocation],
    ) -> tuple[list[str], tuple[SymbolQueryFile, ...]]:
        """Recompute reachable symbols and emit non-empty file groups for the surviving roots."""
        scope_abs_path = self._scope_path
        # filter matched roots to admitted sources and enforce exact physical root for file queries
        kept_ids = {rec_id for rec_id, uri in decoded.symbol_uri_by_id.items() if uri in admitted_sources}
        norm_scope_abs = self._ls._norm_platform_path(scope_abs_path) if scope_abs_path is not None else None
        pruned_matched_root_ids: list[str] = []
        for rid in decoded.matched_root_ids:
            if rid not in kept_ids:
                continue
            if self._query.scope_kind == "file" and norm_scope_abs is not None:
                root_uri = decoded.symbol_uri_by_id[rid]
                root_abs = self._canonicalize_for_scope(admitted_sources[root_uri].absolute_path)
                if self._ls._norm_platform_path(root_abs) != norm_scope_abs:
                    dropped_locations.append(DroppedReferenceLocation(uri=root_uri, path=root_abs, reason="outside_repository"))
                    continue
            pruned_matched_root_ids.append(rid)

        roots_unchanged = len(pruned_matched_root_ids) == len(decoded.matched_root_ids) and all(
            pruned == original for pruned, original in zip(pruned_matched_root_ids, decoded.matched_root_ids, strict=False)
        )

        # reuse verified depths only when admission preserved every root and node
        view_unchanged = roots_unchanged and len(kept_ids) == len(decoded.symbols_by_id)
        if view_unchanged:
            admitted_max_rem = decoded.remaining_depths
        else:
            admitted_max_rem = self._compute_symbol_view_remaining_depths(
                pruned_matched_root_ids,
                decoded.symbols_by_id,
                max_depth=self._depth,
                allowed_ids=kept_ids,
            )

        # project surviving groups in wire order, pruning child lists while preserving None vs empty tuple
        pruned_files: list[SymbolQueryFile] = []
        for group in decoded.groups:
            snapshot = admitted_sources.get(group.uri)
            if snapshot is None:
                continue
            if view_unchanged:
                pruned_files.append(SymbolQueryFile(snapshot=snapshot, symbols=group.symbols))
                continue
            surviving_symbols: list[CatalogSymbolRecord] = []
            for rec in group.symbols:
                rem = admitted_max_rem.get(rec.id)
                if rem is None:
                    continue
                pruned_child_ids: tuple[str, ...] | None = (
                    tuple(cid for cid in (rec.child_ids or ()) if cid in admitted_max_rem) if rem > 0 else None
                )
                surviving_symbols.append(rec if pruned_child_ids == rec.child_ids else replace(rec, child_ids=pruned_child_ids))
            if surviving_symbols:
                pruned_files.append(SymbolQueryFile(snapshot=snapshot, symbols=tuple(surviving_symbols)))

        return pruned_matched_root_ids, tuple(pruned_files)
