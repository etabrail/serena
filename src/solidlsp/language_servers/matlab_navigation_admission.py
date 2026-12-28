"""Project admission and source-backed entities for one MATLAB navigation response."""

# SPDX-License-Identifier: MIT

from __future__ import annotations

import os
import stat
from collections.abc import Callable
from functools import cache
from itertools import islice
from typing import TYPE_CHECKING

from solidlsp.language_servers.matlab_external_targets import MatlabExternalTargets
from solidlsp.language_servers.matlab_navigation_files import MatlabNavigationFiles, proto_err
from solidlsp.language_servers.matlab_sources import MatlabSourceViews
from solidlsp.ls import DroppedLocationReason, ResolvedWorkspacePath, SymbolBody
from solidlsp.ls_exceptions import StaleSymbolSourceError
from solidlsp.navigation import NavigationEntity, NavigationRange
from solidlsp.symbol_source import SymbolSourceSnapshot, VerifiedSourceView

if TYPE_CHECKING:
    from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer


class MatlabNavigationAdmission:
    """Bind response entities to project files and share their verified text within the request."""

    def __init__(self, language_server: MatlabLanguageServer, files: MatlabNavigationFiles, *, required_role: str | None = None) -> None:
        self._files = files
        self.external = MatlabExternalTargets(language_server)
        self._views = MatlabSourceViews(language_server)
        self._entities: dict[tuple[str, bool], NavigationEntity] = {}
        self._verified: set[str] = set()
        self.snapshots: dict[str, SymbolSourceSnapshot] = {}
        self.rejected: dict[str, DroppedLocationReason] = {}

        # share root lookups only within this response
        authorities = language_server._get_configured_unc_authorities()
        resolve_folder = cache(ResolvedWorkspacePath.resolve_folder)

        nearby = self._resolve_siblings(language_server, files, resolve_folder)

        def resolve(uri: str) -> ResolvedWorkspacePath | DroppedLocationReason:
            record = files.sources.record(uri)
            if record.authority and record.authority != "localhost" and record.authority not in authorities:
                return "outside_repository"
            if record.path in nearby:
                return nearby[record.path]
            return language_server._resolve_workspace_path(record.path, require_exists=True, resolve_folder=resolve_folder)

        # apply project rules and bind each admitted target in wire order
        paths = files.sources.resolve_paths(resolve, parallel_threshold=128 + len(nearby))
        for uri, path in zip(files.sources.uris, paths, strict=True):
            if isinstance(path, str):
                self.rejected[uri] = path
            else:
                abs_path, rel_path, reason = language_server._project_workspace_path(path)
                if reason is None and abs_path is not None and rel_path is not None:
                    self.snapshots[uri] = files.sources.admit(uri, abs_path, rel_path, resolved_path=path.resolved_path)
                    continue
                self.rejected[uri] = reason or "outside_repository"
            if required_role is not None:
                self._require_uri(uri, required_role)

    @staticmethod
    def _resolve_siblings(
        language_server: MatlabLanguageServer, files: MatlabNavigationFiles, resolve_folder: Callable[[str], str]
    ) -> dict[str, ResolvedWorkspacePath]:
        """Resolve ordinary sibling files from one Windows directory listing per response."""
        min_siblings = 16
        if os.name != "nt" or len(files.sources.uris) < min_siblings or not language_server.config.is_project_trusted:
            return {}

        # group local paths before any filesystem access
        groups: dict[str, set[str]] = {}
        for uri in files.sources.uris:
            record = files.sources.record(uri)
            if record.authority or record.path.startswith("\\\\"):
                continue
            parent, name = os.path.split(record.path)
            groups.setdefault(parent, set()).add(name)

        # check the parent first and leave reparse points and alternate spellings to the individual resolver
        paths: dict[str, ResolvedWorkspacePath] = {}
        for parent, names in groups.items():
            if len(names) < min_siblings:
                continue
            directory = language_server._resolve_workspace_path(parent, require_exists=True, resolve_folder=resolve_folder)
            if isinstance(directory, str):
                continue
            try:
                with os.scandir(directory.absolute_path) as entries:
                    # bound directory work in proportion to the number of requested files
                    for entry in islice(entries, 32 * len(names)):
                        if entry.name not in names or not entry.is_file(follow_symlinks=False):
                            continue
                        if entry.stat(follow_symlinks=False).st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                            continue
                        resolved = os.path.join(directory.resolved_path, entry.name)
                        paths[entry.path] = ResolvedWorkspacePath(entry.path, directory.folder, resolved, entry)
                        names.remove(entry.name)
                        if not names:
                            break
            except OSError:
                # a directory can permit access to individual files without listing permission
                continue
        return paths

    def _require_uri(self, uri: str, role: str) -> None:
        if uri in self.rejected:
            reason = self.rejected[uri]
            label = "outside-repository path" if reason == "outside_repository" else f"'{uri}'"
            raise ValueError(f"{role} at {label} was rejected by project admission policy ({reason}).")

    def require(self, entity_id: str, role: str) -> None:
        """Refuse the request if a required selection falls outside project policy."""
        self._require_uri(self._files.entity_uri(entity_id), role)

    def rejection(self, entity_id: str) -> DroppedLocationReason | None:
        """Return the reason for dropping an optional entity."""
        return self.rejected.get(self._files.entity_uri(entity_id))

    def optional_entity(self, entity_id: str) -> NavigationEntity | None:
        """Resolve an admitted entity without reading its body."""
        return self.entity(entity_id) if self.rejection(entity_id) is None else None

    def entity(self, entity_id: str, *, include_body: bool = False) -> NavigationEntity:
        """Resolve the entity against its own file revision, with a body only when requested."""
        key = (entity_id, include_body)
        if key in self._entities:
            return self._entities[key]

        entity = self._files.entity(entity_id)
        snapshot = self.snapshots[self._files.entity_uri(entity_id)]
        body: SymbolBody | None = None
        if include_body:
            verified_view = self._views.get(snapshot)
            ent_range = entity.range
            start_line, start_col, end_line, end_col = verified_view.resolve_analysis_range(
                ent_range.start.line,
                ent_range.start.character,
                ent_range.end.line,
                ent_range.end.character,
            )
            body = SymbolBody(verified_view.analysis_lines, start_line, start_col, end_line, end_col)

        self._entities[key] = NavigationEntity(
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
        return self._entities[key]

    def verified_entity(self, entity_id: str, method: str, context: str) -> tuple[NavigationEntity, VerifiedSourceView]:
        """Check both UTF-16 ranges before exposing a local call target."""
        entity = self.entity(entity_id)
        view = self._views.get(entity.source_snapshot)
        if entity_id not in self._verified:
            self.validate_range(view, entity.range, method, f"{context}.range")
            self.validate_range(view, entity.selection_range, method, f"{context}.selectionRange")
            self._verified.add(entity_id)
        return entity, view

    @staticmethod
    def validate_range(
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
            raise proto_err(method, f"{ctx} has invalid UTF-16 boundaries: {exc}") from exc
