# SPDX-License-Identifier: GPL-3.0-or-later
"""Incremental source discovery for local Windows workspaces."""

import logging
import os
import stat
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING

from serena.ls_manager import (
    LanguageServerFileChangeEventDetector,
    LanguageServerFileChangeNotifier,
    _TrackedSourceFile,
)
from serena.lsp.lsp_backend import configured_language_servers_context
from serena.ntfs import NtfsJournal, NtfsSourceGuards
from serena.util.file_system import is_symlink_or_junction
from serena.workspace_read import WorkspaceRead, WorkspaceReadCache
from solidlsp import SolidLanguageServer
from solidlsp.ls_config import LanguageServerId
from solidlsp.ls_utils import PathUtils
from solidlsp.lsp_protocol_handler.lsp_types import FileChangeType

if TYPE_CHECKING:
    from serena.project import Project

log = logging.getLogger(__name__)


@dataclass
class SyncWork:
    """Aggregate cost of one synchronization. No journal paths are retained."""

    entries: int = 0
    listings: int = 0
    listed_names: int = 0
    directories: int = 0
    links: int = 0
    uncertain: int = 0
    reserved: int = 0
    rechecks: int = 0
    records: int = 0
    journal_bytes: int = 0
    scans: int = 0
    recovery: str | None = None


@dataclass(frozen=True)
class _Root:
    path: Path
    owners: tuple[SolidLanguageServer, ...] = ()


@dataclass(eq=False)
class _Entry:
    """One logical path. Several entries can refer to the same physical object."""

    root: _Root
    parent: "_Entry | None"
    path: Path
    resolved: Path
    device: int
    number: int
    link: bool
    directory: bool
    source: _TrackedSourceFile | None = None
    tracking_key: str | None = None
    children: dict[str, "_Entry"] = field(default_factory=dict)
    matlab_names: dict[str, int] | None = None
    active: bool = True


@dataclass
class _Volume:
    journal: NtfsJournal | None
    references: dict[int, set[_Entry]] = field(default_factory=lambda: defaultdict(set))
    boundaries: set[_Entry] = field(default_factory=set)
    acknowledged: dict[str, int] = field(default_factory=dict)
    guards: NtfsSourceGuards | None = None
    observations: set[_Entry] = field(default_factory=set)

    def close(self) -> None:
        if self.guards is not None:
            self.guards.close()
        if self.journal is not None:
            self.journal.close()


class _HeldContents:
    """Last observed contents of the sources that are open elsewhere.

    NTFS does not record a repeated write through the same handle, and the writer can restore the modification time.
    Only the contents reveal such a write.
    """

    _LIMIT = 64 << 20
    """the maximum number of bytes retained across all files"""

    def __init__(self) -> None:
        self._contents: dict[str, bytes | None] = {}
        self._size = 0

    def clear(self) -> None:
        self._contents.clear()
        self._size = 0

    def forget(self, key: str) -> None:
        self._size -= len(self._contents.pop(key, None) or b"")

    def observe(self, key: str, path: Path, held: bool) -> bool:
        """Compare a file with its previous observation, up to and including the first one after its last close.

        A file exceeding the limit counts as changed in every comparison.
        A held file that nobody can read counts as changed once it becomes readable.

        :param key: the tracking key
        :param path: the resolved path
        :param held: whether the file is still open elsewhere, determined before this call
        :return: whether the contents may have changed since the previous observation
        """
        known = key in self._contents
        if not known and not held:
            return False
        previous = self._contents.get(key)
        self.forget(key)

        content: bytes | None = None
        readable = True
        try:
            content = NtfsJournal.contents(path, self._LIMIT - self._size)
        except OSError:
            readable = False
        if held:
            self._contents[key] = content
            self._size += len(content or b"")
        return known and (readable or not held) and (content is None or content != previous)


class WorkspaceChangeDetector(LanguageServerFileChangeEventDetector):
    """Reconcile the changed part of a workspace under the notifier's poll lock."""

    def __init__(self, project: "Project", notifier: LanguageServerFileChangeNotifier) -> None:
        self._project = project
        self._notifier = notifier
        self._roots: dict[Path, _Root] = {}
        self._volumes: dict[tuple[str, int], _Volume] = {}
        self._paths: dict[Path, set[_Entry]] = defaultdict(set)
        self._candidates: dict[str, set[_Entry]] = defaultdict(set)
        self._baseline: dict[str, _TrackedSourceFile] = {}
        self._dirty: set[str] = set()
        self._writes: set[str] = set()
        self._held = _HeldContents()
        self._reads = WorkspaceReadCache(Path(project.project_root))
        self._creations: dict[_Entry, int] = {}
        self._check: set[_Entry] = set()
        self._match_shebang = False
        self._matlab = False
        self._namespace_changed = False
        self._matlab_paths_changed = False
        self._unguarded: set[str] = set()
        self._missing: set[tuple[_Entry | None, Path]] = set()
        self._blocked: set[Path] = set()
        self._initialized = False
        self._reset = False
        self._trusted = project.is_trusted()
        self.work = SyncWork()

    def close(self) -> None:
        self._release_index()
        self._roots.clear()
        self._baseline.clear()
        self._dirty.clear()
        self._writes.clear()
        self._held.clear()
        self._unguarded.clear()
        self._initialized = False

    def _release_index(self) -> None:
        for volume in self._volumes.values():
            volume.close()
        self._volumes.clear()
        self._clear_entries()

    def _clear_entries(self) -> None:
        self._reads.reset()
        self._creations.clear()
        self._paths.clear()
        self._check.clear()
        self._missing.clear()
        self._blocked.clear()
        self._candidates.clear()

    def reset_baseline(self) -> None:
        self._reset = True

    def _configured_roots(self, servers: Sequence[SolidLanguageServer]) -> dict[Path, _Root]:
        path = Path(self._project.project_root)
        external = self._notifier._build_external_roots_to_servers(path.resolve(), servers)
        return {path: _Root(path), **{p: _Root(p, tuple(owners)) for p, owners in external.values()}}

    def _eligible(self, root: _Root, path: Path, directory: bool) -> bool:
        if root.owners:
            if directory:
                return not all(s.is_ignored_dirname(path.name) for s in root.owners)
            return any(s.get_source_fn_matcher().is_watched_file(str(path)) for s in root.owners)
        return not self._project._is_ignored_relative_path(str(path.relative_to(root.path)), is_file=not directory)

    def _watch_script(self, root: _Root, path: Path) -> bool:
        """An edit can turn an extensionless file into a source script without renaming it."""
        if not self._match_shebang or os.path.splitext(path.name)[1]:
            return False
        return bool(root.owners) or not self._project._is_ignored_relative_path(
            str(path.relative_to(root.path)), is_file=True, ignore_non_source_files=False
        )

    def _add(self, root: _Root, parent: _Entry | None, path: Path, *, directory_hint: bool | None = None) -> None:
        # Use directory attributes to skip ordinary ignored names before opening them.
        if parent is not None and self._notifier._is_staging_name(path.name):
            return
        eligible = directory_hint is not None and self._eligible(root, path, directory_hint)
        if directory_hint is not None and not eligible and (directory_hint or not self._watch_script(root, path)):
            return
        link = False
        try:
            link = directory_hint is None and is_symlink_or_junction(path)
            if parent is not None and link and not self._trusted:
                return
            resolved = path.resolve(strict=True) if parent is None or link else parent.resolved / path.name
            info = resolved.stat()
        except PermissionError:
            if parent is None and not root.owners:
                raise
            self._defer(parent, path)
            return
        except (OSError, RuntimeError):
            if parent is None or link or os.path.lexists(path):
                self._missing.add((parent, path))
            return
        directory = stat.S_ISDIR(info.st_mode)
        if parent is not None and directory_hint != directory:
            eligible = self._eligible(root, path, directory)
            if not eligible and (directory or not self._watch_script(root, path)):
                if link:
                    self._missing.add((parent, path))
                return
        if directory and link:
            ancestor = parent
            while ancestor is not None:
                if (ancestor.device, ancestor.number) == (info.st_dev, info.st_ino):
                    self._missing.add((parent, path))
                    return
                ancestor = ancestor.parent
        if not directory and not stat.S_ISREG(info.st_mode):
            return

        # establish coverage before walking a new volume. The first poll replays overlapping writes.
        volume_key = NtfsJournal.volume_key(resolved, info.st_dev)
        if volume_key not in self._volumes:
            self._volumes[volume_key] = _Volume(NtfsJournal.open(resolved))
        volume = self._volumes[volume_key]
        entry = _Entry(root, parent, path, resolved, info.st_dev, info.st_ino, link, directory)
        if parent is None or link:
            volume.boundaries.add(entry)
            self._check.add(entry)
        if parent is not None:
            parent.children[path.name] = entry
        self._paths[path].add(entry)
        volume.references[entry.number].add(entry)
        self.work.entries += 1
        if directory:
            self.work.directories += 1
            try:
                self._walk(entry)
            except PermissionError:
                if parent is None and not root.owners:
                    raise
                self._remove(entry)
                self._defer(parent, path)
            except (FileNotFoundError, NotADirectoryError):
                self._remove(entry)
                self._missing.add((parent, path))
            return

        # a stream already open at discovery may coalesce further writes until its last close.
        key = self._notifier.tracking_key(path, resolved)
        previous = self._baseline.get(key)
        signature = (info.st_mtime_ns, info.st_size)
        observed_write = previous is not None and previous.identity == (entry.device, entry.number) and previous.stat_sig != signature
        if self._matlab and eligible and volume.journal is not None and path.suffix.lower() in (".m", ".p"):
            if volume.guards is None:
                volume.guards = NtfsSourceGuards()
            volume.observations.add(entry)
        elif volume.journal is not None:
            held = not volume.journal.is_unshared(resolved)
            if held:
                self.work.uncertain += 1
                self._check.add(entry)
            if eligible and self._held.observe(key, resolved, held):
                self._writes.add(key)
            if held and (observed_write or key in self._writes):
                volume.journal.expect_summary(entry.number)
        if not eligible:
            return
        relative = PathUtils.get_relative_path(str(path), self._project.project_root)
        entry.source = _TrackedSourceFile(
            resolved,
            path,
            relative if relative is not None else str(path),
            path.name,
            not root.owners,
            root.path if root.owners else None,
            signature,
            (entry.device, entry.number),
        )
        # keep the original key if the configured languages change before removal
        entry.tracking_key = key
        self._reads.track(path)
        self._candidates[key].add(entry)
        self._dirty.add(key)

    def _defer(self, parent: _Entry | None, path: Path) -> None:
        """Retry an inaccessible path without reporting its previous contents as deleted."""
        self._blocked.add(path)
        self._missing.add((parent, path))

    # MATLAB can resolve directories and non-source competitors that the source index omits.
    _MATLAB_COMPETITORS = (".p", ".mexw64", ".mlx", ".slx", ".mdl", ".sfx", ".mlapp")

    def _walk(self, entry: _Entry) -> None:
        self.work.listings += 1
        if self._matlab:
            entry.matlab_names = {}
        # A partial enumeration must not turn unseen entries into deletions.
        with os.scandir(entry.path) as children:
            for child in children:
                self.work.listed_names += 1
                directory = None if is_symlink_or_junction(child) else child.is_dir(follow_symlinks=False)
                if entry.matlab_names is not None and (directory is not False or child.name.lower().endswith(self._MATLAB_COMPETITORS)):
                    entry.matlab_names[child.name] = child.inode()
                self._add(entry.root, entry, entry.path / child.name, directory_hint=directory)

    def _remove(self, entry: _Entry) -> None:
        for child in list(entry.children.values()):
            self._remove(child)
        if entry.parent is not None:
            del entry.parent.children[entry.path.name]
        entry.active = False
        self._check.discard(entry)
        volume = self._volumes[NtfsJournal.volume_key(entry.resolved, entry.device)]
        volume.boundaries.discard(entry)
        volume.references[entry.number].remove(entry)
        volume.observations.discard(entry)
        if not volume.references[entry.number]:
            del volume.references[entry.number]
            if volume.guards is not None:
                volume.guards.retire(entry.number)
        self._paths[entry.path].remove(entry)
        if not self._paths[entry.path]:
            del self._paths[entry.path]
        if entry.tracking_key is not None:
            self._reads.discard(entry.path)
            key = entry.tracking_key
            self._candidates[key].remove(entry)
            if not self._candidates[key]:
                del self._candidates[key]
            self._dirty.add(key)

    def _replace(self, entry: _Entry) -> None:
        self._remove(entry)
        self._add(entry.root, entry.parent, entry.path)

    def _refresh(self, entry: _Entry) -> None:
        if not entry.active:
            return
        if entry.directory:
            try:
                resolved = entry.path.resolve(strict=True)
                info = resolved.stat()
                if (
                    resolved == entry.resolved
                    and (info.st_dev, info.st_ino) == (entry.device, entry.number)
                    and (entry.parent is None or entry.link == is_symlink_or_junction(entry.path))
                ):
                    return
            except (OSError, RuntimeError):
                pass
        self._replace(entry)

    def _add_requested_child(self, folder: _Entry, number: int) -> bool:
        """Match a single closed creation to the first new component of the requested path."""
        read = WorkspaceRead.current(self._project)
        if read is None or folder.link or folder.root.owners or not read.path.is_relative_to(folder.path):
            return False
        parts = read.path.relative_to(folder.path).parts
        if not parts or ".." in parts or parts[0] in folder.children:
            return False

        # confirm spelling and identity without enumerating siblings
        child = folder.path / parts[0]
        try:
            info = child.lstat()
            if (
                (info.st_dev, info.st_ino) != (folder.device, number)
                or info.st_nlink != 1
                or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or str(child.resolve(strict=True)) != str(child)
            ):
                return False
        except (OSError, RuntimeError):
            return False
        if folder.matlab_names is not None and (stat.S_ISDIR(info.st_mode) or child.name.lower().endswith(self._MATLAB_COMPETITORS)):
            folder.matlab_names[child.name] = number
            self._matlab_paths_changed = True
        self._add(folder.root, folder, child)
        return True

    def _relist(self, folder: _Entry) -> None:
        """Reconcile names in one affected parent without descending into unchanged subtrees."""
        if not folder.active or not folder.directory:
            return
        creation = self._creations.get(folder)
        if creation is not None and self._add_requested_child(folder, creation):
            return
        self.work.listings += 1
        try:
            names = NtfsJournal.children(folder.path)
        except OSError:
            self._matlab_paths_changed = True
            self._replace(folder)
            return
        self.work.listed_names += len(names)
        if folder.matlab_names is not None:
            special = stat.FILE_ATTRIBUTE_DIRECTORY | stat.FILE_ATTRIBUTE_REPARSE_POINT
            visible = {
                name: number
                for name, (number, attributes) in names.items()
                if attributes & special or name.lower().endswith(self._MATLAB_COMPETITORS)
            }
            self._matlab_paths_changed |= visible != folder.matlab_names
            folder.matlab_names = visible
        for name, child in list(folder.children.items()):
            if name not in names or (not child.link and names[name][0] != child.number):
                self._remove(child)
        for name in names.keys() - folder.children.keys():
            attributes = names[name][1]
            directory = None if attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT else bool(attributes & stat.FILE_ATTRIBUTE_DIRECTORY)
            self._add(folder.root, folder, folder.path / name, directory_hint=directory)

    def _read_changes(self) -> tuple[set[_Entry], set[_Entry], set[_Entry]]:
        self._creations.clear()
        self._namespace_changed = False
        self._matlab_paths_changed = False
        # Freeze each volume interval against the identities in the previous index.
        check = self._check.copy()
        self.work.rechecks = len(check)
        parents: set[_Entry] = set()
        scans: set[_Entry] = set()
        for volume in self._volumes.values():
            if volume.journal is None:
                scans.update(volume.boundaries)
                self.work.recovery = "unsupported storage"
                continue
            if volume.guards is not None:
                for number in volume.guards.drain():
                    for source in volume.references.get(number, ()):
                        check.add(source)
                        if source.tracking_key is not None:
                            self._writes.add(source.tracking_key)
            changes = volume.journal.read(volume.references.keys(), after_edit=bool(volume.acknowledged))
            self._namespace_changed |= bool(changes.directories or changes.recovery)
            self._matlab_paths_changed |= bool(changes.recovery)
            acknowledged, volume.acknowledged = volume.acknowledged, {}
            self.work.records += changes.records
            self.work.journal_bytes += changes.distance
            if changes.recovery:
                self.work.recovery = changes.recovery
                scans.update(volume.boundaries)
                if not changes.continued:
                    # a scan cannot detect lost writes that preserved size and modification time
                    for entries in volume.references.values():
                        for entry in entries:
                            if entry.tracking_key is not None:
                                self._writes.add(entry.tracking_key)
                continue
            for number in changes.files:
                check.update(volume.references[number])
            for number, position in changes.writes.items():
                for entry in volume.references[number]:
                    key = entry.tracking_key
                    if key is None:
                        continue
                    if position >= acknowledged.get(key, 0):
                        self._writes.add(key)
            for number in changes.directories:
                parents.update(volume.references[number])
                creation = changes.creations.get(number)
                if creation is not None and creation[1] and len(volume.references[number]) == 1:
                    self._creations[next(iter(volume.references[number]))] = creation[0]

        return scans, check, parents

    def _collect(self) -> None:
        scans, check, parents = self._read_changes()
        # repair a gap against the old view. Other volumes keep their cursors.
        missing, self._missing = self._missing, set()
        for entry in sorted(scans | check | parents, key=lambda item: len(item.path.parts)):
            if not entry.active:
                continue
            if entry.link:
                self.work.links += 1
            if entry in scans:
                self.work.scans += 1
                self._replace(entry)
            else:
                if entry in check:
                    self._refresh(entry)
                if entry in parents:
                    self._relist(entry)
        for parent, path in missing:
            if parent is None:
                self._add(self._roots[path], None, path)
            elif parent.active and path.name not in parent.children:
                self._add(parent.root, parent, path)

    def _close_unused_volumes(self) -> None:
        for device, volume in tuple(self._volumes.items()):
            if not volume.references:
                volume.close()
                del self._volumes[device]

    def _seed(self, roots: dict[Path, _Root], servers: Sequence[SolidLanguageServer]) -> None:
        # Capture pending writes before rebuilding. Keep the sampled cursors for saves during the walk.
        self._read_changes()
        for device, volume in tuple(self._volumes.items()):
            if volume.journal is None:
                del self._volumes[device]
            else:
                volume.references.clear()
                volume.boundaries.clear()
                volume.observations.clear()
                if volume.guards is not None:
                    volume.guards.reset()
        self._clear_entries()
        self._matlab = any(server.ls_id == LanguageServerId.MATLAB for server in servers)
        self._match_shebang = any(s.get_source_fn_matcher().shebang_interpreters for s in servers if hasattr(s, "get_source_fn_matcher"))
        self._dirty.update(self._baseline)
        self._roots = roots
        self._trusted = self._project.is_trusted()
        for root in roots.values():
            self.work.scans += 1
            self._add(root, None, root.path)

    def _observe_guarded_sources(self) -> None:
        """Install coverage before sampling the baseline or delivering changes."""
        for volume in self._volumes.values():
            if volume.guards is None:
                continue
            failed = volume.guards.reconcile({e.number: e.resolved for e in volume.observations})
            for entry in volume.observations:
                key = entry.tracking_key
                assert key is not None and entry.source is not None

                # a server can read an intermediate version even if the writer restores the original bytes
                if key in self._unguarded:
                    self._writes.add(key)
                if entry.number not in failed:
                    try:
                        info = entry.resolved.stat()
                    except OSError:
                        pass
                    else:
                        if (info.st_dev, info.st_ino) == entry.source.identity:
                            entry.source = replace(entry.source, stat_sig=(info.st_mtime_ns, info.st_size))
                            self._unguarded.discard(key)
                            continue
                self.work.uncertain += 1
                self._check.add(entry)
                self._unguarded.add(key)
                self._writes.add(key)
            volume.observations.clear()

    def _commit(
        self, servers: Sequence[SolidLanguageServer], *, acknowledge: bool = False
    ) -> list[tuple[_TrackedSourceFile, FileChangeType]]:
        self._observe_guarded_sources()
        events: list[tuple[_TrackedSourceFile, FileChangeType]] = []
        aliases: dict[Path, _TrackedSourceFile] = {}
        updates: dict[str, _TrackedSourceFile | None] = {}
        for key in self._dirty:
            previous = self._baseline.get(key)
            if previous is not None and self._blocked and any(previous.lexical_path.is_relative_to(path) for path in self._blocked):
                continue
            current = None
            for candidate in self._candidates.get(key, ()):
                source = candidate.source
                if source is None:
                    continue
                if not acknowledge and source.lexical_path != source.resolved_path:
                    aliases[source.lexical_path] = source
                if self._notifier._should_prefer_tracked_candidate(current, source):
                    current = source
            if not acknowledge:
                if any(self._notifier.is_reserved(s, item) for s in servers for item in (current, previous) if item is not None):
                    self.work.reserved += 1
                    continue
                diff = self._notifier.compare_entries(previous, current)
                if not diff and current and previous and key in self._writes:
                    diff = [(replace(current, reload=True), FileChangeType.Changed)]
                events.extend(diff)
            updates[key] = current

        # invalidate competing names even when a source save shares this poll
        if self._matlab and not acknowledge and (self._matlab_paths_changed or (self._namespace_changed and not events)):
            for server in servers:
                server.notify_workspace_namespace_changed()
        self._notifier.record_changes(events, servers, aliases)
        for key, current in updates.items():
            self._writes.discard(key)
            if current is None:
                self._baseline.pop(key, None)
                self._held.forget(key)
                self._unguarded.discard(key)
            else:
                self._baseline[key] = current
            self._dirty.remove(key)
        # publish after delivery has been queued, even when another consumer initiated the poll
        session = self._read_session(servers)
        revision = self._reads.publish(session, bool(updates) or acknowledge or self._namespace_changed)
        read = WorkspaceRead.current(self._project)
        if read is not None and session is not None and not acknowledge:
            read.bind(servers[0], session, self._reads, revision)
        return events

    def _read_session(self, servers: Sequence[SolidLanguageServer]) -> object | None:
        """Permit reuse only for one fully observed root and one recipient with no pending edits."""
        if (
            len(servers) != 1
            or not self._trusted
            or len(self._roots) != 1
            or len(self._volumes) != 1
            or len(self._check) != 1
            or self._dirty
            or self._missing
            or self._blocked
            or self.work.recovery
            or self._reset
            or self.work.uncertain
            or self.work.reserved
        ):
            return None
        root = next(iter(self._check))
        volume = next(iter(self._volumes.values()))
        if root.parent is not None or str(root.path) != str(root.resolved) or volume.journal is None or len(volume.boundaries) != 1:
            return None
        if volume.guards is not None and not volume.guards.unchanged():
            return None
        server = servers[0]
        if isinstance(server, SolidLanguageServer) and list(server.file_event_recipients()) == [server]:
            return server.workspace_read_session()
        return None

    def detect_events(self, configured_servers: Sequence[SolidLanguageServer]) -> list[tuple[_TrackedSourceFile, FileChangeType]]:
        self.work = SyncWork()
        roots = self._configured_roots(configured_servers)
        with configured_language_servers_context(configured_servers):
            try:
                blocked, self._blocked = self._blocked, set()
                if not self._initialized or self._reset or roots != self._roots or self._trusted != self._project.is_trusted():
                    self._seed(roots, configured_servers)
                else:
                    self._collect()
                for path in self._blocked - blocked:
                    log.warning("Cannot access %s. Workspace synchronization will retry this path.", path)
                self._close_unused_volumes()
                events = self._commit(configured_servers, acknowledge=not self._initialized)
                self._initialized = True
                self._reset = False
                return events
            except BaseException:
                # a cancelled pass may have consumed records without committing its results.
                self._reset = True
                raise

    def update_paths(
        self,
        paths: Sequence[Path | str],
        servers: Sequence[SolidLanguageServer],
        observations: Sequence[tuple[_TrackedSourceFile, FileChangeType]] = (),
    ) -> None:
        """Acknowledge only the paths included in an explicit edit. Leave the journal cursor alone."""
        if not self._initialized:
            return
        pending, self._dirty = self._dirty, set()
        for volume in self._volumes.values():
            if volume.guards is not None:
                for number in volume.guards.drain():
                    for entry in volume.references.get(number, ()):
                        if entry.tracking_key is not None:
                            self._writes.add(entry.tracking_key)
                            self._check.add(entry)
        boundaries = {dev: v.journal.boundary() for dev, v in self._volumes.items() if v.journal}
        acknowledged: set[str] = set()
        case_cache: dict[str, set[str]] = {}
        with configured_language_servers_context(servers):
            try:
                for path in sorted(map(Path, paths), key=lambda item: len(item.parts)):
                    acknowledged.add(self._notifier.tracking_key(path, path.resolve()))
                    for entry in list(self._paths.get(path, ())):
                        if entry.active:
                            # An edit may name Main.py as main.py on a case-insensitive volume.
                            if str(path) != str(entry.path) and self._notifier._exact_case_lexists(entry.path, _dir_cache=case_cache):
                                path = entry.path
                            if entry.tracking_key is not None:
                                acknowledged.add(entry.tracking_key)
                            self._remove(entry)
                    for ancestor in path.parents:
                        if ancestor in self._paths:
                            for parent in list(self._paths[ancestor]):
                                child = ancestor / path.relative_to(ancestor).parts[0]
                                if (
                                    parent.directory
                                    and child.name not in parent.children
                                    and self._notifier._exact_case_lexists(child, _dir_cache=case_cache)
                                ):
                                    self._add(parent.root, parent, child)
                            break

                # refresh the winning path even when the edit used another alias
                for key in acknowledged:
                    for candidate in tuple(self._candidates.get(key, ())):
                        if candidate.active and (
                            candidate.path != candidate.resolved or key not in self._dirty or len(self._candidates[key]) > 1
                        ):
                            self._refresh(candidate)

                # a new parent may also contain files created by an independent writer
                pending.update(self._dirty - acknowledged)
                self._dirty.intersection_update(acknowledged)
                for key in self._dirty:
                    for candidate in self._candidates.get(key, ()):
                        volume_key = NtfsJournal.volume_key(candidate.resolved, candidate.device)
                        if volume_key in boundaries:
                            self._volumes[volume_key].acknowledged[key] = boundaries[volume_key]
                self._commit(servers, acknowledge=True)
                pending.update(self._retain_reported_versions(self._baseline, observations))
            except BaseException:
                self._reset = True
                raise
            finally:
                self._dirty.update(pending)
