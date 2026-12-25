# SPDX-License-Identifier: MIT

import logging
import os
import tempfile
import threading
import time
import typing
from collections.abc import Callable
from pathlib import Path
from typing import Any, Optional

from sensai.util.pickle import dump_pickle, load_pickle

from solidlsp.util.pickle_util import SafePickleLoader

log = logging.getLogger(__name__)


def load_cache(path: str, version: Any, loader: SafePickleLoader | None = None) -> Optional[Any]:
    if loader is None:
        data = load_pickle(path)
    else:
        data = loader.load(path)
    if not isinstance(data, dict) or "__cache_version" not in data:
        log.info("Cache is outdated (expected version %s). Ignoring cache at %s", version, path)
        return None
    saved_version = data["__cache_version"]
    if saved_version != version:
        log.info("Cache is outdated (expected version %s, got %s). Ignoring cache at %s", version, saved_version, path)
        return None
    return data["obj"]


def save_cache(path: str, version: Any, obj: Any) -> None:
    data = {"__cache_version": version, "obj": obj}
    parent_dir = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent_dir, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".cache_", suffix=".tmp", dir=parent_dir)
    os.close(fd)
    try:
        dump_pickle(data, tmp_path)
        for attempt in range(5):
            try:
                os.replace(tmp_path, path)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.02 * (attempt + 1))
    finally:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


TValue = typing.TypeVar("TValue")


class RelativePathCache(typing.Generic[TValue]):
    """
    A cache that stores data keyed by relative file paths and where values are tuples (hash, value),
    the hash identifying the file content.
    """

    def __init__(
        self,
        storage_file_path: Path,
        name: str,
        version: Any,
        loader: SafePickleLoader,
        root_path: str,
        *,
        persist_to_disk: bool = True,
    ) -> None:
        """
        :param storage_file_path: the location of the cache file on disk
        :param name: the name of the cache (used for logging, use lower-case)
        :param version: the version of the cache (used to invalidate old caches)
        :param loader: the loader to use for safe unpickling of the cache
        :param root_path: the repository root path which relative paths are relative to
        :param persist_to_disk: whether to load from and save to disk (disabled when cache path is unsafe)
        """
        self._storage_file_path = storage_file_path
        self._name = name
        self._version = version
        self._loader = loader
        self._root_path = root_path
        self._persist_to_disk = persist_to_disk
        self._lock = threading.RLock()
        self._save_lock = threading.Lock()
        self._data: dict[str, tuple[str, TValue]] = {}
        self._is_modified = False
        if self._persist_to_disk and self._storage_file_path.exists():
            self._load()

    @staticmethod
    def normalise_relative_path(relative_path: str) -> str:
        """Return a canonical forward-slash relative path key."""
        if not relative_path:
            return relative_path
        return os.path.normpath(relative_path).replace(os.sep, "/")

    def _normalise_relative_path(self, relative_path: str) -> str:
        return self.normalise_relative_path(relative_path)

    def _load(self) -> None:
        path_str = str(self._storage_file_path)
        log.info("Loading %s from %s", self._name, path_str)
        try:
            data = load_cache(path_str, self._version, loader=self._loader)
            if data is not None:
                with self._lock:
                    self._data = {self._normalise_relative_path(rel_path): v for rel_path, v in data.items()}
                    self._is_modified = False
                log.info("Loaded %d entries from %s.", len(data), self._name)
        except Exception as e:
            # cache can become corrupt, so just skip loading it
            log.warning(
                "Failed to load document symbols cache from %s (%s); Ignoring cache.",
                path_str,
                e,
            )

    def save(self) -> None:
        if not self._persist_to_disk:
            return
        path_str = str(self._storage_file_path)
        with self._save_lock:
            with self._lock:
                if not self._is_modified:
                    log.debug("No changes to %s, skipping save", self._name)
                    return
                snapshot = dict(self._data)
                self._is_modified = False

            log.info("Saving updated %s to %s", self._name, path_str)
            try:
                save_cache(path_str, self._version, snapshot)
            except Exception as e:
                with self._lock:
                    self._is_modified = True
                log.error(
                    "Failed to save document symbols cache to %s (%s).",
                    path_str,
                    e,
                )

    def put(self, relative_path: str, file_hash: str, value: TValue) -> None:
        relative_path = self._normalise_relative_path(relative_path)
        with self._lock:
            self._data[relative_path] = (file_hash, value)
            self._is_modified = True

    def get_value(self, relative_path: str, file_hash: str) -> Optional[TValue]:
        relative_path = self._normalise_relative_path(relative_path)
        with self._lock:
            entry = self._data.get(relative_path)
        if entry is None:
            return None
        stored_hash, value = entry
        if stored_hash != file_hash:
            return None
        return value

    def remove_matching(self, predicate: Callable[[str], bool]) -> int:
        """Remove entries whose cached relative path satisfies predicate."""
        removed = 0
        with self._lock:
            for key in list(self._data):
                if predicate(key) and self._data.pop(key, None) is not None:
                    removed += 1
            if removed:
                self._is_modified = True
        return removed

    def clear(self) -> None:
        """Remove all entries from the cache."""
        with self._lock:
            if self._data:
                self._data.clear()
                self._is_modified = True

    def prune_stale_entries(self, valid_relative_paths: set[str]) -> None:
        """
        Removes entries from the cache that are not in the provided set of valid relative paths
        and whose corresponding files do not exist on disk.
        """
        normalised_valid_paths = {self._normalise_relative_path(p) for p in valid_relative_paths}
        with self._lock:
            potentially_stale_relative_paths = [key for key in list(self._data) if key not in normalised_valid_paths]
        stale_to_remove = [
            relative_path
            for relative_path in potentially_stale_relative_paths
            if not os.path.isfile(os.path.join(self._root_path, relative_path))
        ]
        if stale_to_remove:
            num_removed_entries = 0
            with self._lock:
                for relative_path in stale_to_remove:
                    if self._data.pop(relative_path, None) is not None:
                        num_removed_entries += 1
                if num_removed_entries > 0:
                    self._is_modified = True
            if num_removed_entries > 0:
                log.info("Removed %d stale entries from %s", num_removed_entries, self._name)
