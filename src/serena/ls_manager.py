# SPDX-License-Identifier: GPL-3.0-or-later

import logging
import os
import os.path
import sys
import threading
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from sensai.util.logging import LogTime

from serena.config.serena_config import ProjectConfig, SerenaPaths
from serena.util.file_system import is_symlink_or_junction
from solidlsp import SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig, LanguageServerIdLike
from solidlsp.ls_utils import PathUtils
from solidlsp.lsp_protocol_handler.lsp_types import DidChangeWatchedFilesParams, FileChangeType, FileEvent
from solidlsp.settings import SolidLSPSettings

if TYPE_CHECKING:
    from .project import Project

log = logging.getLogger(__name__)


class LanguageServerManagerInitialisationError(Exception):
    def __init__(self, message: str):
        super().__init__(message)


class LanguageServerFactory:
    def __init__(
        self,
        project_root: str,
        project_config: ProjectConfig,
        project_data_path: str,
        encoding: str,
        ignored_patterns: list[str],
        ls_timeout: float | None = None,
        ls_specific_settings: dict | None = None,
        trace_lsp_communication: bool = False,
        is_project_trusted: bool = True,
    ):
        self.project_root = project_root
        self.project_config = project_config
        self.project_data_path = project_data_path
        self.encoding = encoding
        self.ignored_patterns = ignored_patterns
        self.ls_timeout = ls_timeout
        self.ls_specific_settings = ls_specific_settings
        self.trace_lsp_communication = trace_lsp_communication
        self.is_project_trusted = is_project_trusted

    def create_language_server(self, ls_id: LanguageServerIdLike) -> SolidLanguageServer:
        ls_config = LanguageServerConfig(
            workspace_folders=self.project_config.ls_workspace_folders,
            additional_workspace_folders=self.project_config.ls_additional_workspace_folders,
            ls_id=ls_id,
            ignored_paths=self.ignored_patterns,
            trace_lsp_communication=self.trace_lsp_communication,
            encoding=self.encoding,
            is_project_trusted=self.is_project_trusted,
        )

        log.info(f"Creating language server instance for {self.project_root}, language={ls_id}.")
        return SolidLanguageServer.create(
            ls_config,
            self.project_root,
            timeout=self.ls_timeout,
            solidlsp_settings=SolidLSPSettings(
                solidlsp_dir=SerenaPaths().serena_user_home_dir,
                project_data_path=self.project_data_path,
                ls_specific_settings=self.ls_specific_settings or {},
            ),
        )


class LanguageServerManager:
    """
    Manages one or more language servers for a project.
    """

    _CACHE_SAVE_INTERVAL = 30.0
    """
    the minimum time, in seconds, between two cache saves triggered by tool calls (see `save_all_caches_if_due`)
    """

    def __init__(
        self,
        language_servers: dict[LanguageServerIdLike, SolidLanguageServer],
        language_server_factory: LanguageServerFactory,
        project: "Project",
    ) -> None:
        """
        :param language_servers: a mapping from language to language server; the servers are assumed to be already started.
            The first server in the iteration order is used as the default server.
            All servers are assumed to serve the same project root.
        :param language_server_factory: factory for language server creation; if None, dynamic (re)creation of language servers
            is not supported
        """
        self._language_servers = language_servers
        self._language_server_factory = language_server_factory
        self._last_cache_save_time: float | None = None
        self._file_change_notifier = LanguageServerFileChangeNotifier(project, self)

    @property
    def _default_language_server(self) -> SolidLanguageServer:
        if len(self._language_servers) == 0:
            raise ValueError("No language servers available in the manager")
        return next(iter(self._language_servers.values()))

    @staticmethod
    def from_languages(
        languages: list[LanguageServerIdLike], factory: LanguageServerFactory, project: "Project"
    ) -> "LanguageServerManager":
        """
        Creates a manager with language servers for the given languages using the given factory.
        The language servers are started in parallel threads.

        :param languages: the languages for which to spawn language servers
        :param factory: the factory for language server creation
        :param project: the project for which the language servers are created
        :return: the instance
        """

        class StartLSThread(threading.Thread):
            def __init__(self, ls_id: LanguageServerIdLike):
                super().__init__(target=self._start_language_server, name="StartLS:" + ls_id.get_key())
                self.ls_id = ls_id
                self.language_server: SolidLanguageServer | None = None
                self.exception: Exception | None = None

            def _start_language_server(self) -> None:
                try:
                    with LogTime(f"Language server startup (ls_id={self.ls_id.get_key()})"):
                        self.language_server = factory.create_language_server(self.ls_id)
                        self.language_server.start()
                        if not self.language_server.is_running():
                            raise RuntimeError(f"Failed to start the language server {self.ls_id.get_key()}")
                except Exception as e:
                    log.error(f"Error starting language server {self.ls_id.get_key()}: {e}", exc_info=e)
                    self.exception = e

        # start language servers in parallel threads
        threads = []
        for language in languages:
            thread = StartLSThread(language)
            thread.start()
            threads.append(thread)

        # collect language servers and exceptions
        language_servers: dict[LanguageServerIdLike, SolidLanguageServer] = {}
        exceptions: dict[LanguageServerIdLike, Exception] = {}
        for thread in threads:
            thread.join()
            if thread.exception is not None:
                exceptions[thread.ls_id] = thread.exception
            elif thread.language_server is not None:
                language_servers[thread.ls_id] = thread.language_server

        # If any server failed to start up, raise an exception and stop all started language servers.
        # A server whose own thread raised has already stopped its own process, since
        # SolidLanguageServer.start() cleans up after itself on failure; only the servers that
        # started successfully (and are therefore absent from `exceptions`) still need stopping.
        # We intentionally fail fast here. The user's intention is to work with all the specified languages,
        # so if any of them is not available, it is better to make symbolic tool calls fail, bringing the issue to the
        # user's attention instead of silently continuing with a subset of the language servers and potentially
        # causing suboptimal agent behaviour.
        if exceptions:
            for ls in language_servers.values():
                ls.stop()
            failure_messages = "\n".join([f"{ls_id.get_key()}: {e}" for ls_id, e in exceptions.items()])
            raise LanguageServerManagerInitialisationError(f"Failed to start {len(exceptions)} language server(s):\n{failure_messages}")

        return LanguageServerManager(language_servers, factory, project)

    def _ensure_functional_ls(self, ls: SolidLanguageServer) -> SolidLanguageServer:
        if not ls.is_running():
            log.warning(f"Language server for language {ls.ls_id} is not running; restarting ...")
            ls = self.restart_language_server(ls.ls_id)
        return ls

    def _get_suitable_language_server(self, relative_path: str) -> SolidLanguageServer | None:
        """:param relative_path: relative path to a file"""
        for candidate in self._language_servers.values():
            if not candidate.is_ignored_path(relative_path, ignore_unsupported_files=True):
                return candidate
        return None

    def get_language_server(self, relative_path: str) -> SolidLanguageServer:
        """:param relative_path: relative path to a file"""
        ls: SolidLanguageServer | None = None
        if len(self._language_servers) > 1:
            if os.path.isdir(relative_path):
                raise ValueError(f"Expected a file path, but got a directory: {relative_path}")
            ls = self._get_suitable_language_server(relative_path)
        if ls is None:
            ls = self._default_language_server
        return self._ensure_functional_ls(ls)

    def _create_and_start_language_server(self, ls_id: LanguageServerIdLike) -> SolidLanguageServer:
        if self._language_server_factory is None:
            raise ValueError(f"No language server factory available to create language server for {ls_id}")
        language_server = self._language_server_factory.create_language_server(ls_id)
        language_server.start()
        self._language_servers[ls_id] = language_server
        return language_server

    def restart_language_server(self, ls_id: LanguageServerIdLike) -> SolidLanguageServer:
        """
        Forces recreation and restart of the language server for the given language.
        The previous instance is stopped first, releasing any processes it left behind.

        :param ls_id: the language server identifier
        :return: the newly created language server
        """
        if ls_id not in self._language_servers:
            raise ValueError(f"No language server for language {ls_id.get_key()} present; cannot restart")

        # keep the cache entries of the replaced server, which the new server loads from disk
        self._language_servers[ls_id].save_cache()

        self._stop_language_server(self._language_servers[ls_id])

        return self._create_and_start_language_server(ls_id)

    def add_language_server(self, ls_id: LanguageServerIdLike) -> SolidLanguageServer:
        """
        Dynamically adds a new language server for the given language.

        :param ls_id: the language server to add
        :return: the newly created language server
        """
        if ls_id in self._language_servers:
            raise ValueError(f"Language server {ls_id.get_key()} already present")
        return self._create_and_start_language_server(ls_id)

    def remove_language_server(self, ls_id: LanguageServerIdLike, save_cache: bool = False) -> None:
        """
        Removes the language server for the given language, stopping it if it is running.

        :param ls_id: the language
        """
        if ls_id not in self._language_servers:
            raise ValueError(f"No language server for language {ls_id.get_key()} present; cannot remove")
        ls = self._language_servers.pop(ls_id)
        self._stop_language_server(ls, save_cache=save_cache)

    def get_active_language_server_ids(self) -> list[LanguageServerIdLike]:
        """
        Returns the list of languages for which language servers are currently managed.

        :return: list of languages
        """
        return list(self._language_servers.keys())

    @staticmethod
    def _stop_language_server(ls: SolidLanguageServer, save_cache: bool = False, timeout: float = 2.0) -> None:
        if save_cache and ls.is_running():
            ls.save_cache()
        log.info(f"Stopping language server for language {ls.ls_id} ...")
        ls.stop(shutdown_timeout=timeout)

    def iter_language_servers(self) -> Iterator[SolidLanguageServer]:
        for ls in self._language_servers.values():
            yield self._ensure_functional_ls(ls)

    def stop_all(self, save_cache: bool = False, timeout: float = 2.0) -> None:
        """
        Stops all managed language servers.

        :param save_cache: whether to save the cache before stopping
        :param timeout: timeout for shutdown of each language server
        """
        for ls in self._language_servers.values():
            self._stop_language_server(ls, save_cache=save_cache, timeout=timeout)

    def save_all_caches(self) -> None:
        """
        Saves the caches of all managed language servers.
        """
        for ls in self.iter_language_servers():
            if ls.is_running():
                ls.save_cache()
        self._last_cache_save_time = time.monotonic()

    def save_all_caches_if_due(self) -> None:
        """
        Saves the caches of all managed language servers unless they were saved less than `_CACHE_SAVE_INTERVAL`
        seconds ago, such that frequent tool calls do not rewrite large caches every time.
        Changes not saved yet are saved when the language servers are stopped or restarted.
        """
        if self._last_cache_save_time is not None and time.monotonic() - self._last_cache_save_time < self._CACHE_SAVE_INTERVAL:
            return
        self.save_all_caches()

    def has_suitable_ls_for_file(self, relative_file_path: str) -> bool:
        return self._get_suitable_language_server(relative_file_path) is not None

    def sync_file_system_changes(self) -> int:
        """
        Polls the file system for changes to source files and notifies the language servers of any changes
        (particularly changes that happened outside of Serena's own file tools, which are not covered by
        the notifications sent by those tools/CodeEditor).

        :return: the number of individual file change events detected (0 if nothing changed).
        """
        log.info("Polling file system for changes to source files ...")
        num_changes = self._file_change_notifier.poll_and_notify()
        log.info(f"File system polling complete; {num_changes} change events sent to language servers.")
        return num_changes

    @contextmanager
    def hold_file_change_poll_lock(self) -> Iterator[None]:
        """
        Holds the file-change notifier's ``_poll_lock`` across a transactional workspace edit
        (strictly obeying ``transaction_lock -> _poll_lock -> buffer_reservation_lock``) so a
        concurrent poll cannot publish a stale ``didChangeWatchedFiles`` batch while paths are
        reserved and being mutated.
        """
        with self._file_change_notifier._poll_lock:
            yield

    def update_file_change_baseline(self, abs_paths: Sequence[Path | str], *, _poll_lock_held: bool = False) -> None:
        """
        Atomically updates the file-change polling baseline for ``abs_paths`` after a
        transactional workspace mutation commits or rolls back, preventing duplicate
        watched-file notifications on the next poll.
        """
        self._file_change_notifier.update_baseline_for_paths(abs_paths, _poll_lock_held=_poll_lock_held)


@dataclass(frozen=True)
class _TrackedSourceFile:
    resolved_path: Path
    lexical_path: Path
    open_path: str
    lexical_name: str
    is_project_file: bool
    external_root: Path | None
    stat_sig: tuple[int, int]


class LanguageServerFileChangeNotifier:
    """
    Detects changes to source files on disk and notifies language servers of those changes.
    """

    def __init__(self, project: "Project", language_server_manager: LanguageServerManager, initial_poll: bool = True) -> None:
        self._project = project
        self._language_server_manager = language_server_manager
        self._freshness_last_seen_stats: dict[str, _TrackedSourceFile] | None = None
        self._poll_lock = threading.Lock()

        if initial_poll:
            # Establish the baseline for the first poll; no notifications are sent on the first call.
            with LogTime("Initialising file change notifier (polling for baseline)"):
                self.poll_and_notify()

    _STAGING_PREFIXES: tuple[str, ...] = (".serena_rollback_", ".serena_caserename_", ".serena_caseundo_")

    @classmethod
    def _is_staging_name(cls, name: str) -> bool:
        return name.startswith(cls._STAGING_PREFIXES)

    @classmethod
    def _path_has_staging_component(cls, path_parts: Sequence[str]) -> bool:
        return any(cls._is_staging_name(part) for part in path_parts)

    @staticmethod
    def _build_external_roots_to_servers(
        project_root_resolved: Path,
        language_servers: Sequence[SolidLanguageServer],
    ) -> dict[str, tuple[Path, list[SolidLanguageServer]]]:
        external_roots_to_servers: dict[str, tuple[Path, list[SolidLanguageServer]]] = {}
        for ls in language_servers:
            additional = getattr(ls, "_abs_workspace_folders_additional", None)
            if not isinstance(additional, list | tuple):
                continue
            for folder in additional:
                if not isinstance(folder, str):
                    continue
                folder_path = Path(folder).resolve()
                if folder_path.is_relative_to(project_root_resolved) or not folder_path.is_dir():
                    continue
                key = os.path.normcase(str(folder_path))
                if key not in external_roots_to_servers:
                    external_roots_to_servers[key] = (folder_path, [])
                external_roots_to_servers[key][1].append(ls)
        return external_roots_to_servers

    def _walk_external_dir_into(
        self,
        start_dir: Path,
        ext_root: Path,
        root_servers: Sequence[SolidLanguageServer],
        follow_symlinks: bool,
        target: dict[str, _TrackedSourceFile],
    ) -> None:
        """Shared directory walker for external additional workspace roots (used by BOTH polling and baseline updates)."""
        visited_dirs: set[str] = set()
        stack: list[Path] = [start_dir]
        while stack:
            current_dir = stack.pop()
            try:
                dir_real = os.path.normcase(str(current_dir.resolve()))
            except OSError:
                continue
            if dir_real in visited_dirs:
                continue
            visited_dirs.add(dir_real)

            try:
                with os.scandir(current_dir) as entries:
                    for entry in entries:
                        try:
                            if self._is_staging_name(entry.name):
                                continue
                            if not follow_symlinks and is_symlink_or_junction(entry):
                                continue
                            if entry.is_dir(follow_symlinks=follow_symlinks):
                                if all(ls.is_ignored_dirname(entry.name) for ls in root_servers):
                                    continue
                                stack.append(Path(entry.path))
                            elif entry.is_file(follow_symlinks=follow_symlinks):
                                if not any(ls.get_source_fn_matcher().is_relevant_filename(entry.name) for ls in root_servers):
                                    continue
                                stat = entry.stat(follow_symlinks=follow_symlinks)
                                lexical_path = Path(os.path.abspath(entry.path))
                                resolved_path = lexical_path.resolve()
                                norm_key = os.path.normcase(str(resolved_path))
                                rel_path = PathUtils.get_relative_path(str(lexical_path), self._project.project_root)
                                open_path = rel_path if rel_path is not None else str(lexical_path)
                                candidate = _TrackedSourceFile(
                                    resolved_path=resolved_path,
                                    lexical_path=lexical_path,
                                    open_path=open_path,
                                    lexical_name=entry.name,
                                    is_project_file=False,
                                    external_root=ext_root,
                                    stat_sig=(stat.st_mtime_ns, stat.st_size),
                                )
                                if self._should_prefer_tracked_candidate(target.get(norm_key), candidate):
                                    target[norm_key] = candidate
                        except OSError:
                            continue
            except OSError:
                continue

    def _collect_external_additional_folder_stats(
        self,
        project_root_resolved: Path,
        language_servers: Sequence[SolidLanguageServer],
        current: dict[str, _TrackedSourceFile],
    ) -> None:
        """Scan external (out-of-project-root) additional workspace folders configured on active language servers."""
        is_trusted_fn = getattr(self._project, "is_trusted", None)
        follow_symlinks = bool(is_trusted_fn()) if callable(is_trusted_fn) else True
        external_roots_to_servers = self._build_external_roots_to_servers(project_root_resolved, language_servers)
        for ext_root, root_servers in external_roots_to_servers.values():
            self._walk_external_dir_into(ext_root, ext_root, root_servers, follow_symlinks, current)

    def _ls_owns_external_file(
        self,
        ls: SolidLanguageServer,
        lexical_path: Path,
        resolved_path: Path,
    ) -> bool:
        """
        Checks whether ``ls`` has ANY configured external additional workspace folder containing
        ``lexical_path`` or ``resolved_path`` with no staging or ignored ancestor directory for ``ls``.
        Supports nested external roots owned by distinct language servers.
        """
        additional = getattr(ls, "_abs_workspace_folders_additional", None)
        if not isinstance(additional, list | tuple):
            return False
        lexical_abs = Path(os.path.abspath(str(lexical_path)))
        for ws in additional:
            if not isinstance(ws, str):
                continue
            ext_root = Path(ws).resolve()
            rel_parts: tuple[str, ...] | None = None
            try:
                rel_parts = lexical_abs.relative_to(ext_root).parts
            except ValueError:
                try:
                    rel_parts = resolved_path.relative_to(ext_root).parts
                except ValueError:
                    continue
            ancestor_dirs = rel_parts[:-1]
            if any(self._is_staging_name(part) or ls.is_ignored_dirname(part) for part in ancestor_dirs):
                continue
            return True
        return False

    def _find_all_owning_external_roots(
        self,
        lexical_path: Path,
        resolved_path: Path,
        external_roots_to_servers: dict[str, tuple[Path, list[SolidLanguageServer]]],
    ) -> list[tuple[Path, list[SolidLanguageServer], tuple[str, ...]]]:
        """Finds ALL external roots containing ``lexical_path`` or ``resolved_path`` (supporting nested roots)."""
        lexical_abs = Path(os.path.abspath(str(lexical_path)))
        matches: list[tuple[Path, list[SolidLanguageServer], tuple[str, ...]]] = []
        for ext_root, root_servers in external_roots_to_servers.values():
            try:
                rel_lex = lexical_abs.relative_to(ext_root)
                matches.append((ext_root, root_servers, rel_lex.parts))
                continue
            except ValueError:
                pass
            try:
                rel_res = resolved_path.relative_to(ext_root)
                matches.append((ext_root, root_servers, rel_res.parts))
            except ValueError:
                pass
        return matches

    def _has_ignored_external_ancestor(
        self,
        ancestor_dir_parts: Sequence[str],
        root_servers: Sequence[SolidLanguageServer],
    ) -> bool:
        for part in ancestor_dir_parts:
            if self._is_staging_name(part) or all(ls.is_ignored_dirname(part) for ls in root_servers):
                return True
        return False

    def update_baseline_for_paths(self, abs_paths: Sequence[Path | str], *, _poll_lock_held: bool = False) -> None:
        """
        Updates ``_freshness_last_seen_stats`` under ``_poll_lock`` for paths modified,
        created, or deleted by a transactional workspace edit, sharing the exact same
        project/external eligibility, lexical ancestor ignore-dir filtering, and owning-root
        server rules as :meth:`poll_and_notify`.

        When called inside a transaction already holding ``_poll_lock`` via
        :meth:`LanguageServerManager.hold_file_change_poll_lock`, pass ``_poll_lock_held=True``
        to avoid recursively acquiring the non-reentrant lock.
        """
        if _poll_lock_held:
            self._update_baseline_for_paths_locked(abs_paths)
        else:
            with self._poll_lock:
                self._update_baseline_for_paths_locked(abs_paths)

    @staticmethod
    def _exact_case_lexists(path_obj: Path | str, *, _dir_cache: dict[str, set[str]] | None = None) -> bool:
        """
        Full multi-component case-exact existence check.
        On case-sensitive filesystems this equals ``os.path.lexists``; on Windows it checks
        every component against ``os.listdir`` so stale pre-rename casing (e.g. ``@FooCls``
        or ``@FooCls/Class.m`` after ``@FooCls -> @foocls``) returns ``False``.
        """
        abs_path = os.path.abspath(str(path_obj))
        if not os.path.lexists(abs_path):
            return False
        if sys.platform != "win32":
            return True
        drive, tail = os.path.splitdrive(abs_path)
        cur = (drive + os.sep) if drive else os.sep
        parts = [p for p in tail.split(os.sep) if p]
        for part in parts:
            if _dir_cache is not None and cur in _dir_cache:
                names = _dir_cache[cur]
            else:
                try:
                    names = set(os.listdir(cur))
                except OSError:
                    return True
                if _dir_cache is not None:
                    _dir_cache[cur] = names
            if part not in names:
                return False
            cur = os.path.join(cur, part)
        return True

    @staticmethod
    def _should_prefer_tracked_candidate(
        existing: _TrackedSourceFile | None,
        candidate: _TrackedSourceFile,
    ) -> bool:
        """
        Deterministic, order-independent alias-deduplication rule shared by BOTH
        :meth:`poll_and_notify` and :meth:`_update_baseline_for_paths_locked`:
        1. Project-root files beat external additional-workspace-folder entries.
        2. Direct (non-aliased, ``lexical_path == resolved_path``) entries beat symlink aliases.
        3. Among ties, lexicographically smaller lexical path wins deterministically.
        """
        if existing is None:
            return True

        def _rank(item: _TrackedSourceFile) -> tuple[int, int, str, str]:
            is_direct = os.path.normcase(str(item.lexical_path)) == os.path.normcase(str(item.resolved_path))
            lex_str = str(item.lexical_path)
            return (
                0 if item.is_project_file else 1,
                0 if is_direct else 1,
                lex_str.casefold(),
                lex_str,
            )

        return _rank(candidate) <= _rank(existing)

    @classmethod
    def _has_symlink_component_under_root(cls, lexical_path: Path, root: Path) -> bool:
        """
        Returns ``True`` if ``lexical_path`` is outside ``root`` or if ANY lexical path
        component at or below ``root`` is a symbolic link (or NTFS junction on Windows).
        Used when ``follow_symlinks=False`` (untrusted projects) to match polling traversal.
        """
        try:
            rel_parts = lexical_path.relative_to(root).parts
        except ValueError:
            return True
        cur = root
        for part in rel_parts:
            cur = cur / part
            try:
                if is_symlink_or_junction(cur):
                    return True
            except OSError:
                return True
        return False

    def _update_baseline_for_paths_locked(self, abs_paths: Sequence[Path | str]) -> None:
        stats = self._freshness_last_seen_stats
        if stats is None:
            return
        project_root_raw = getattr(self._project, "project_root", None)
        if not project_root_raw:
            return
        project_root_lexical = Path(os.path.abspath(project_root_raw))
        project_root_resolved = Path(project_root_raw).resolve()
        language_servers = list(self._language_server_manager.iter_language_servers())
        is_trusted_fn = getattr(self._project, "is_trusted", None)
        follow_symlinks = bool(is_trusted_fn()) if callable(is_trusted_fn) else True
        external_roots_to_servers = self._build_external_roots_to_servers(project_root_resolved, language_servers)
        exact_case_dir_cache: dict[str, set[str]] = {}
        recheck_targets: list[Path] = []

        def _evict_conflicting_lexical_alias(lexical_abs: Path, keep_norm_key: str) -> None:
            lex_norm_key = os.path.normcase(str(lexical_abs))
            for existing_key in list(stats.keys()):
                if existing_key != keep_norm_key and os.path.normcase(str(stats[existing_key].lexical_path)) == lex_norm_key:
                    old_tracked = stats.pop(existing_key)
                    recheck_targets.append(old_tracked.lexical_path)
                    if old_tracked.resolved_path.is_file():
                        recheck_targets.append(old_tracked.resolved_path)

        def _build_tracked_if_eligible(lexical_path: Path) -> tuple[str, _TrackedSourceFile] | None:
            if not self._exact_case_lexists(lexical_path, _dir_cache=exact_case_dir_cache):
                return None
            if not follow_symlinks and is_symlink_or_junction(lexical_path):
                return None
            try:
                resolved = lexical_path.resolve()
                stat = os.stat(lexical_path, follow_symlinks=follow_symlinks)
            except OSError:
                return None
            if not resolved.is_file():
                return None

            norm_key = os.path.normcase(str(resolved))
            lexical_abs = Path(os.path.abspath(str(lexical_path)))

            # Check project membership using lexical path first (retaining lexical symlink ancestry)
            rel_path: str | None = None
            is_project_file = False
            try:
                rel_lex = lexical_abs.relative_to(project_root_lexical)
                if not follow_symlinks and self._has_symlink_component_under_root(lexical_abs, project_root_lexical):
                    return None
                rel_path = str(rel_lex)
                is_project_file = True
                if self._path_has_staging_component(rel_lex.parts):
                    return None
            except ValueError:
                if follow_symlinks and resolved.is_relative_to(project_root_resolved):
                    rel_path = PathUtils.get_relative_path(str(resolved), self._project.project_root)
                    is_project_file = True
                    if rel_path is not None and self._path_has_staging_component(Path(rel_path).parts):
                        return None

            if is_project_file:
                if rel_path is None:
                    return None
                is_relevant = (
                    any(not ls.is_ignored_path(rel_path, ignore_unsupported_files=True) for ls in language_servers)
                    if language_servers
                    else not self._project.is_ignored_path(rel_path)
                )
                if not is_relevant:
                    return None
                return (
                    norm_key,
                    _TrackedSourceFile(
                        resolved_path=resolved,
                        lexical_path=lexical_abs,
                        open_path=rel_path,
                        lexical_name=lexical_abs.name,
                        is_project_file=True,
                        external_root=None,
                        stat_sig=(stat.st_mtime_ns, stat.st_size),
                    ),
                )

            # External additional workspace folder eligibility (exact parity with _walk_external_dir_into,
            # checking all containing external roots so nested roots with distinct owners are honored).
            ext_matches = self._find_all_owning_external_roots(lexical_abs, resolved, external_roots_to_servers)
            if not ext_matches or self._is_staging_name(lexical_abs.name):
                return None
            matched_root: Path | None = None
            for ext_root, root_servers, rel_parts in ext_matches:
                if not follow_symlinks and self._has_symlink_component_under_root(lexical_abs, ext_root):
                    continue
                ancestor_dirs = rel_parts[:-1]
                if not self._has_ignored_external_ancestor(ancestor_dirs, root_servers) and any(
                    ls.get_source_fn_matcher().is_relevant_filename(lexical_abs.name) for ls in root_servers
                ):
                    matched_root = ext_root
                    break
            if matched_root is None:
                return None
            open_rel = PathUtils.get_relative_path(str(lexical_abs), self._project.project_root)
            open_path = open_rel if open_rel is not None else str(lexical_abs)
            return (
                norm_key,
                _TrackedSourceFile(
                    resolved_path=resolved,
                    lexical_path=lexical_abs,
                    open_path=open_path,
                    lexical_name=lexical_abs.name,
                    is_project_file=False,
                    external_root=matched_root,
                    stat_sig=(stat.st_mtime_ns, stat.st_size),
                ),
            )

        def _record_file_if_eligible(lexical_path: Path, *, is_recheck: bool = False) -> None:
            built = _build_tracked_if_eligible(lexical_path)
            if built is None:
                return
            norm_key, candidate = built
            if not is_recheck:
                _evict_conflicting_lexical_alias(candidate.lexical_path, norm_key)
                # When recording a symlink alias, also queue its resolved target for Phase 3 so
                # an independently tracked direct file always wins via the shared tie-breaker.
                if os.path.normcase(str(candidate.lexical_path)) != norm_key and candidate.resolved_path.is_file():
                    recheck_targets.append(candidate.resolved_path)
            if self._should_prefer_tracked_candidate(stats.get(norm_key), candidate):
                stats[norm_key] = candidate

        def _purge_matching_entries(exact_keys: set[str], prefixes: set[str]) -> None:
            for existing_key in list(stats.keys()):
                tracked = stats[existing_key]
                tracked_lex_key = os.path.normcase(str(tracked.lexical_path))
                key_matched = existing_key in exact_keys or any(existing_key.startswith(pfx) for pfx in prefixes)
                lex_matched = tracked_lex_key in exact_keys or any(tracked_lex_key.startswith(pfx) for pfx in prefixes)
                if key_matched or lex_matched:
                    stats.pop(existing_key, None)
                    # Retain BOTH the incumbent lexical path AND resolved target for Phase 3
                    # revalidation and `_should_prefer_tracked_candidate` ranking so updating a
                    # non-winning alias (`z.m`) or direct ineligible target (`blob.txt`) refreshes
                    # the deterministic winner (`a.m`), while deleted/retargeted/stale-casing
                    # entries fail revalidation cleanly.
                    recheck_targets.append(tracked.lexical_path)
                    if tracked.resolved_path.is_file():
                        recheck_targets.append(tracked.resolved_path)

        # Normalize all inputs once, then execute deterministic three-phase reconciliation:
        # Phase 1: purge ALL stale lexical/resolved identities across ALL inputs BEFORE recording
        #          anything (eliminates order-dependence for `[newlink, oldlink]` & Windows sets).
        normalized_inputs: list[tuple[Path, Path]] = []
        all_exact_keys: set[str] = set()
        all_prefixes: set[str] = set()
        for raw_path in abs_paths:
            lexical_obj = Path(os.path.abspath(str(raw_path)))
            try:
                resolved = lexical_obj.resolve()
            except OSError:
                resolved = lexical_obj
            normalized_inputs.append((lexical_obj, resolved))
            norm_key = os.path.normcase(str(resolved))
            lex_norm_key = os.path.normcase(str(lexical_obj))
            all_exact_keys.add(norm_key)
            all_exact_keys.add(lex_norm_key)
            all_prefixes.add(norm_key.rstrip(os.sep) + os.sep)
            all_prefixes.add(lex_norm_key.rstrip(os.sep) + os.sep)

        if all_exact_keys or all_prefixes:
            _purge_matching_entries(all_exact_keys, all_prefixes)

        # Phase 2: record ALL surviving inputs passing full multi-component case-exact existence check
        # and (when untrusted) zero symlinked ancestor components.
        for lexical_obj, resolved in normalized_inputs:
            if not self._exact_case_lexists(lexical_obj, _dir_cache=exact_case_dir_cache):
                continue
            if not follow_symlinks and is_symlink_or_junction(lexical_obj):
                continue
            if os.path.isdir(lexical_obj):
                is_under_project_lexical = False
                try:
                    rel_proj_dir = lexical_obj.relative_to(project_root_lexical)
                    is_under_project_lexical = not self._path_has_staging_component(rel_proj_dir.parts)
                except ValueError:
                    is_under_project_lexical = False
                if (
                    is_under_project_lexical
                    and not follow_symlinks
                    and self._has_symlink_component_under_root(lexical_obj, project_root_lexical)
                ):
                    continue
                ext_matches = self._find_all_owning_external_roots(lexical_obj, resolved, external_roots_to_servers)
                if not is_under_project_lexical and ext_matches:
                    for ext_root, root_servers, rel_parts in ext_matches:
                        if not follow_symlinks and self._has_symlink_component_under_root(lexical_obj, ext_root):
                            continue
                        if not self._has_ignored_external_ancestor(rel_parts, root_servers):
                            self._walk_external_dir_into(lexical_obj, ext_root, root_servers, follow_symlinks, stats)
                else:
                    for walk_root, dirs, files in os.walk(lexical_obj, followlinks=follow_symlinks):
                        dirs[:] = [
                            d
                            for d in dirs
                            if not self._is_staging_name(d)
                            and (follow_symlinks or not is_symlink_or_junction(Path(walk_root, d)))
                            and (not language_servers or not all(ls.is_ignored_dirname(d) for ls in language_servers))
                        ]
                        for fname in files:
                            _record_file_if_eligible(Path(walk_root, fname))
            elif os.path.isfile(lexical_obj):
                _record_file_if_eligible(lexical_obj)

        # Phase 3: re-check ALL purged incumbents and aliased resolved targets using the shared
        # polling alias-deduplication rule so deterministic winners (direct targets or preferred
        # aliases) are retained with refreshed stat signatures while deleted/retargeted/ineligible
        # targets stay evicted.
        seen_recheck: set[tuple[str, str]] = set()
        for target_path in recheck_targets:
            dedup_key = (os.path.normcase(str(target_path)), str(target_path))
            if dedup_key in seen_recheck:
                continue
            seen_recheck.add(dedup_key)
            _record_file_if_eligible(target_path, is_recheck=True)

    def poll_and_notify(self) -> int:
        """
        Detects source files that were changed, created or deleted on disk since the last call
        and notifies every language server managed for this project via the LSP
        ``workspace/didChangeWatchedFiles`` notification (plus open-buffer ``didChange`` resync
        for changed files that remain open in a language server).

        This exists because Serena's own file and symbol tools notify the language server inline
        (via didOpen/didChange/didClose) when they edit a file, but edits made through any other
        channel (another editor, a second agent, a git checkout, a build step) are otherwise
        invisible to a warm language server, causing symbolic queries to answer from a stale index.

        Tracks source files under ``project_root`` (via :meth:`gather_source_files`, which covers
        in-repo ``ls_additional_workspace_folders``) as well as external out-of-repo
        ``ls_additional_workspace_folders`` configured on active language servers.
        Change detection compares the O(1) ``os.stat`` signature ``(st_mtime_ns, st_size)``,
        catching forward mtime updates, reverted mtimes, sub-second writes, and same-timestamp
        size changes (in-place edits that preserve both exact ``st_mtime_ns`` and byte length
        remain outside O(1)-stat polling).
        The entire scan, diff, baseline swap, and LSP notification sequence is serialized under
        ``_poll_lock`` so concurrent callers cannot commit out-of-order snapshots or emit phantom
        deletions.

        :return: the number of change events sent (0 if nothing changed, if no language server is
            running yet, or on the first call, which only establishes the baseline).
        """
        with self._poll_lock:
            language_servers = list(self._language_server_manager.iter_language_servers())
            project_root_raw = getattr(self._project, "project_root", None)
            if not project_root_raw:
                if self._freshness_last_seen_stats is None:
                    self._freshness_last_seen_stats = {}
                return 0
            project_root_resolved = Path(project_root_raw).resolve()

            current: dict[str, _TrackedSourceFile] = {}
            for source_file in self._project.gather_source_files():
                if self._path_has_staging_component(Path(source_file.rel_path).parts):
                    continue
                try:
                    stat = source_file.dir_entry.stat()
                    lexical_path = Path(os.path.abspath(os.path.join(self._project.project_root, source_file.rel_path)))
                    resolved_path = lexical_path.resolve()
                    norm_key = os.path.normcase(str(resolved_path))
                    candidate = _TrackedSourceFile(
                        resolved_path=resolved_path,
                        lexical_path=lexical_path,
                        open_path=source_file.rel_path,
                        lexical_name=os.path.basename(source_file.rel_path),
                        is_project_file=True,
                        external_root=None,
                        stat_sig=(stat.st_mtime_ns, stat.st_size),
                    )
                    if self._should_prefer_tracked_candidate(current.get(norm_key), candidate):
                        current[norm_key] = candidate
                except OSError:
                    continue

            self._collect_external_additional_folder_stats(project_root_resolved, language_servers, current)

            previous = self._freshness_last_seen_stats
            if previous is None:
                self._freshness_last_seen_stats = current
                return 0

            # Lock ordering: `_poll_lock -> buffer_reservation_lock` (never call `open_file()`
            # on paths currently reserved by an active workspace edit transaction!).
            # Check BOTH lexical and resolved identities so symlinked descendants inside a
            # reserved directory never escape reservation filtering.
            def _is_reserved_in_any_ls(tracked_file: _TrackedSourceFile) -> bool:
                return any(
                    ls.is_path_reserved(tracked_file.resolved_path, ignore_owner=True) is True
                    or ls.is_path_reserved(tracked_file.lexical_path, ignore_owner=True) is True
                    for ls in language_servers
                )

            # compute the set of individual events (created, changed, deleted), skipping any
            # paths currently reserved by an active transaction (preserving their previous
            # baseline entry so the transaction updates it atomically on commit/rollback).
            # Compare exact lexical path strings (not Path equality or normcase) so external
            # Windows case-only renames (`Foo.m -> foo.m`) and symlink alias switches (`a.m -> b.m`)
            # emit Deleted(old_lexical) + Created(new_lexical) even with identical stat_sig!
            events: list[tuple[_TrackedSourceFile, FileChangeType]] = []
            next_baseline = dict(current)
            for norm_key, tracked in current.items():
                prev_entry = previous.get(norm_key)
                if _is_reserved_in_any_ls(tracked) or (prev_entry is not None and _is_reserved_in_any_ls(prev_entry)):
                    if prev_entry is not None:
                        next_baseline[norm_key] = prev_entry
                    else:
                        next_baseline.pop(norm_key, None)
                    continue
                if prev_entry is None:
                    events.append((tracked, FileChangeType.Created))
                elif str(tracked.lexical_path) != str(prev_entry.lexical_path):
                    events.append((prev_entry, FileChangeType.Deleted))
                    events.append((tracked, FileChangeType.Created))
                elif tracked.stat_sig != prev_entry.stat_sig:
                    events.append((tracked, FileChangeType.Changed))
            for norm_key, prev_tracked in previous.items():
                if norm_key not in current:
                    if _is_reserved_in_any_ls(prev_tracked):
                        next_baseline[norm_key] = prev_tracked
                        continue
                    events.append((prev_tracked, FileChangeType.Deleted))

            self._freshness_last_seen_stats = next_baseline

            if not events:
                return 0

            # Emit watched-file notifications from lexical_path URIs (Deleted before Created before Changed)
            # so deleting a symlink alias emits Deleted(alias) rather than Deleted(outside_target).
            ordered_events = [
                *[item for item in events if item[1] == FileChangeType.Deleted],
                *[item for item in events if item[1] == FileChangeType.Created],
                *[item for item in events if item[1] == FileChangeType.Changed],
            ]
            changes: list[FileEvent] = [
                {"uri": tracked.lexical_path.as_uri(), "type": change_type} for tracked, change_type in ordered_events
            ]
            params: DidChangeWatchedFilesParams = {"changes": changes}
            created_entries = [tracked for tracked, change_type in ordered_events if change_type == FileChangeType.Created]
            changed_entries = [tracked for tracked, change_type in ordered_events if change_type == FileChangeType.Changed]

            for ls in language_servers:
                # send the didChangeWatchedFiles notification to the language server
                try:
                    ls.server.notify.did_change_watched_files(params)
                except Exception as e:
                    log.error("Failed to notify language server of watched file changes", exc_info=e)

                # Resync any open buffers whose backing files changed externally so servers that keep
                # open documents authoritative over watched-file events (e.g. MATLAB LS, pyright)
                # immediately receive textDocument/didChange.
                for tracked_changed in changed_entries:
                    if (
                        ls.is_path_reserved(tracked_changed.resolved_path, ignore_owner=True) is True
                        or ls.is_path_reserved(tracked_changed.lexical_path, ignore_owner=True) is True
                    ):
                        continue
                    try:
                        ls.resync_open_buffer_for_path(tracked_changed.resolved_path)
                    except Exception as e:
                        log.error(f"Failed to resync open buffer for changed file {tracked_changed.resolved_path!r}", exc_info=e)

                # A didChangeWatchedFiles(Created) notification alone is not enough for every backend
                # (observed with pyright) to fold a brand-new file into its cross-file reference graph;
                # an open/close cycle forces the parse+bind that Serena's own file tools trigger via
                # SolidLanguageServer.open_file().
                relevant_created_paths: list[str] = []
                for tracked in created_entries:
                    if (
                        ls.is_path_reserved(tracked.resolved_path, ignore_owner=True) is True
                        or ls.is_path_reserved(tracked.lexical_path, ignore_owner=True) is True
                    ):
                        continue
                    if tracked.is_project_file:
                        if ls.is_ignored_path(tracked.open_path, ignore_unsupported_files=True):
                            continue
                    else:
                        if not self._ls_owns_external_file(ls, tracked.lexical_path, tracked.resolved_path):
                            continue
                        if not ls.get_source_fn_matcher().is_relevant_filename(tracked.lexical_name):
                            continue
                    relevant_created_paths.append(tracked.open_path)

                if relevant_created_paths:
                    try:
                        ls.notify_files_created(relevant_created_paths)
                    except Exception as e:
                        log.error("Failed to notify language server of newly created files", exc_info=e)
                for open_path in relevant_created_paths:
                    try:
                        with ls.open_file(open_path):
                            pass
                    except Exception as e:
                        log.error(f"Failed to refresh newly created file {open_path!r} in language server", exc_info=e)

            return len(events)
