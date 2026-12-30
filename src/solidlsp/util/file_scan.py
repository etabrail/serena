# SPDX-License-Identifier: MIT

import os
from collections.abc import Callable, Iterable
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class FileVersion:
    """File identity and content metadata from a single disk observation."""

    signature: tuple[int, int]
    identity: tuple[int, int]

    @classmethod
    def from_stat(cls, info: os.stat_result) -> "FileVersion":
        return cls((info.st_mtime_ns, info.st_size), (info.st_dev, info.st_ino))


def breadth_first_file_scan(root_dir: str, is_ignored_path: Callable[[str], bool] = lambda _: False) -> Iterable[str]:
    """
    Perform a breadth-first scan of files in the given directory, yielding their paths.
    Entries whose names start with a dot are skipped, as are directories which cannot be accessed.

    :param root_dir: the directory to scan
    :param is_ignored_path: predicate on paths relative to ``root_dir``; ignored directories are not traversed
        and ignored files are not yielded
    """
    queue = [root_dir]
    visited_dirs: set[str] = set()
    while queue:
        current_dir = queue.pop(0)
        try:
            real_dir = os.path.normcase(os.path.realpath(current_dir))
        except OSError:
            continue
        if real_dir in visited_dirs:
            continue
        visited_dirs.add(real_dir)
        try:
            for item in os.listdir(current_dir):
                if item.startswith("."):
                    continue
                item_path = os.path.join(current_dir, item)
                try:
                    relative_path = os.path.relpath(item_path, root_dir)
                except ValueError:
                    # Entry paths that cannot be relativized must not abort the whole
                    # directory scan: on Windows, files with reserved DOS device names
                    # ("nul", "con", ...) normalize to the device itself (e.g. \\.\nul)
                    # and os.path.relpath rejects them with a mount-mismatch ValueError.
                    # Such files appear in practice, e.g. from `... > nul` in Git Bash.
                    continue
                if is_ignored_path(relative_path):
                    continue
                if os.path.isdir(item_path):
                    queue.append(item_path)
                elif os.path.isfile(item_path):
                    yield item_path
        except (PermissionError, OSError):
            # Skip directories we can't access
            pass
