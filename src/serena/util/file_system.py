# SPDX-License-Identifier: GPL-3.0-or-later

import logging
import os
import posixpath
import re
import stat
import sys
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple

import pathspec
from pathspec import PathSpec
from sensai.util.logging import LogTime

log = logging.getLogger(__name__)
_UMASK_LOCK = threading.Lock()


def normalize_platform_path(path: str) -> str:
    """
    Return a platform-normalized canonical path string for identity comparisons.

    Normalizes path separators and collapses redundant segments on all platforms, and
    applies case-folding on Windows (``os.path.normcase``) while preserving case on POSIX.

    :param path: the filesystem path string to normalize
    :return: platform-normalized path string
    """
    normalized_seps = path.replace("\\", os.sep).replace("/", os.sep)
    return os.path.normcase(os.path.normpath(normalized_seps))


def write_file_atomic(path: str, content: str, *, encoding: str, newline: str | None = None) -> None:
    """
    Write ``content`` to ``path`` atomically: the content is written to a temporary file in the
    same directory first, then swapped into place with ``os.replace``. A plain
    ``open(path, "w")`` is not atomic: it truncates the file before the new content is complete,
    so a crash, an out-of-memory kill, or a disk-full error partway through the write leaves
    ``path`` holding neither the old content nor the new one.

    :param path: the path to write to
    :param content: the text content to write
    :param encoding: the encoding to use for the write
    :param newline: passed through to the underlying ``open()`` call to control newline translation
    """
    # ``open(path, "w")`` follows symlinks and writes through to the target, whereas replacing the
    # link path itself would swap the link out for a regular file and leave its target holding the
    # old content. Resolving first keeps this a drop-in replacement, and puts the temporary file in
    # the destination's real directory, which is where it has to be for the rename to be atomic.
    path = os.path.realpath(path)
    target_dir = os.path.dirname(path) or "."
    try:
        existing_mode: int | None = stat.S_IMODE(os.stat(path).st_mode)
    except FileNotFoundError:
        existing_mode = None
    fd, tmp_path = tempfile.mkstemp(dir=target_dir, prefix=os.path.basename(path) + ".", suffix=".tmp")
    fd_owned = True
    try:
        f = os.fdopen(fd, "w", encoding=encoding, newline=newline)
        fd_owned = False
        with f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        # mkstemp creates the temp file with mode 0600 regardless of umask, which would silently
        # tighten an existing file's permissions (e.g. 0644 -> 0600) on replace. Restore the
        # original mode, or fall back to what a plain open(path, "w") would have produced for a
        # new file (0666 masked by the process umask).
        os.chmod(tmp_path, existing_mode if existing_mode is not None else _new_file_mode())
        _replace_with_retry(tmp_path, path)
    except BaseException:
        if fd_owned:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def write_bytes_atomic(path: str, data: bytes, *, forbid_symlink: bool = False) -> None:
    """
    Write raw ``data`` bytes to ``path`` atomically via temp file + ``os.replace``,
    preserving existing file permissions and retrying brief Windows sharing violations.
    """
    abs_path = os.path.abspath(path)
    if forbid_symlink and is_symlink_or_junction(abs_path):
        raise ValueError(f"Refusing atomic byte write to symbolic link: {path!r}")
    target_path = os.path.realpath(abs_path)
    if forbid_symlink and is_symlink_or_junction(target_path):
        raise ValueError(f"Refusing atomic byte write to symbolic link: {path!r}")
    try:
        st = os.lstat(target_path) if forbid_symlink else os.stat(target_path)
        existing_mode: int | None = stat.S_IMODE(st.st_mode)
    except FileNotFoundError:
        existing_mode = None
    target_dir = os.path.dirname(target_path) or "."
    fd, tmp_path = tempfile.mkstemp(dir=target_dir, prefix=os.path.basename(target_path) + ".", suffix=".tmp")
    fd_owned = True
    try:
        f = os.fdopen(fd, "wb")
        fd_owned = False
        with f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_path, existing_mode if existing_mode is not None else _new_file_mode())
        if forbid_symlink and (is_symlink_or_junction(abs_path) or is_symlink_or_junction(target_path)):
            raise ValueError(f"Refusing atomic byte write to symbolic link: {path!r}")
        _replace_with_retry(tmp_path, target_path)
    except BaseException:
        if fd_owned:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _new_file_mode() -> int:
    """The mode a plain ``open(path, "w")`` would give a brand-new file: 0o666 masked by the
    process umask. Serialized under a lock and probing with 0o077 so concurrent threads never
    observe a temporarily loosened umask.
    """
    with _UMASK_LOCK:
        current_umask = os.umask(0o077)
        os.umask(current_umask)
    return 0o666 & ~current_umask


def _replace_with_retry(src: str, dst: str, *, attempts: int = 10, delay_s: float = 0.05) -> None:
    """``os.replace(src, dst)`` with a short retry on a Windows sharing violation: on Windows the
    atomic rename fails with ``PermissionError`` if another process momentarily holds ``dst`` open
    (e.g. a second Serena process reading the same memory or source file). A brief bounded retry
    rides out that contention; the temp file is still complete, so this never falls back to a
    non-atomic write.
    """
    for attempt in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(delay_s)


# Characters meaningful to pathspec's gitignore grammar: glob wildcards, bracket expressions,
# the escape character itself, and '!'/'#' which change a whole pattern's meaning when they
# are its first character. Backslash-escaping them makes a literal name safe to interpolate.
# Escape surrounding whitespace too, so pathspec does not strip it from literal names.
_GITIGNORE_PATTERN_SPECIAL_CHARS_RE = re.compile(r"([\\*?\[\]!#])")


def _escape_gitignore_path_component(component: str) -> str:
    """Escape gitignore/pathspec pattern metacharacters in a single path component (no
    separators) so it is matched as a literal name rather than as glob syntax.
    """
    component = _GITIGNORE_PATTERN_SPECIAL_CHARS_RE.sub(r"\\\1", component)
    return re.sub(r"(^\s|\s$)", r"\\\1", component)


class ScanResult(NamedTuple):
    """Result of scanning a directory."""

    directories: list[str]
    files: list[str]


def scan_directory(
    path: str,
    recursive: bool = False,
    relative_to: str | None = None,
    is_ignored_dir: Callable[[str], bool] | None = None,
    is_ignored_file: Callable[[str], bool] | None = None,
    *,
    follow_symlinks: bool = False,
    _visited_real_dirs: frozenset[str] | set[str] | None = None,
) -> ScanResult:
    """
    :param path: the path to scan
    :param recursive: whether to recursively scan subdirectories
    :param relative_to: the path to which the results should be relative to; if None, provide absolute paths
    :param is_ignored_dir: a function with which to determine whether the given directory (abs. path) shall be ignored
    :param is_ignored_file: a function with which to determine whether the given file (abs. path) shall be ignored
    :param follow_symlinks: whether to follow symbolic links and NTFS junctions
    :return: the list of directories and files
    """
    if is_ignored_file is None:
        is_ignored_file = lambda x: False
    if is_ignored_dir is None:
        is_ignored_dir = lambda x: False

    files = []
    directories = []

    abs_path = os.path.abspath(path)
    rel_base = os.path.abspath(relative_to) if relative_to else None

    ancestor_real_dirs: frozenset[str] = frozenset(_visited_real_dirs) if _visited_real_dirs is not None else frozenset()
    if follow_symlinks:
        real_dir = os.path.normcase(os.path.realpath(abs_path))
        if real_dir in ancestor_real_dirs:
            return ScanResult([], [])
        ancestor_real_dirs = ancestor_real_dirs | {real_dir}

    try:
        with os.scandir(abs_path) as it:
            entries = list(it)
    except PermissionError as ex:
        # Skip the entire directory if it cannot be accessed
        log.debug(f"Skipping directory due to permission error: {abs_path}", exc_info=ex)
        return ScanResult([], [])

    # process real entries before symlinks so canonical paths appear ahead of aliases
    entries.sort(key=lambda e: (is_symlink_or_junction(e), e.name))

    for entry in entries:
        try:
            if not follow_symlinks and is_symlink_or_junction(entry):
                continue
            entry_path = entry.path

            if rel_base:
                try:
                    result_path = os.path.relpath(entry_path, rel_base)
                except:
                    log.debug(f"Skipping entry due to relative path conversion error: {entry.path}")
                    continue
            else:
                result_path = entry_path

            if entry.is_file(follow_symlinks=follow_symlinks):
                if not is_ignored_file(entry_path):
                    files.append(result_path)
            elif entry.is_dir(follow_symlinks=follow_symlinks):
                if not is_ignored_dir(entry_path):
                    directories.append(result_path)
                    if recursive:
                        sub_result = scan_directory(
                            entry_path,
                            recursive=True,
                            relative_to=relative_to,
                            is_ignored_dir=is_ignored_dir,
                            is_ignored_file=is_ignored_file,
                            follow_symlinks=follow_symlinks,
                            _visited_real_dirs=ancestor_real_dirs,
                        )
                        files.extend(sub_result.files)
                        directories.extend(sub_result.directories)
        except PermissionError as ex:
            # Skip files/directories that cannot be accessed due to permission issues
            log.debug(f"Skipping entry due to permission error: {entry.path}", exc_info=ex)
            continue

    return ScanResult(directories, files)


def dir_entry_from_path(path: str) -> os.DirEntry:
    norm_path = os.path.normpath(path)
    parent, name = os.path.split(norm_path)
    case_fallback: os.DirEntry | None = None
    lowered_name = name.casefold()
    with os.scandir(parent or ".") as entries:
        for entry in entries:
            if entry.name == name:
                return entry
            if case_fallback is None and entry.name.casefold() == lowered_name:
                try:
                    if os.path.samefile(entry.path, norm_path):
                        case_fallback = entry
                except OSError:
                    continue
    if case_fallback is not None:
        return case_fallback
    raise FileNotFoundError(f"No such file or directory: '{path}'")


def is_symlink_or_junction(path_or_entry: Path | str | os.DirEntry[str]) -> bool:
    """
    Returns ``True`` if ``path_or_entry`` is a symbolic link or a Windows NTFS junction
    (mount-point reparse point), working across Python 3.11+ on all platforms.
    """
    if isinstance(path_or_entry, os.DirEntry):
        if path_or_entry.is_symlink():
            return True
        if sys.platform != "win32":
            return False
        is_junc = getattr(path_or_entry, "is_junction", None)
        if callable(is_junc):
            return bool(is_junc())
        try:
            st = path_or_entry.stat(follow_symlinks=False)
        except OSError:
            return False
        mount_tag = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
        return bool(getattr(st, "st_reparse_tag", 0) == mount_tag)
    p_str = str(path_or_entry)
    if os.path.islink(p_str):
        return True
    if sys.platform != "win32":
        return False
    is_junc_fn = getattr(os.path, "isjunction", None)
    if callable(is_junc_fn):
        return bool(is_junc_fn(p_str))
    try:
        st = os.lstat(p_str)
    except OSError:
        return False
    mount_tag = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
    return bool(getattr(st, "st_reparse_tag", 0) == mount_tag)


def walk_dir_entries(
    top,
    topdown=True,
    onerror=None,
    followlinks=False,
    recursive=True,
    is_ignored_dir: Callable[[os.DirEntry], bool] = lambda x: False,
    _visited_real_dirs: frozenset[str] | set[str] | None = None,
) -> Iterator[tuple[str, list[os.DirEntry], list[os.DirEntry]]]:
    """
    Variant of os.walk which yields os.DirEntry objects instead of strings.
    This allows for more efficient file system access, as it avoids additional stat calls.

    The directories contained in the result are exactly those that are descended into, i.e. ignored
    directories and (unless `followlinks` is set) symbolic links to directories are not contained.

    :param top: the root directory to start walking from
    :param topdown: if True, yield the directory before its subdirectories; if False, yield the subdirectories before the directory
    :param onerror: a function to call with an OSError instance if an error occurs while accessing a directory
    :param followlinks: if True, follow symbolic links to directories; if False, do not follow them
    :param recursive: whether to recursively walk into subdirectories; if False, only the top directory is yielded
    :param is_ignored_dir: a function to determine whether a directory should be ignored; it takes an os.DirEntry and returns True if
        the directory should be ignored
    :return: an iterator yielding tuples of (directory path, list of subdirectory entries, list of file entries)
    """
    ancestor_real_dirs: frozenset[str] = frozenset(_visited_real_dirs) if _visited_real_dirs is not None else frozenset()
    if followlinks:
        real_top = os.path.normcase(os.path.realpath(str(top)))
        if real_top in ancestor_real_dirs:
            return
        ancestor_real_dirs = ancestor_real_dirs | {real_top}

    try:
        with os.scandir(top) as it:
            entries = list(it)
    except OSError as error:
        if onerror is not None:
            onerror(error)
        return

    dirs = []
    files = []

    for entry in entries:
        if not followlinks and is_symlink_or_junction(entry):
            continue
        try:
            is_dir = entry.is_dir(follow_symlinks=followlinks)
        except OSError:
            is_dir = False

        if not is_dir:
            files.append(entry)
        elif not is_ignored_dir(entry):
            if followlinks and os.path.normcase(os.path.realpath(entry.path)) in ancestor_real_dirs:
                continue
            dirs.append(entry)

    # visit non-symlink directories before symlinked directories at each level
    if followlinks and len(dirs) > 1:
        dirs.sort(key=lambda e: is_symlink_or_junction(e))

    if topdown:
        yield top, dirs, files

    if recursive:
        for entry in dirs:
            yield from walk_dir_entries(
                entry.path,
                topdown,
                onerror,
                followlinks,
                is_ignored_dir=is_ignored_dir,
                _visited_real_dirs=ancestor_real_dirs,
            )

    if not topdown:
        yield top, dirs, files


def find_all_non_ignored_files(repo_root: str) -> list[str]:
    """
    Find all non-ignored files in the repository, respecting all gitignore files in the repository.

    :param repo_root: The root directory of the repository
    :return: A list of all non-ignored files in the repository
    """
    gitignore_parser = GitignoreParser(repo_root)
    _, files = scan_directory(
        repo_root, recursive=True, is_ignored_dir=gitignore_parser.should_ignore, is_ignored_file=gitignore_parser.should_ignore
    )
    return files


@dataclass
class GitignoreSpec:
    file_path: str
    """Path to the gitignore file."""
    patterns: list[str] = field(default_factory=list)
    """List of patterns from the gitignore file.
    The patterns are adjusted based on the gitignore file location.
    """
    repo_root: str | None = None
    """Repository root against which adjusted patterns are rooted."""
    pathspec: PathSpec = field(init=False)
    """Compiled PathSpec object for pattern matching."""

    def __post_init__(self) -> None:
        """Initialize the PathSpec from patterns."""
        self.pathspec = PathSpec.from_lines(pathspec.patterns.GitWildMatchPattern, self.patterns)

    def matches(self, relative_path: str) -> bool:
        """
        Check if the given path matches any pattern in this gitignore spec.

        :param relative_path: Path to check (should be relative to repo root)
        :return: True if path matches any pattern
        """
        return match_path(relative_path, self.pathspec, root_path=self.repo_root or os.path.dirname(self.file_path))


class GitignoreParser:
    """
    Parser for gitignore files in a repository.

    This class handles parsing multiple gitignore files throughout a repository
    and provides methods to check if paths should be ignored.
    """

    def __init__(self, repo_root: str, *, prune_spec: PathSpec | None = None) -> None:
        """
        Initialize the parser for a repository.

        :param repo_root: Root directory of the repository
        :param prune_spec: Configured ignore patterns used to prune gitignore discovery
        """
        self.repo_root = os.path.abspath(repo_root)
        self.ignore_specs: list[GitignoreSpec] = []
        self._specs_by_directory: dict[str, list[GitignoreSpec]] = {}
        self._combined_spec_cache: dict[str, PathSpec | None] = {}
        self._indexed_specs_count = 0
        self._prune_spec = prune_spec
        self._load_gitignore_files()

    def _load_gitignore_files(self) -> None:
        """Load all gitignore files from the repository."""
        with LogTime("Loading of .gitignore files", logger=log):
            for gitignore_path in self._iter_gitignore_files():
                log.info("Processing .gitignore file: %s", gitignore_path)
                spec = self._create_ignore_spec(gitignore_path)
                if spec.patterns:  # Only add non-empty specs
                    self.ignore_specs.append(spec)
                    rel_dir = os.path.relpath(os.path.dirname(gitignore_path), self.repo_root).replace(os.sep, "/")
                    self._specs_by_directory.setdefault("" if rel_dir == "." else rel_dir, []).append(spec)
                    self._combined_spec_cache.clear()
                    self._indexed_specs_count = len(self.ignore_specs)

    def _iter_gitignore_files(self, follow_symlinks: bool = False) -> Iterator[str]:
        """
        Iteratively discover .gitignore files in a top-down fashion, starting from the repository root.
        Directory paths are skipped if they match any already loaded ignore patterns.

        :return: an iterator yielding paths to .gitignore files (top-down)
        """
        queue: deque[str] = deque([self.repo_root])
        visited_real_dirs: set[str] = set()

        def scan(abs_path: str | None) -> Iterator[str]:
            if abs_path is None:
                return
            if follow_symlinks:
                real_dir = os.path.normcase(os.path.realpath(abs_path))
                if real_dir in visited_real_dirs:
                    return
                visited_real_dirs.add(real_dir)
            try:
                entries = os.scandir(abs_path)
            except PermissionError as ex:
                log.debug(f"Skipping unreadable directory {abs_path}: {ex}")
                return
            for entry in entries:
                try:
                    if not follow_symlinks and is_symlink_or_junction(entry):
                        continue
                    if entry.is_dir(follow_symlinks=follow_symlinks):
                        queue.append(entry.path)
                    elif entry.is_file(follow_symlinks=follow_symlinks) and entry.name == ".gitignore":
                        yield entry.path
                except PermissionError as ex:
                    log.debug(f"Skipping entry due to permission error: {entry.path}", exc_info=ex)
                    continue
                except FileNotFoundError as ex:
                    log.debug(f"Skipping entry due to file not found error (possibly a broken link): {entry.path}", exc_info=ex)
                    continue

        while queue:
            next_abs_path = queue.popleft()
            if next_abs_path != self.repo_root:
                try:
                    rel_path = os.path.relpath(next_abs_path, self.repo_root)
                except ValueError:
                    # If the path is on a different drive (Windows) or cannot be made relative for another reason, we ignore it
                    continue
                if (
                    self._prune_spec is not None
                    and match_path(rel_path.replace(os.sep, "/") + "/", self._prune_spec, root_path=self.repo_root)
                ) or self.should_ignore(rel_path):
                    continue
            yield from scan(next_abs_path)

    def _create_ignore_spec(self, gitignore_file_path: str) -> GitignoreSpec:
        """
        Create a GitignoreSpec from a single gitignore file.

        :param gitignore_file_path: Path to the .gitignore file
        :return: GitignoreSpec object for the gitignore patterns
        """
        try:
            with open(gitignore_file_path, encoding="utf-8") as f:
                content = f.read()
        except (OSError, UnicodeDecodeError):
            # If we can't read the file, return an empty spec
            return GitignoreSpec(gitignore_file_path, [], repo_root=self.repo_root)

        gitignore_dir = os.path.dirname(gitignore_file_path)
        patterns = self._parse_gitignore_content(content, gitignore_dir)

        return GitignoreSpec(gitignore_file_path, patterns, repo_root=self.repo_root)

    # Backport of upstream #1806: keep filesystem names literal in patterns.
    def _parse_gitignore_content(self, content: str, gitignore_dir: str) -> list[str]:
        """
        Parse gitignore content and adjust patterns based on the gitignore file location.

        :param content: Content of the .gitignore file
        :param gitignore_dir: Directory containing the .gitignore file (absolute path)
        :return: List of adjusted patterns
        """
        patterns = []

        # Get the relative path from repo root to the gitignore directory. Normalize to
        # forward slashes immediately: os.path.relpath returns native separators, but
        # gitignore/pathspec patterns are always POSIX-style, and on Windows os.sep is
        # backslash -- the same character pathspec uses as its escape character. Building
        # the pattern with any raw os.sep would make a later blanket backslash->slash
        # normalization indistinguishable from the escape backslashes below.
        rel_dir = os.path.relpath(gitignore_dir, self.repo_root).replace(os.sep, "/")
        if rel_dir == ".":
            rel_dir = ""

        # rel_dir is a filesystem path, but the code below interpolates it into pattern
        # position; escape each of its components so a directory name containing pattern
        # metacharacters (e.g. "***") is matched literally instead of as glob syntax.
        rel_dir_pattern = "/".join(_escape_gitignore_path_component(part) for part in rel_dir.split("/")) if rel_dir else rel_dir

        for line in content.splitlines():
            # Strip trailing whitespace (but preserve leading whitespace for now)
            line = line.rstrip()

            # Skip empty lines and unescaped comments
            if not line or line.lstrip().startswith("#"):
                continue

            # Store whether this is an unescaped negation pattern
            is_negation = line.startswith("!")
            if is_negation:
                line = line[1:]

            # Strip leading/trailing whitespace after removing negation
            line = line.strip()

            if not line:
                continue

            # Remember if the pattern begins with an escaped `#` or `!`; keep the backslash when
            # emitting a root unanchored pattern so GitWildMatchPattern does not reinterpret it.
            escaped_leading_special = line.startswith(("\\#", "\\!"))
            if escaped_leading_special:
                line = line[1:]

            # A leading `/` OR any interior `/` (ignoring a trailing directory `/`) anchors the
            # pattern to the directory containing the `.gitignore` file.
            has_leading_slash = line.startswith("/")
            if has_leading_slash:
                line = line[1:]
            is_anchored = has_leading_slash or ("/" in line.rstrip("/"))

            # Adjust pattern based on gitignore file location. Joined with a literal "/",
            # never os.path.join/os.sep: gitignore patterns are always POSIX-style, and on
            # Windows os.sep is backslash, indistinguishable from the escape backslashes
            # rel_dir_pattern may already contain.
            if rel_dir:
                if line == "**":
                    # match all descendants under rel_dir without matching rel_dir itself when
                    # patterns are combined into a single project-level PathSpec
                    adjusted_pattern = f"{rel_dir_pattern}/**/*"
                elif line == "**/":
                    # match subdirectories under rel_dir without matching rel_dir itself or direct files
                    adjusted_pattern = f"{rel_dir_pattern}/**/*/"
                elif is_anchored:
                    # Anchored patterns are relative to the gitignore directory
                    adjusted_pattern = f"{rel_dir_pattern}/{line}"
                else:
                    # Non-anchored patterns can match anywhere below the gitignore directory
                    if line.startswith("**/"):
                        adjusted_pattern = f"{rel_dir_pattern}/{line}"
                    else:
                        adjusted_pattern = f"{rel_dir_pattern}/**/{line}"
            else:
                if has_leading_slash:
                    # Explicit leading slash in root stays root-anchored
                    adjusted_pattern = "/" + line
                else:
                    # Non-leading-slash patterns (including interior-slash patterns already anchored by
                    # GitWildMatchPattern) keep escaping on leading `#`/`!` so they match literally.
                    adjusted_pattern = ("\\" + line) if escaped_leading_special else line

            # Re-add negation if needed
            if is_negation:
                adjusted_pattern = "!" + adjusted_pattern

            patterns.append(adjusted_pattern)

        return patterns

    def should_ignore(self, path: str) -> bool:
        """
        Check if a path should be ignored based on the gitignore rules.

        :param path: Path to check (absolute or relative to repo_root)
        :return: True if the path should be ignored, False otherwise
        """
        # The public list is authoritative; refresh the derived caches after length changes.
        if self._indexed_specs_count != len(self.ignore_specs):
            self._specs_by_directory.clear()
            self._combined_spec_cache: dict[str, PathSpec | None] = {}
            for spec in self.ignore_specs:
                rel_dir = os.path.relpath(os.path.dirname(spec.file_path), self.repo_root).replace(os.sep, "/")
                self._specs_by_directory.setdefault("" if rel_dir == "." else rel_dir, []).append(spec)
            self._indexed_specs_count = len(self.ignore_specs)

        # Convert to relative path from repo root
        if os.path.isabs(path):
            try:
                rel_path = os.path.relpath(path, self.repo_root)
            except Exception as e:
                # If the path could not be converted to a relative path,
                # it is outside the repository root, so we ignore it
                log.info("Ignoring path '%s' which is outside of the repository root (%s)", path, e)
                return True
        else:
            rel_path = path

        # Normalize path separators and collapse redundant `.`, `..`, and `//` segments
        raw_posix = rel_path.replace("\\", "/")
        had_trailing_slash = raw_posix.endswith("/")
        normalized_rel = posixpath.normpath(raw_posix).lstrip("/")
        if normalized_rel in {"", "."}:
            return False
        if normalized_rel == ".." or normalized_rel.startswith("../"):
            log.info("Ignoring path '%s' which is outside of the repository root", path)
            return True

        # Ignore paths inside .git
        if normalized_rel.split("/", 1)[0] == ".git":
            return True

        abs_path = os.path.join(self.repo_root, normalized_rel)
        rel_path = normalized_rel + ("/" if had_trailing_slash else "")
        if os.path.exists(abs_path) and os.path.isdir(abs_path) and not rel_path.endswith("/"):
            rel_path = rel_path + "/"

        # Combine applicable patterns from root down to the path's strict parent directory so later
        # negation rules (e.g. `!keep.log` in a nested .gitignore) override parent ignore rules,
        # without applying a directory's own `.gitignore` (e.g. `**`) to the directory itself.
        parent_components = normalized_rel.split("/")[:-1]
        parent_key = "/".join(parent_components)
        combined_cache = getattr(self, "_combined_spec_cache", None)
        if combined_cache is None:
            combined_cache = {}
            self._combined_spec_cache = combined_cache

        if parent_key not in combined_cache:
            ordered_patterns: list[str] = []
            directory = ""
            for component in ["", *parent_components]:
                directory = f"{directory}/{component}" if directory else component
                for spec in self._specs_by_directory.get(directory, []):
                    ordered_patterns.extend(spec.patterns)
            combined_cache[parent_key] = (
                PathSpec.from_lines(pathspec.patterns.GitWildMatchPattern, ordered_patterns) if ordered_patterns else None
            )

        combined_spec = combined_cache[parent_key]
        if combined_spec is None:
            return False
        return match_path(rel_path, combined_spec, root_path=self.repo_root)

    def get_ignore_specs(self) -> list[GitignoreSpec]:
        """
        Get all loaded gitignore specs.

        :return: List of GitignoreSpec objects
        """
        return self.ignore_specs

    def reload(self) -> None:
        """Reload all gitignore files from the repository."""
        self.ignore_specs.clear()
        self._specs_by_directory.clear()
        self._combined_spec_cache.clear()
        self._indexed_specs_count = 0
        self._load_gitignore_files()


def match_path(relative_path: str, path_spec: PathSpec, root_path: str = "", is_dir: bool | None = None) -> bool:
    """
    Match a relative path against a given pathspec. Just pathspec.match_file() is not enough,
    we need to do some massaging to fix issues with pathspec matching.

    :param relative_path: relative path to match against the pathspec
    :param path_spec: the pathspec to match against
    :param root_path: the root path from which the relative path is derived
    :param is_dir: whether the path is a directory, where the caller already knows; passing it avoids
        an `os.path.isdir` call. `None` determines it from the filesystem.
    :return:
    """
    raw_str = str(relative_path)
    if raw_str in {"", "."}:
        return False

    posix_raw = raw_str.replace("\\", "/")
    had_trailing_slash = posix_raw.endswith("/")
    normalized_raw = posixpath.normpath(posix_raw)
    rel_clean = normalized_raw.lstrip("/")
    if rel_clean in {"", "."}:
        return False
    normalized_path = "/" + rel_clean
    if had_trailing_slash and not normalized_path.endswith("/"):
        normalized_path = normalized_path + "/"

    # pathspec can't handle the matching of directories if they don't end with a slash!
    # see https://github.com/cpburnz/python-pathspec/issues/89
    # A path that already ends with '/' needs no stat: the slash is only ever appended, so the
    # directory check is irrelevant for it (this is the hot path of gitignore discovery).
    if not normalized_path.endswith("/"):
        if is_dir is None:
            abs_path = os.path.abspath(os.path.join(root_path, rel_clean))
            is_dir = os.path.isdir(abs_path)
        if is_dir:
            normalized_path = normalized_path + "/"
    return path_spec.match_file(normalized_path)
