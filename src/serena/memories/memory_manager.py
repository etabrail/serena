# SPDX-License-Identifier: GPL-3.0-or-later

import logging
import os
import re
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Literal

from serena.config.serena_config import (
    SerenaPaths,
)
from serena.constants import SERENA_FILE_ENCODING
from serena.util.file_system import is_symlink_or_junction, write_bytes_atomic, write_file_atomic
from serena.util.text_utils import ContentReplacer

from .memory_reference_analysis import (
    MEMORY_REF_PREFIX,
    AutofixReport,
    MemoryReferenceAnalyzer,
    ReferentialIntegrityReport,
)

log = logging.getLogger(__name__)


class MemoryManager:
    GLOBAL_TOPIC = "global"
    _global_memory_dir = SerenaPaths().global_memories_path
    _MEMORY_REF_PREFIX = MEMORY_REF_PREFIX

    def __init__(
        self,
        serena_data_folder: str | Path | None,
        read_only_memory_patterns: Sequence[str] = (),
        ignored_memory_patterns: Sequence[str] = (),
        is_trusted: bool = True,
        project_root: str | Path | None = None,
    ):
        """
        :param serena_data_folder: the absolute path to the project's .serena data folder
        :param read_only_memory_patterns: whether to allow writing global memories in tool execution contexts
        :param ignored_memory_patterns: regex patterns for memories to completely exclude from listing, reading, and writing.
            Matching memories will not appear in list_memories or activate_project output and cannot be accessed
            via read_memory or write_memory. Use read_file on the raw path to access ignored memory files.
        :param is_trusted: whether the owning project is trusted (untrusted projects forbid symlinks/junctions inside
            the project's memories directory)
        :param project_root: optional root directory of the owning project used to enforce symlink confinement
            for ``.serena`` and ``.serena/memories`` itself in untrusted projects
        """
        self._is_trusted = is_trusted
        self._serena_data_folder: Path | None = Path(serena_data_folder) if serena_data_folder is not None else None
        self._project_root: Path | None = (
            Path(project_root)
            if project_root is not None
            else (self._serena_data_folder.parent if self._serena_data_folder is not None else None)
        )
        self._project_memory_dir: Path | None = None
        if self._serena_data_folder is not None:
            self._project_memory_dir = self._serena_data_folder / "memories"
            if self._is_trusted or self._is_project_memory_root_safe():
                self._project_memory_dir.mkdir(parents=True, exist_ok=True)
            else:
                log.warning(
                    "Refusing to create or use symlinked memories directory '%s' in untrusted project",
                    self._project_memory_dir,
                )
        self._encoding = SERENA_FILE_ENCODING
        self._read_only_memory_patterns = [re.compile(pattern) for pattern in set(read_only_memory_patterns)]
        self._ignored_memory_patterns = [re.compile(pattern) for pattern in set(ignored_memory_patterns)]

    def _data_folder_within_project_root(self) -> bool:
        if self._serena_data_folder is None or self._project_root is None:
            return False
        try:
            Path(os.path.normpath(self._serena_data_folder)).relative_to(Path(os.path.normpath(self._project_root)))
            return True
        except ValueError:
            return False

    def _is_project_memory_root_safe(self) -> bool:
        """Return whether ``.serena`` and ``.serena/memories`` are free of symlinks/junctions and stay inside ``project_root``."""
        if self._project_memory_dir is None or self._serena_data_folder is None or self._project_root is None:
            return False
        try:
            rel_data = Path(os.path.normpath(self._serena_data_folder)).relative_to(Path(os.path.normpath(self._project_root)))
        except ValueError:
            # custom data folder outside project root: at minimum forbid symlinks on data folder and memories dir
            if is_symlink_or_junction(self._serena_data_folder) or is_symlink_or_junction(self._project_memory_dir):
                return False
            return Path(os.path.realpath(self._project_memory_dir)).is_relative_to(Path(os.path.realpath(self._serena_data_folder)))

        cur = self._project_root
        for part in (*rel_data.parts, "memories"):
            cur = cur / part
            if is_symlink_or_junction(cur):
                return False
        root_real = Path(os.path.realpath(self._project_root))
        if not Path(os.path.realpath(self._serena_data_folder)).is_relative_to(root_real):
            return False
        return Path(os.path.realpath(self._project_memory_dir)).is_relative_to(root_real)

    def _assert_project_memory_root_safe(self) -> None:
        if not self._is_project_memory_root_safe():
            raise ValueError("Refusing project memory access through symlink/junction or path outside untrusted project root")

    def _is_read_only_memory(self, name: str) -> bool:
        for pattern in self._read_only_memory_patterns:
            if pattern.fullmatch(name):
                return True
        return False

    def _is_ignored_memory(self, name: str) -> bool:
        for pattern in self._ignored_memory_patterns:
            if pattern.fullmatch(name):
                return True
        return False

    def _check_not_ignored(self, name: str) -> None:
        if self._is_ignored_memory(name):
            raise ValueError(
                f"Memory '{name}' matches an ignored_memory_patterns pattern and cannot be accessed. "
                f"Use the read_file tool on the raw file path instead."
            )

    def _is_global(self, name: str) -> bool:
        return name == self.GLOBAL_TOPIC or name.startswith(self.GLOBAL_TOPIC + "/")

    @classmethod
    def _sanitize_name(cls, name: str) -> str:
        """Corrects the name for common mistakes made by LLMs (``mem:`` prefix, ``.md`` suffix, OS-specific separators)."""
        name = name.removeprefix(cls._MEMORY_REF_PREFIX)
        if name.endswith(".md"):
            name = name[:-3]
        return name.replace(os.sep, "/")

    @classmethod
    def _add_reference_prefix(cls, name: str) -> str:
        name = cls._sanitize_name(name)
        return cls._MEMORY_REF_PREFIX + name

    MEMORY_MAINTENANCE_NAME: str = "memory_maintenance"
    _MEMORY_MAINTENANCE_TEMPLATE_PATH: Path = SerenaPaths().get_resource_path("memory_maintenance.md")

    def ensure_memory_maintenance_memory(self) -> str:
        """
        Ensures a memory describing how memories should be maintained exists for this project,
        and returns the name to reference it by.

        Precedence:

        1. If a global copy exists at ``global/memory_maintenance``, return that name; no
           project copy is created (the global version takes precedence).
        2. Else if a project copy already exists, return its name unchanged.
        3. Else seed a project copy from the package-shipped template and return that name.

        Existing memory files are never overwritten; users may have customized them. To
        refresh from the shipped template, delete the existing memory first.

        :return: the bare name to reference the maintenance memory by (without the ``mem:``
            prefix); either ``"global/memory_maintenance"`` or ``"memory_maintenance"``.
        :raises FileNotFoundError: if the shipped template is missing on disk.
        :raises AssertionError: if this manager has no associated project directory.
        """
        global_name = f"{self.GLOBAL_TOPIC}/{self.MEMORY_MAINTENANCE_NAME}"
        if self.get_memory_file_path(global_name).exists():
            return global_name
        if self.get_memory_file_path(self.MEMORY_MAINTENANCE_NAME).exists():
            return self.MEMORY_MAINTENANCE_NAME

        # seed a project copy from the shipped template
        template_path = self._MEMORY_MAINTENANCE_TEMPLATE_PATH
        if not template_path.exists():
            raise FileNotFoundError(f"Memory maintenance template not found at {template_path}")
        content = template_path.read_text(encoding=self._encoding)
        self.save_memory(self.MEMORY_MAINTENANCE_NAME, content, is_tool_context=False)
        return self.MEMORY_MAINTENANCE_NAME

    def rename_references_to_memory(self, content: str, old_name: str, new_name: str) -> tuple[str, int]:
        r"""
        Replaces all occurrences of a memory reference (e.g. ``mem:foo``) in ``content`` with
        the reference to ``new_name``.

        Matches only references whose name is exactly ``old_name``: the match must not be
        embedded in a longer memory name. A memory name consists of the character class
        ``[A-Za-z0-9_\\-/]`` (alphanumerics, underscore, hyphen, slash for topic separation),
        which determines the boundary of the match. The surrounding delimiters (backticks,
        quotes, parentheses, whitespace, etc.) are intentionally unconstrained.

        :param content: the text to search through
        :param old_name: the memory name being renamed away from (without the ``mem:`` prefix)
        :param new_name: the memory name being renamed to (without the ``mem:`` prefix)
        :return: a tuple of (updated content, number of replacements made)
        """
        # define the character class that constitutes a memory name; matches inside such a run are not real references
        name_char = r"[A-Za-z0-9_\-/]"
        ref_old = self._add_reference_prefix(old_name)
        ref_new = self._add_reference_prefix(new_name)

        # build a pattern that anchors the reference on both sides so it cannot be embedded inside a longer
        # or dotted name (e.g. mem:v1 must not match inside mem:v1.2), while trailing sentence punctuation
        # ("See mem:v1.") and a trailing ".md" file suffix ("mem:v1.md") still end the name.
        pattern = rf"(?<!{name_char})(?<!\.){re.escape(ref_old)}(?!{name_char}|\.(?!md\b){name_char})"

        # use a callable replacement to avoid backreference interpretation of characters in ref_new
        return re.subn(pattern, lambda _m: ref_new, content)

    @staticmethod
    def _validate_relative_segments(name: str, *, label: str = "Memory name") -> list[str]:
        parts = name.split("/")
        if os.path.isabs(name) or "" in parts or ".." in parts or "." in parts:
            raise ValueError(f"{label} cannot be absolute or contain empty, '.', or '..' segments. Got: {name}")
        return parts

    def _resolve_memory_path(self, base_dir: Path, parts: Sequence[str], *, forbid_symlinks: bool = False) -> Path:
        """
        Builds the ``*.md`` path for ``parts`` under ``base_dir`` without creating
        directories on disk, and guarantees the result stays inside ``base_dir``.

        When ``forbid_symlinks`` is ``True`` (untrusted projects), every path component under
        ``base_dir`` is checked against symlinks and NTFS junctions, and the resolved realpath
        must stay contained within ``base_dir``.
        """
        filename = f"{parts[-1]}.md"
        subdir = base_dir if len(parts) == 1 else base_dir.joinpath(*parts[:-1])
        candidate = subdir / filename
        base_norm = Path(os.path.normpath(base_dir))
        if not Path(os.path.normpath(candidate)).is_relative_to(base_norm):
            raise ValueError(f"Memory name resolves outside the memories directory. Got: {'/'.join(parts)}")
        if forbid_symlinks:
            self._assert_project_memory_root_safe()
            cur = base_dir
            for comp in (*parts[:-1], filename):
                cur = cur / comp
                if is_symlink_or_junction(cur):
                    raise ValueError(f"Refusing symlink/junction in untrusted project memory path: {'/'.join(parts)}")
            base_real = Path(os.path.realpath(base_dir))
            if not Path(os.path.realpath(candidate)).is_relative_to(base_real):
                raise ValueError(f"Memory path escapes untrusted project memories directory: {'/'.join(parts)}")
            if (
                self._project_root is not None
                and self._data_folder_within_project_root()
                and not Path(os.path.realpath(candidate)).is_relative_to(Path(os.path.realpath(self._project_root)))
            ):
                raise ValueError(f"Memory path escapes untrusted project root: {'/'.join(parts)}")
        return candidate

    def get_memory_file_path(self, name: str) -> Path:
        name = self._sanitize_name(name)
        parts = self._validate_relative_segments(name)

        if self._is_global(name):
            if name == self.GLOBAL_TOPIC:
                raise ValueError(
                    f'Bare "{self.GLOBAL_TOPIC}" is not a valid memory name. Use "{self.GLOBAL_TOPIC}/<name>" to address a global memory.'
                )
            # Strip "global/" prefix and resolve against global dir
            sub_name = name[len(self.GLOBAL_TOPIC) + 1 :]
            return self._resolve_memory_path(self._global_memory_dir, sub_name.split("/"), forbid_symlinks=False)

        # Project-local memory
        assert self._project_memory_dir is not None, "Project dir was not passed at initialization"
        return self._resolve_memory_path(self._project_memory_dir, parts, forbid_symlinks=not self._is_trusted)

    def _check_write_access(self, name: str, is_tool_context: bool) -> None:
        # in tool context, memories can be read-only
        if is_tool_context and self._is_read_only_memory(name):
            raise PermissionError(f"Attempted to write to read_only memory: '{name}')")

    def load_memory(self, name: str) -> str:
        name = self._sanitize_name(name)
        memory_file_path = self.get_memory_file_path(name)
        self._check_not_ignored(name)
        if not memory_file_path.exists():
            raise FileNotFoundError(f"Memory named '{name}' not found")
        with open(memory_file_path, encoding=self._encoding) as f:
            return f.read()

    def save_memory(self, name: str, content: str, is_tool_context: bool) -> str:
        name = self._sanitize_name(name)
        memory_file_path = self.get_memory_file_path(name)
        self._check_not_ignored(name)
        self._check_write_access(name, is_tool_context)
        memory_file_path.parent.mkdir(parents=True, exist_ok=True)
        normalized_content = content.replace("\r\n", "\n")
        if not self._is_global(name) and not self._is_trusted:
            write_bytes_atomic(str(memory_file_path), normalized_content.encode(self._encoding), forbid_symlink=True)
        else:
            write_file_atomic(str(memory_file_path), normalized_content, encoding=self._encoding)
        return f"Memory {name} written."

    class MemoriesList:
        def __init__(self) -> None:
            self.memories: list[str] = []
            self.read_only_memories: list[str] = []

        def __len__(self) -> int:
            return len(self.memories) + len(self.read_only_memories)

        def add(self, memory_name: str, is_read_only: bool) -> None:
            if is_read_only:
                self.read_only_memories.append(memory_name)
            else:
                self.memories.append(memory_name)

        def extend(self, other: "MemoryManager.MemoriesList") -> None:
            self.memories.extend(other.memories)
            self.read_only_memories.extend(other.read_only_memories)

        def to_dict(self) -> dict[str, list[str]]:
            result = {}
            if self.memories:
                result["memories"] = sorted(self.memories)
            if self.read_only_memories:
                result["read_only_memories"] = sorted(self.read_only_memories)
            return result

        def get_full_list(self) -> list[str]:
            return sorted(self.memories + self.read_only_memories)

    @staticmethod
    def _iter_memory_files(search_dir: Path, *, follow_symlinks: bool = True) -> Iterator[Path]:
        """Yields every ``*.md`` file under ``search_dir`` with per-branch cycle protection and optional symlink refusal."""

        def _walk(current_dir: Path, ancestors: frozenset[str]) -> Iterator[Path]:
            real_dir = os.path.normcase(os.path.realpath(current_dir))
            if real_dir in ancestors:
                return
            next_ancestors = ancestors | {real_dir}
            try:
                with os.scandir(current_dir) as it:
                    entries = list(it)
            except OSError:
                return

            # traverse non-symlink directories before symlinked aliases
            subdirs: list[os.DirEntry[str]] = []
            for entry in entries:
                if not follow_symlinks and is_symlink_or_junction(entry):
                    continue
                try:
                    is_dir = entry.is_dir(follow_symlinks=follow_symlinks)
                except OSError:
                    continue
                if is_dir:
                    subdirs.append(entry)
                elif entry.name.endswith(".md"):
                    try:
                        is_file = entry.is_file(follow_symlinks=follow_symlinks)
                    except OSError:
                        continue
                    if is_file:
                        yield Path(entry.path)

            subdirs.sort(key=lambda e: (is_symlink_or_junction(e), e.name))
            for subdir in subdirs:
                yield from _walk(Path(subdir.path), next_ancestors)

        yield from _walk(search_dir, frozenset())

    def _resolve_topic_dir(self, base_dir: Path, topic: str, *, forbid_symlinks: bool) -> Path:
        clean_topic = topic.replace("\\", "/").strip("/")
        if not clean_topic:
            return base_dir
        parts = self._validate_relative_segments(clean_topic, label="Memory topic")
        dir_path = base_dir.joinpath(*parts)
        if not Path(os.path.normpath(dir_path)).is_relative_to(Path(os.path.normpath(base_dir))):
            raise ValueError(f"Memory topic resolves outside the memories directory. Got: {topic}")
        if forbid_symlinks:
            self._assert_project_memory_root_safe()
            cur = base_dir
            for comp in parts:
                cur = cur / comp
                if is_symlink_or_junction(cur):
                    raise ValueError(f"Refusing symlink/junction in untrusted project memory topic: {topic}")
            if not Path(os.path.realpath(dir_path)).is_relative_to(Path(os.path.realpath(base_dir))):
                raise ValueError(f"Memory topic escapes untrusted project memories directory: {topic}")
            if (
                self._project_root is not None
                and self._data_folder_within_project_root()
                and not Path(os.path.realpath(dir_path)).is_relative_to(Path(os.path.realpath(self._project_root)))
            ):
                raise ValueError(f"Memory topic escapes untrusted project root: {topic}")
        return dir_path

    def _list_memories(self, search_dir: Path, base_dir: Path, prefix: str = "", *, follow_symlinks: bool = True) -> MemoriesList:
        result = self.MemoriesList()
        if not search_dir.exists():
            return result
        for md_file in self._iter_memory_files(search_dir, follow_symlinks=follow_symlinks):
            rel = str(md_file.relative_to(base_dir).with_suffix("")).replace(os.sep, "/")
            if not prefix and (rel == self.GLOBAL_TOPIC or rel.startswith(self.GLOBAL_TOPIC + "/")):
                log.warning(
                    "Skipping project memory %r at %s because '%s' is reserved for global memories.",
                    rel,
                    md_file,
                    self.GLOBAL_TOPIC,
                )
                continue
            memory_name = prefix + rel
            if self._is_ignored_memory(memory_name):
                continue
            result.add(memory_name, is_read_only=self._is_read_only_memory(memory_name))
        return result

    def list_global_memories(self, subtopic: str = "") -> MemoriesList:
        dir_path = (
            self._resolve_topic_dir(self._global_memory_dir, subtopic, forbid_symlinks=False) if subtopic else self._global_memory_dir
        )
        return self._list_memories(dir_path, self._global_memory_dir, self.GLOBAL_TOPIC + "/", follow_symlinks=True)

    def list_project_memories(self, topic: str = "") -> MemoriesList:
        assert self._project_memory_dir is not None, "Project dir was not passed at initialization"
        if not self._is_trusted and not self._is_project_memory_root_safe():
            if topic:
                self._assert_project_memory_root_safe()
            return self.MemoriesList()
        dir_path = (
            self._resolve_topic_dir(self._project_memory_dir, topic, forbid_symlinks=not self._is_trusted)
            if topic
            else self._project_memory_dir
        )
        return self._list_memories(dir_path, self._project_memory_dir, follow_symlinks=self._is_trusted)

    def list_memories(self, topic: str = "") -> MemoriesList:
        """
        Lists all memories, optionally filtered by topic.
        If the topic is omitted, both global and project-specific memories are returned.
        """
        memories: MemoryManager.MemoriesList

        if topic:
            clean_topic = topic.replace("\\", "/").strip("/")
            if self._is_global(clean_topic):
                topic_parts = clean_topic.split("/")
                subtopic = "/".join(topic_parts[1:])
                memories = self.list_global_memories(subtopic=subtopic)
            else:
                memories = self.list_project_memories(topic=clean_topic)
        else:
            memories = self.list_project_memories()
            memories.extend(self.list_global_memories())

        return memories

    def delete_memory(self, name: str, is_tool_context: bool) -> str:
        name = self._sanitize_name(name)
        memory_file_path = self.get_memory_file_path(name)
        self._check_not_ignored(name)
        self._check_write_access(name, is_tool_context)
        if not memory_file_path.exists():
            return f"Memory {name} not found."
        memory_file_path.unlink()
        return f"Memory {name} deleted."

    def move_memory(self, old_name: str, new_name: str, is_tool_context: bool) -> str:
        """
        Rename or move a memory file.
        Moving between global and project scope (e.g. "global/foo" -> "bar") is supported.
        """
        old_name = self._sanitize_name(old_name)
        new_name = self._sanitize_name(new_name)
        old_path = self.get_memory_file_path(old_name)
        new_path = self.get_memory_file_path(new_name)
        self._check_not_ignored(old_name)
        self._check_not_ignored(new_name)
        self._check_write_access(old_name, is_tool_context)
        self._check_write_access(new_name, is_tool_context)

        if not old_path.exists():
            raise FileNotFoundError(f"Memory {old_name} not found.")

        is_case_only_rename = False
        if new_path.exists() or os.path.lexists(new_path):
            try:
                is_case_only_rename = (
                    not is_symlink_or_junction(old_path)
                    and not is_symlink_or_junction(new_path)
                    and os.path.samefile(old_path.parent, new_path.parent)
                    and old_path.name.casefold() == new_path.name.casefold()
                    and old_path.name != new_path.name
                    and os.path.samefile(old_path, new_path)
                )
            except OSError:
                is_case_only_rename = False
            if not is_case_only_rename:
                raise FileExistsError(f"Memory {new_name} already exists.")

        new_path.parent.mkdir(parents=True, exist_ok=True)
        if is_case_only_rename:
            # perform two-step rename via a unique sibling name so case-insensitive filesystems update casing
            tmp_sibling = old_path.with_name(f".{old_path.name}.{os.getpid()}.{id(self)}.rename.tmp")
            os.rename(old_path, tmp_sibling)
            try:
                if os.path.lexists(new_path):
                    raise FileExistsError(f"Memory {new_name} already exists.")
                os.rename(tmp_sibling, new_path)
            except BaseException:
                if os.path.lexists(tmp_sibling) and not os.path.lexists(old_path):
                    try:
                        os.rename(tmp_sibling, old_path)
                    except OSError:
                        pass
                raise
        else:
            self._move_file_exclusively(old_path, new_path, new_name)

        return f"Memory renamed from {old_name} to {new_name}."

    @staticmethod
    def _move_file_exclusively(old_path: Path, new_path: Path, new_name: str) -> None:
        """Move ``old_path`` to ``new_path`` without overwriting an existing destination or leaving partial copies."""
        # attempt atomic same-filesystem exclusive link+unlink on POSIX
        if os.name == "posix":
            try:
                os.link(old_path, new_path)
            except FileExistsError as exc:
                raise FileExistsError(f"Memory {new_name} already exists.") from exc
            except OSError:
                pass
            else:
                try:
                    old_path.unlink()
                except BaseException:
                    try:
                        new_path.unlink()
                    except OSError:
                        pass
                    raise
                return

        # try direct same-filesystem rename when destination does not exist; fall back to atomic cross-FS copy
        if new_path.exists():
            raise FileExistsError(f"Memory {new_name} already exists.")
        try:
            os.rename(old_path, new_path)
            return
        except FileExistsError as exc:
            raise FileExistsError(f"Memory {new_name} already exists.") from exc
        except OSError:
            pass

        # cross-filesystem fallback: write full bytes + fsync into destination dir before exclusive move
        import stat
        import tempfile

        raw_bytes = old_path.read_bytes()
        try:
            old_mode = stat.S_IMODE(os.stat(old_path).st_mode)
        except OSError:
            old_mode = None
        fd, tmp_name = tempfile.mkstemp(dir=str(new_path.parent), prefix=new_path.name + ".", suffix=".tmp")
        tmp_path = Path(tmp_name)
        fd_owned = True
        try:
            f = os.fdopen(fd, "wb")
            fd_owned = False
            with f:
                f.write(raw_bytes)
                f.flush()
                os.fsync(f.fileno())
            if old_mode is not None:
                try:
                    os.chmod(tmp_path, old_mode)
                except OSError:
                    pass
            if os.name == "posix":
                try:
                    os.link(tmp_path, new_path)
                except FileExistsError as exc:
                    raise FileExistsError(f"Memory {new_name} already exists.") from exc
                except OSError:
                    if new_path.exists() or os.path.lexists(new_path):
                        raise FileExistsError(f"Memory {new_name} already exists.")
                    os.rename(tmp_path, new_path)
                else:
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass
            else:
                if new_path.exists() or os.path.lexists(new_path):
                    raise FileExistsError(f"Memory {new_name} already exists.")
                os.rename(tmp_path, new_path)
        except BaseException:
            if fd_owned:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if os.path.lexists(tmp_path):
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
            raise
        try:
            old_path.unlink()
        except BaseException:
            try:
                if new_path.exists():
                    new_path.unlink()
            except OSError:
                pass
            raise

    def rename_memory_and_propagate_references(self, old_name: str, new_name: str, is_tool_context: bool) -> tuple[str, int]:
        """
        Renames a memory and updates every ``mem:OLD_NAME`` reference in the memories which
        accept writes in the given context.

        Memories whose content does not contain a reference to ``old_name`` are left
        untouched (no spurious mtime changes); those that do are rewritten via
        :meth:`save_memory`. References in a memory which does not accept writes (a read-only
        memory in a tool context) are not affected and remain reported as stale by
        :meth:`validate_referential_integrity`.

        :param old_name: the current memory name (the source of the rename)
        :param new_name: the target memory name
        :param is_tool_context: forwarded to :meth:`save_memory` for read-only enforcement
        :return: a tuple of (rename message returned by :meth:`move_memory`, total number of
            ``mem:`` reference occurrences rewritten in those memories).
        """
        # pre-validate all readable memories and compute planned updates before mutating disk
        sanitized_old = self._sanitize_name(old_name)
        sanitized_new = self._sanitize_name(new_name)
        old_path = self.get_memory_file_path(old_name)
        try:
            old_real_key = os.path.normcase(os.path.realpath(old_path))
        except OSError:
            old_real_key = None
        memories_list = self.list_memories()
        pre_target_names = sorted(memories_list.memories) if is_tool_context else memories_list.get_full_list()

        def _is_canonical_memory_path(path: Path) -> bool:
            try:
                return os.path.normcase(os.path.abspath(path)) == os.path.normcase(os.path.realpath(path))
            except OSError:
                return True

        # deduplicate physical memory files reachable through symlink aliases, preferring canonical paths
        dedup_targets: list[tuple[str, Path, bool]] = []
        seen_real_keys: set[str] = set()
        candidates_with_paths: list[tuple[str, Path]] = []
        for memory_name in pre_target_names:
            mem_path = self.get_memory_file_path(memory_name)
            candidates_with_paths.append((memory_name, mem_path))
        candidates_with_paths.sort(key=lambda item: (not _is_canonical_memory_path(item[1]), item[0]))
        for memory_name, mem_path in candidates_with_paths:
            try:
                real_key = os.path.normcase(os.path.realpath(mem_path))
            except OSError:
                real_key = os.path.normcase(os.path.abspath(mem_path))
            if real_key in seen_real_keys:
                continue
            seen_real_keys.add(real_key)
            is_old_file = memory_name == sanitized_old or (old_real_key is not None and real_key == old_real_key)
            if not is_old_file and old_path.exists() and mem_path.exists():
                try:
                    is_old_file = os.path.samefile(mem_path, old_path)
                except OSError:
                    is_old_file = False
            dedup_targets.append((memory_name, mem_path, is_old_file))
        dedup_targets.sort(key=lambda item: item[0])

        canonical_old_name = next((name for name, _p, is_old in dedup_targets if is_old), sanitized_old)
        old_names_to_rewrite: list[str] = []
        for candidate_old in (canonical_old_name, sanitized_old, old_name):
            if candidate_old and candidate_old not in old_names_to_rewrite:
                old_names_to_rewrite.append(candidate_old)

        planned_updates: list[tuple[str, str, str, int]] = []
        for memory_name, _mem_path, is_old_file in dedup_targets:
            content = self.load_memory(memory_name)
            updated_content = content
            n_replacements = 0
            for candidate_old in old_names_to_rewrite:
                updated_content, count = self.rename_references_to_memory(updated_content, candidate_old, sanitized_new)
                n_replacements += count
            if n_replacements > 0:
                target_name = sanitized_new if is_old_file else memory_name
                planned_updates.append((target_name, content, updated_content, n_replacements))

        renaming_message = self.move_memory(old_name, new_name, is_tool_context=is_tool_context)

        written_backups: list[tuple[str, str]] = []
        total_updates = 0
        try:
            for target_name, original_content, updated_content, n_replacements in planned_updates:
                # record rollback entry before writing so an interrupt after os.replace still restores the file
                written_backups.append((target_name, original_content))
                self.save_memory(target_name, updated_content, is_tool_context=is_tool_context)
                total_updates += n_replacements
        except BaseException:
            # restore already-rewritten memories and reverse the rename on mid-batch failure
            for target_name, original_content in reversed(written_backups):
                try:
                    self.save_memory(target_name, original_content, is_tool_context=is_tool_context)
                except Exception:
                    log.exception("Failed to roll back memory '%s' after propagation failure", target_name)
            try:
                self.move_memory(new_name, old_name, is_tool_context=is_tool_context)
            except Exception:
                log.exception("Failed to roll back memory rename '%s' -> '%s'", new_name, old_name)
            raise
        return renaming_message, total_updates

    def edit_memory(
        self,
        name: str,
        needle: str,
        repl: str,
        mode: Literal["literal", "regex"],
        allow_multiple_occurrences: bool,
        is_tool_context: bool,
        regex_multiline: bool = True,
    ) -> str:
        """
        Edit a memory by replacing content matching a pattern.

        :param name: the memory name
        :param needle: the string or regex to search for
        :param repl: the replacement string
        :param mode: "literal" or "regex"
        :param allow_multiple_occurrences:
        :param is_tool_context: whether the call originates from a tool invocation (affects write-access checks)
        :param regex_multiline: whether to apply multi-line regex matching, enabling the flags re.DOTALL and re.MULTILINE
        """
        name = self._sanitize_name(name)
        memory_file_path = self.get_memory_file_path(name)
        self._check_not_ignored(name)
        self._check_write_access(name, is_tool_context)
        if not memory_file_path.exists():
            raise FileNotFoundError(f"Memory {name} not found.")
        with open(memory_file_path, encoding=self._encoding) as f:
            original_content = f.read()
            newline = f.newlines if isinstance(f.newlines, str) else None
        replacer = ContentReplacer(mode=mode, allow_multiple_occurrences=allow_multiple_occurrences, regex_multiline=regex_multiline)
        updated_content = replacer.replace(original_content, needle, repl).replace("\r\n", "\n")
        if not self._is_global(name) and not self._is_trusted:
            effective_newline = newline if newline is not None else os.linesep
            serialized = updated_content.replace("\n", effective_newline) if effective_newline != "\n" else updated_content
            write_bytes_atomic(str(memory_file_path), serialized.encode(self._encoding), forbid_symlink=True)
        else:
            write_file_atomic(str(memory_file_path), updated_content, encoding=self._encoding, newline=newline)
        return f"Memory {name} edited successfully."

    def validate_referential_integrity(
        self, include_unmarked: bool = True, include_fuzzy_matching: bool = True
    ) -> ReferentialIntegrityReport:
        """
        Validates referential integrity across this manager's memories.

        Thin wrapper around :meth:`MemoryReferenceAnalyzer.validate_referential_integrity`;
        see that method for the full description of behavior and parameters.
        """
        return MemoryReferenceAnalyzer(self).validate_referential_integrity(
            include_unmarked=include_unmarked,
            include_fuzzy_matching=include_fuzzy_matching,
        )

    def auto_prefix_bare_references(
        self,
        include_flat_names: bool = False,
        include_read_only: bool = False,
        include_global: bool = False,
        dry_run: bool = False,
    ) -> AutofixReport:
        """
        Rewrites bare occurrences of existing memory names to include the ``mem:`` prefix.

        Thin wrapper around :meth:`MemoryReferenceAnalyzer.auto_prefix_bare_references`;
        see that method for the full description of behavior and parameters.
        """
        return MemoryReferenceAnalyzer(self).auto_prefix_bare_references(
            include_flat_names=include_flat_names,
            include_read_only=include_read_only,
            include_global=include_global,
            dry_run=dry_run,
        )
