"""Source revision records for MATLAB symbol queries, navigation and field analysis."""

# SPDX-License-Identifier: MIT

from __future__ import annotations

import os
import re
import stat
import sys
from collections.abc import Callable, Collection, Iterable, KeysView
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import cache, lru_cache
from itertools import islice
from typing import TYPE_CHECKING, Any, TypeVar, cast
from urllib.parse import unquote, urlsplit

from solidlsp.ls import ResolvedWorkspacePath
from solidlsp.ls_exceptions import SolidLSPException, StaleSymbolSourceError
from solidlsp.ls_utils import PathUtils
from solidlsp.symbol_source import (
    DiskSourceEvidence,
    OpenSourceEvidence,
    SymbolSourceEvidence,
    SymbolSourceSnapshot,
    SymbolSourceVerifier,
    VerifiedSourceView,
)

if TYPE_CHECKING:
    from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer
    from solidlsp.ls import SymbolQueryFile


_T = TypeVar("_T")
_M_FILE = re.compile(r"[A-Za-z][A-Za-z0-9_]*\.m")


@dataclass(frozen=True, slots=True)
class _SourceLocation:
    """Lexical file identity independent of admission and revision evidence."""

    prefix: str
    authority: str
    key: str
    # None means the comparison key already has the original suffix spelling.
    suffix: str | None = ""

    @property
    def path(self) -> str:
        suffix = self.suffix if self.suffix is not None else self.key[len(self.prefix) :]
        return self.prefix + suffix


@dataclass(frozen=True, slots=True)
class _SourceFolder:
    """A checked Windows folder split at its first trailing package component."""

    root: str
    key: str
    packages: str = ""


@dataclass(frozen=True, slots=True)
class _SourceRecord:
    """The lexical path and revision supplied for one file in a response."""

    path: str
    authority: str
    evidence: SymbolSourceEvidence


class MatlabSourceTable:
    """Bind the source records of one response to unique admitted files."""

    _DRIVE_URI = re.compile(r"^file:///[A-Za-z](?::|%3[aA])/")
    _PACKAGE = re.compile(r"(?:\+|%2[bB])([A-Za-z][A-Za-z0-9_]*)")
    _OPEN_KEYS = frozenset({"uri", "lifecycleState", "openVersion", "textUtf8Sha256"})
    _CLOSED_KEYS = frozenset({"uri", "lifecycleState", "rawByteSha256"})

    @staticmethod
    def file_key(uri: str) -> str:
        """Return a lexical file identity without opening or resolving the path."""
        return MatlabSourceTable._path_key(PathUtils.uri_to_path(uri))

    @staticmethod
    def _path_key(path: str) -> str:
        return os.path.normcase(os.path.normpath(path))

    @classmethod
    def checked_file_key(cls, uri: str) -> str:
        """Reject paths that can change file identity during URI decoding."""
        return cls._checked_location(uri).key

    @classmethod
    def _checked_location(cls, uri: str) -> _SourceLocation:
        # bypass the cache when a Windows URI can depend on the current drive
        if os.name == "nt" and not cls._DRIVE_URI.match(uri):
            return cls._parse_location(uri)
        return cls._absolute_location(uri)

    @staticmethod
    @lru_cache(maxsize=4096)
    def _absolute_location(uri: str) -> _SourceLocation:
        # reuse the decoded folder for ordinary M-files on an absolute Windows drive
        if os.name == "nt":
            parent, _, name = uri.rpartition("/")
            if _M_FILE.fullmatch(name):
                folder = MatlabSourceTable._folder_prefix(parent)
                key = folder.key + os.path.normcase(name)
                suffix = folder.packages + name
                spelling = None if key[len(folder.root) :] == suffix else suffix
                return _SourceLocation(folder.root, "", key, spelling)
        return MatlabSourceTable._parse_location(uri)

    @staticmethod
    @lru_cache(maxsize=64)
    def _folder_prefix(parent: str) -> _SourceFolder:
        """Return a checked lexical directory with one trailing separator."""
        root, _, package = parent.rpartition("/")
        match = MatlabSourceTable._PACKAGE.fullmatch(package)
        if match:
            folder = MatlabSourceTable._folder_prefix(root)
            suffix = f"+{match[1]}\\"
            return _SourceFolder(folder.root, folder.key + os.path.normcase(suffix), folder.packages + suffix)

        folder = MatlabSourceTable._parse_location(parent + "/")
        return _SourceFolder(os.path.join(folder.path, ""), os.path.join(folder.key, ""))

    @classmethod
    def _parse_location(cls, uri: str) -> _SourceLocation:
        """Validate the file URI and derive its lexical path, authority and comparison key."""
        if not uri.lower().startswith("file://"):
            raise ValueError("expected a file:// URI")
        if re.search(r"[\x00-\x1f\x7f]|%(?![0-9a-fA-F]{2})|%2[fF]", uri):
            raise ValueError("invalid character, escape or encoded separator in file URI")
        parsed = urlsplit(uri)
        path = parsed.path
        if not path.startswith("/") or path == "/" or path.startswith("//") or "?" in uri or "#" in uri:
            raise ValueError("expected an absolute file URI without a query or fragment")
        decoded = unquote(uri, errors="strict")
        if "\\" in decoded or re.search(r"[\x00-\x1f\x7f]", decoded) or ".." in decoded.split("/"):
            raise ValueError("invalid file URI path")
        local = PathUtils.uri_to_path(uri)
        return _SourceLocation(local, parsed.netloc.lower(), cls._path_key(local))

    @classmethod
    def validate_files(cls, files: Iterable[SymbolQueryFile]) -> None:
        """Check the file bindings of supplied query groups before displaying metadata or reading bodies."""
        seen: set[str] = set()
        for group in files:
            snapshot = group.snapshot
            try:
                uri_key = cls.checked_file_key(snapshot.uri)
                abs_key = os.path.normcase(os.path.normpath(snapshot.absolute_path))
                key = cls._local_key(snapshot.absolute_path)
                if uri_key != abs_key:
                    uri_local_key = cls._local_key(PathUtils.uri_to_path(snapshot.uri))
                    if uri_local_key != key:
                        raise ValueError("source path does not match the admitted URI")
            except (ValueError, OSError) as exc:
                raise StaleSymbolSourceError(f"Invalid source snapshot for {snapshot.uri!r}: {exc}") from exc
            if key in seen:
                raise StaleSymbolSourceError(f"Multiple source snapshots for the same file {snapshot.uri!r}.")
            seen.add(key)

    def __init__(
        self,
        raw_sources: object,
        method: str,
        source: SymbolSourceSnapshot | None = None,
        *,
        sources: Collection[SymbolSourceSnapshot] | None = None,
    ) -> None:
        if source is not None and sources is not None:
            raise ValueError("Pass either 'source' or 'sources', not both.")
        submitted = tuple(sources) if sources is not None else ((source,) if source is not None else ())
        self._method = method
        self._records = self._decode(raw_sources, method, submitted)
        self._submitted = submitted
        self._admitted_keys: set[str] = set()
        self._submitted_by_local_key: dict[str, SymbolSourceSnapshot] | None = None

    @property
    def uris(self) -> KeysView[str]:
        """Exact wire identities for coverage checks before project filtering."""
        return self._records.keys()

    def resolve_paths(self, resolve: Callable[[str], _T], *, parallel_threshold: int) -> list[_T]:
        """Resolve paths in ordered batches for one response."""
        uris = list(self.uris)
        if os.name != "nt" or len(uris) < parallel_threshold:
            return [resolve(uri) for uri in uris]

        # overlap Windows path lookups while preserving the order of files and diagnostics
        def resolve_batch(batch: list[str]) -> list[_T]:
            return [resolve(uri) for uri in batch]

        workers = 4
        size = (len(uris) + workers - 1) // workers
        batches = (uris[i : i + size] for i in range(0, len(uris), size))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            return [item for batch in pool.map(resolve_batch, batches) for item in batch]

    def record(self, uri: str) -> _SourceRecord:
        """Return the decoded source before project admission."""
        return self._records[uri]

    @staticmethod
    def _local_key(absolute_path: str) -> str:
        """Resolve workspace aliases only for paths admitted by the project."""
        return os.path.normcase(os.path.realpath(absolute_path))

    def admit(self, uri: str, absolute_path: str, relative_path: str, *, resolved_path: str | None = None) -> SymbolSourceSnapshot:
        """Bind a record to the file resolved during project admission."""
        evidence = self._records[uri].evidence
        key = self._local_key(absolute_path) if resolved_path is None else os.path.normcase(resolved_path)
        if key in self._admitted_keys:
            raise SolidLSPException(f"Invalid {self._method} response: duplicate source for one workspace file.")
        if self._submitted:
            if self._submitted_by_local_key is None:
                self._submitted_by_local_key = {self._local_key(s.absolute_path): s for s in self._submitted}
            submitted_match = self._submitted_by_local_key.get(key)
            if submitted_match is not None and evidence != submitted_match.evidence:
                raise SolidLSPException(f"Invalid {self._method} response: source evidence does not match the submitted revision.")
        self._admitted_keys.add(key)
        return SymbolSourceSnapshot(uri=uri, absolute_path=absolute_path, relative_path=relative_path, evidence=evidence)

    @classmethod
    def _evidence(cls, item: dict[str, Any]) -> SymbolSourceEvidence:
        if item.get("lifecycleState") == "open" and item.keys() == cls._OPEN_KEYS:
            return OpenSourceEvidence(open_version=item["openVersion"], text_utf8_sha256=item["textUtf8Sha256"])
        if item.get("lifecycleState") == "closed" and item.keys() == cls._CLOSED_KEYS:
            return DiskSourceEvidence(raw_byte_sha256=item["rawByteSha256"])
        raise ValueError("expected exactly the fields for an open or closed source record")

    @classmethod
    def _decode(
        cls,
        raw_sources: object,
        method: str,
        submitted: tuple[SymbolSourceSnapshot, ...],
    ) -> dict[str, _SourceRecord]:
        """Check record shape, unique file identities and all submitted revisions."""
        if not isinstance(raw_sources, list):
            raise SolidLSPException(f"Invalid {method} response: 'sources' must be a list.")

        requested_by_key = {cls.file_key(s.uri): s for s in submitted}
        parsed: dict[str, _SourceRecord] = {}
        seen: set[str] = set()
        for idx, raw in enumerate(raw_sources):
            try:
                if not isinstance(raw, dict):
                    raise ValueError("expected a source record")
                item = cast(dict[str, Any], raw)
                uri = item.get("uri")
                if not isinstance(uri, str):
                    raise ValueError("expected a file:// URI")
                location = cls._checked_location(uri)
                key = location.key
                if key in seen:
                    raise ValueError(f"duplicate source record for URI {uri!r}")
                seen.add(key)
                evidence = cls._evidence(item)
                expected = requested_by_key.get(key)
                if expected is not None and evidence != expected.evidence:
                    raise ValueError("source evidence does not match the submitted revision")
                parsed[uri] = _SourceRecord(location.path, location.authority, evidence)
            except (ValueError, OSError) as exc:
                raise SolidLSPException(f"Invalid {method} response: sources[{idx}]: {exc}") from exc
        return parsed


@dataclass(frozen=True, slots=True)
class _SparseDirectory:
    """Names that a bounded listing could not resolve in one directory."""

    parent: str
    count: int
    missed: frozenset[str]

    def prefer_individual_lookups(self, parent: str, names: set[str]) -> bool:
        """Skip a scan only if its budget cannot grow and most requested names were misses."""
        return parent == self.parent and len(names) <= self.count and len(self.missed.intersection(names)) * 2 > len(names)


if sys.platform == "win32":

    class _WindowsFileLookup:
        """Look up exact names in an admitted directory without enumerating its other entries."""

        def __init__(self) -> None:
            import ctypes
            from ctypes import wintypes

            # keep the pointer-sized handles and function signatures local to this binding
            kernel = ctypes.WinDLL("kernel32")
            self._find = kernel.FindFirstFileW
            self._find.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.WIN32_FIND_DATAW)]
            self._find.restype = wintypes.HANDLE
            self._invalid = wintypes.HANDLE(-1).value
            self._close = kernel.FindClose
            self._close.argtypes = [wintypes.HANDLE]
            self._close.restype = wintypes.BOOL

        def resolve(self, directory: ResolvedWorkspacePath, names: set[str]) -> dict[str, ResolvedWorkspacePath]:
            """Return ordinary M-files whose directory entries match the requested spelling."""
            from ctypes import byref, wintypes

            # restrict the search to one literal filename under the checked parent
            info = wintypes.WIN32_FIND_DATAW()
            paths = {}
            for name in names:
                if not _M_FILE.fullmatch(name):
                    continue
                path = os.path.join(directory.absolute_path, name)
                handle = self._find(path, byref(info))
                if handle == self._invalid:
                    continue
                self._close(handle)

                # leave aliases, directories and links to full workspace resolution
                if info.cFileName != name or info.dwFileAttributes & (stat.FILE_ATTRIBUTE_DIRECTORY | stat.FILE_ATTRIBUTE_REPARSE_POINT):
                    continue
                resolved = os.path.join(directory.resolved_path, name)
                paths[path] = ResolvedWorkspacePath(path, directory.folder, resolved)
            return paths

    @cache
    def _windows_lookup() -> _WindowsFileLookup:
        return _WindowsFileLookup()


class MatlabSiblingResolver:
    """Choose a bounded directory scan or individual lookups for each group of Windows files."""

    _MAX_RETAINED_NAMES = 128

    def __init__(self, language_server: MatlabLanguageServer, *, minimum: int = 4) -> None:
        self._ls = language_server
        self._minimum = minimum
        self._sparse: _SparseDirectory | None = None

    def resolve(self, sources: MatlabSourceTable, resolve_folder: Callable[[str], str]) -> dict[str, ResolvedWorkspacePath]:
        """Resolve ordinary siblings from fresh directory entries under the current workspace policy."""
        if sys.platform != "win32" or len(sources.uris) < self._minimum:
            return {}

        # group local paths before any filesystem access
        groups: dict[str, set[str]] = {}
        for uri in sources.uris:
            record = sources.record(uri)
            if record.authority or record.path.startswith("\\\\"):
                continue
            parent, name = os.path.split(record.path)
            groups.setdefault(parent, set()).add(name)

        # check the parent first and leave reparse points and alternate spellings to the individual resolver
        paths: dict[str, ResolvedWorkspacePath] = {}
        for parent, names in groups.items():
            count = len(names)
            if count < self._minimum:
                continue
            directory = self._ls._resolve_workspace_path(parent, require_exists=True, resolve_folder=resolve_folder)
            if isinstance(directory, str):
                continue

            # query scattered names directly when the same listing budget missed most of them
            sparse = self._sparse
            if sparse is not None and sparse.prefer_individual_lookups(parent, names):
                paths.update(_windows_lookup().resolve(directory, names))
                continue

            try:
                with os.scandir(directory.absolute_path) as entries:
                    # bound directory work in proportion to the number of requested files
                    for entry in islice(entries, 32 * count):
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

            # retain one bounded hint for lookup cost across requests
            if len(names) * 2 > count and len(names) <= self._MAX_RETAINED_NAMES:
                self._sparse = _SparseDirectory(parent, count, frozenset(names))
                paths.update(_windows_lookup().resolve(directory, names))
        return paths


class MatlabSourceViews:
    """Read each requested source revision once during one response."""

    def __init__(self, language_server: MatlabLanguageServer) -> None:
        self._ls = language_server
        self._views: dict[SymbolSourceSnapshot, VerifiedSourceView] = {}

    def get(self, snapshot: SymbolSourceSnapshot) -> VerifiedSourceView:
        """Return verified text from the open buffer or the file on disk."""
        if snapshot not in self._views:
            buffer = self._ls.find_open_buffer_for_path(snapshot.absolute_path)
            self._views[snapshot] = SymbolSourceVerifier.read_verified_source(snapshot, buffer)
        return self._views[snapshot]
