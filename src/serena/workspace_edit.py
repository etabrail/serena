"""Workspace roots and absolute paths for an ordered edit transaction."""

# SPDX-License-Identifier: GPL-3.0-or-later

import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from serena.util.file_system import is_symlink_or_junction
from solidlsp import SolidLanguageServer, ls_types
from solidlsp.ls_utils import PathUtils
from solidlsp.mutations import DocumentTextEdit, ResourceCreate, ResourceDelete, ResourceRename, WorkspaceEditPlan


@dataclass(frozen=True)
class BoundTextEdit:
    uri: str
    abs_path: str
    edits: list[ls_types.TextEdit]


@dataclass(frozen=True)
class BoundDelete:
    uri: str
    abs_path: str
    recursive: bool
    ignore_if_not_exists: bool


@dataclass(frozen=True)
class BoundRename:
    old_uri: str
    old_abs_path: str
    new_uri: str
    new_abs_path: str
    overwrite: bool
    ignore_if_exists: bool


@dataclass(frozen=True)
class BoundCreate:
    uri: str
    abs_path: str
    overwrite: bool
    ignore_if_exists: bool


BoundOperation = BoundTextEdit | BoundDelete | BoundRename | BoundCreate


class WorkspaceEditPaths:
    """Bind operation URIs and check their paths again during simulation and application."""

    _WINDOWS_RESERVED_DEVICE_NAME_RE = re.compile(r"^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)", re.IGNORECASE)

    def __init__(self, project_root: str, lang_server: SolidLanguageServer | None) -> None:
        roots: list[str] = [os.path.realpath(project_root)]
        seen = {os.path.normcase(roots[0])}
        if lang_server is not None:
            for folder in getattr(lang_server, "_abs_workspace_folders_all", ()) or ():
                if not isinstance(folder, str):
                    continue
                resolved = os.path.realpath(folder)
                key = os.path.normcase(resolved)
                if key not in seen:
                    seen.add(key)
                    roots.append(resolved)
        self._roots = roots

    @staticmethod
    def _is_within_root(target_real: str, root_real: str) -> bool:
        try:
            Path(os.path.normcase(target_real)).relative_to(Path(os.path.normcase(root_real)))
            return True
        except ValueError:
            return False

    def resolve_uri(self, uri: str, *, resource: bool = False) -> str:
        """Resolve an edit URI under the project or an additional workspace root."""
        if not isinstance(uri, str) or not uri.lower().startswith("file://"):
            raise ValueError(f"WorkspaceEdit URI must be a canonical file:// URI, got: {uri!r}")
        parsed = urlparse(uri)
        netloc = parsed.netloc.lower()
        if netloc and netloc != "localhost":
            allowed_unc: set[str] = set()
            for root in self._roots:
                if root.startswith(("\\\\", "//")):
                    host = root.lstrip("\\/").split("\\", 1)[0].split("/", 1)[0].lower()
                    if host:
                        allowed_unc.add(host)
            if netloc not in allowed_unc:
                raise ValueError(f"WorkspaceEdit URI references unauthorized remote host {netloc!r}: {uri!r}")
        abs_path = PathUtils.uri_to_path(uri)
        return self.canonical_path(abs_path, resource=resource)

    def canonical_path(self, abs_path: str, *, resource: bool = False) -> str:
        """Keep the requested basename and protect workspace roots from resource operations."""
        if is_symlink_or_junction(abs_path):
            raise ValueError(f"Refusing workspace mutation on symbolic link: {abs_path!r}")
        if sys.platform == "win32":
            isreserved_fn = getattr(os.path, "isreserved", None)
            if callable(isreserved_fn) and isreserved_fn(abs_path):
                raise ValueError(f"Refusing workspace mutation on reserved Windows device name: {abs_path!r}")
            _drive, tail = os.path.splitdrive(abs_path)
            for comp in re.split(r"[\\/]+", tail):
                if not comp:
                    continue
                cleaned = comp.rstrip(" .")
                if cleaned and self._WINDOWS_RESERVED_DEVICE_NAME_RE.match(cleaned):
                    raise ValueError(f"Refusing workspace mutation on reserved Windows device name: {abs_path!r}")
        # Check every existing ancestor component for symlink/reparse substitution
        real_path = os.path.realpath(abs_path)
        parent_dir = os.path.dirname(abs_path) or abs_path
        parent_real = os.path.realpath(parent_dir)

        target_contained = any(self._is_within_root(real_path, root) for root in self._roots)
        parent_contained = any(self._is_within_root(parent_real, root) for root in self._roots)
        if not (target_contained and parent_contained):
            raise ValueError(f"WorkspaceEdit path {abs_path!r} (resolved {real_path!r}) escapes allowed workspace roots {self._roots!r}")

        # Reject deleting/renaming ANY allowed root OR any ancestor containing a nested workspace root
        if resource:
            for root in self._roots:
                if self._is_within_root(root, real_path):
                    raise ValueError(f"Refusing to delete or rename workspace root directory: {abs_path!r}")

        # Bind the parent directory to its canonical real path while preserving the requested
        # lexical basename (critical on case-insensitive Windows so `Foo.m -> foo.m` does not
        # collapse into a no-op `Foo.m -> Foo.m` via `os.path.realpath()`!).
        return os.path.join(parent_real, os.path.basename(abs_path))

    def bind(self, plan: WorkspaceEditPlan) -> list[BoundOperation]:
        """Bind all operations in their original order before starting the transaction."""
        ops: list[BoundOperation] = []
        for operation in plan.iter_operations():
            if isinstance(operation, DocumentTextEdit):
                abs_path = self.resolve_uri(operation.uri)
                ops.append(BoundTextEdit(uri=operation.uri, abs_path=abs_path, edits=list(operation.edits)))
            elif isinstance(operation, ResourceDelete):
                abs_path = self.resolve_uri(operation.uri, resource=True)
                ops.append(
                    BoundDelete(
                        uri=operation.uri,
                        abs_path=abs_path,
                        recursive=operation.recursive,
                        ignore_if_not_exists=operation.ignore_if_not_exists,
                    )
                )
            elif isinstance(operation, ResourceRename):
                old_abs = self.resolve_uri(operation.old_uri, resource=True)
                new_abs = self.resolve_uri(operation.new_uri, resource=True)
                ops.append(
                    BoundRename(
                        old_uri=operation.old_uri,
                        old_abs_path=old_abs,
                        new_uri=operation.new_uri,
                        new_abs_path=new_abs,
                        overwrite=operation.overwrite,
                        ignore_if_exists=operation.ignore_if_exists,
                    )
                )
            elif isinstance(operation, ResourceCreate):
                abs_path = self.resolve_uri(operation.uri, resource=True)
                ops.append(
                    BoundCreate(
                        uri=operation.uri,
                        abs_path=abs_path,
                        overwrite=operation.overwrite,
                        ignore_if_exists=operation.ignore_if_exists,
                    )
                )
            else:
                raise ValueError(f"Unhandled mutation operation: {operation!r}")
        return ops

    @staticmethod
    def reservations(ops: list[BoundOperation]) -> tuple[list[str], list[str]]:
        """Reserve both ends of each move, including descendants of chained directory moves."""
        exact_paths: list[str] = []
        dir_prefixes: list[str] = []
        for op in ops:
            if isinstance(op, BoundTextEdit | BoundCreate):
                exact_paths.append(op.abs_path)
            elif isinstance(op, BoundDelete):
                exact_paths.append(op.abs_path)
                if op.recursive or (os.path.isdir(op.abs_path) and not is_symlink_or_junction(op.abs_path)):
                    dir_prefixes.append(op.abs_path)
            elif isinstance(op, BoundRename):
                exact_paths.append(op.old_abs_path)
                exact_paths.append(op.new_abs_path)
                dir_prefixes.append(op.old_abs_path)
                dir_prefixes.append(op.new_abs_path)
        return exact_paths, dir_prefixes
