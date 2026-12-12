# SPDX-License-Identifier: GPL-3.0-or-later

import logging
import os
import os.path
import threading
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from sensai.util.logging import LogTime

from serena.config.serena_config import ProjectConfig, SerenaPaths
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


@dataclass(frozen=True)
class _TrackedSourceFile:
    resolved_path: Path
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

    def _collect_external_additional_folder_stats(
        self,
        project_root_resolved: Path,
        language_servers: Sequence[SolidLanguageServer],
        current: dict[str, _TrackedSourceFile],
    ) -> None:
        """Scan external (out-of-project-root) additional workspace folders configured on active language servers."""
        is_trusted_fn = getattr(self._project, "is_trusted", None)
        follow_symlinks = bool(is_trusted_fn()) if callable(is_trusted_fn) else True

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

        for ext_root, root_servers in external_roots_to_servers.values():
            visited_dirs: set[str] = set()
            stack: list[Path] = [ext_root]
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
                                if not follow_symlinks and entry.is_symlink():
                                    continue
                                if entry.is_dir(follow_symlinks=follow_symlinks):
                                    if all(ls.is_ignored_dirname(entry.name) for ls in root_servers):
                                        continue
                                    stack.append(Path(entry.path))
                                elif entry.is_file(follow_symlinks=follow_symlinks):
                                    if not any(ls.get_source_fn_matcher().is_relevant_filename(entry.name) for ls in root_servers):
                                        continue
                                    stat = entry.stat(follow_symlinks=follow_symlinks)
                                    lexical_path = Path(entry.path)
                                    resolved_path = lexical_path.resolve()
                                    norm_key = os.path.normcase(str(resolved_path))
                                    if norm_key not in current:
                                        rel_path = PathUtils.get_relative_path(str(lexical_path), self._project.project_root)
                                        open_path = rel_path if rel_path is not None else str(lexical_path)
                                        current[norm_key] = _TrackedSourceFile(
                                            resolved_path=resolved_path,
                                            open_path=open_path,
                                            lexical_name=entry.name,
                                            is_project_file=False,
                                            external_root=ext_root,
                                            stat_sig=(stat.st_mtime_ns, stat.st_size),
                                        )
                            except OSError:
                                continue
                except OSError:
                    continue

    @staticmethod
    def _ls_owns_external_root(ls: SolidLanguageServer, external_root: Path) -> bool:
        target_norm = os.path.normcase(str(external_root))
        additional = getattr(ls, "_abs_workspace_folders_additional", None)
        if isinstance(additional, list | tuple):
            return any(isinstance(ws, str) and os.path.normcase(str(Path(ws).resolve())) == target_norm for ws in additional)
        return False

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
            project_root_resolved = Path(self._project.project_root).resolve()

            current: dict[str, _TrackedSourceFile] = {}
            for source_file in self._project.gather_source_files():
                try:
                    stat = source_file.dir_entry.stat()
                    resolved_path = Path(self._project.project_root, source_file.rel_path).resolve()
                    norm_key = os.path.normcase(str(resolved_path))
                    current[norm_key] = _TrackedSourceFile(
                        resolved_path=resolved_path,
                        open_path=source_file.rel_path,
                        lexical_name=os.path.basename(source_file.rel_path),
                        is_project_file=True,
                        external_root=None,
                        stat_sig=(stat.st_mtime_ns, stat.st_size),
                    )
                except OSError:
                    continue

            self._collect_external_additional_folder_stats(project_root_resolved, language_servers, current)

            previous = self._freshness_last_seen_stats
            self._freshness_last_seen_stats = current

            if previous is None:
                return 0

            # compute the set of individual events (created, changed, deleted)
            events: list[tuple[_TrackedSourceFile, FileChangeType]] = []
            for norm_key, tracked in current.items():
                prev_entry = previous.get(norm_key)
                if prev_entry is None:
                    events.append((tracked, FileChangeType.Created))
                elif tracked.stat_sig != prev_entry.stat_sig:
                    events.append((tracked, FileChangeType.Changed))
            for norm_key, prev_tracked in previous.items():
                if norm_key not in current:
                    events.append((prev_tracked, FileChangeType.Deleted))

            if not events:
                return 0

            # create the didChangeWatchedFiles notification
            changes: list[FileEvent] = [{"uri": tracked.resolved_path.as_uri(), "type": change_type} for tracked, change_type in events]
            params: DidChangeWatchedFilesParams = {"changes": changes}
            created_entries = [tracked for tracked, change_type in events if change_type == FileChangeType.Created]
            changed_paths = [tracked.resolved_path for tracked, change_type in events if change_type == FileChangeType.Changed]

            for ls in language_servers:
                # send the didChangeWatchedFiles notification to the language server
                try:
                    ls.server.notify.did_change_watched_files(params)
                except Exception as e:
                    log.error("Failed to notify language server of watched file changes", exc_info=e)

                # Resync any open buffers whose backing files changed externally so servers that keep
                # open documents authoritative over watched-file events (e.g. MATLAB LS, pyright)
                # immediately receive textDocument/didChange.
                for abs_path in changed_paths:
                    try:
                        ls.resync_open_buffer_for_path(abs_path)
                    except Exception as e:
                        log.error(f"Failed to resync open buffer for changed file {abs_path!r}", exc_info=e)

                # A didChangeWatchedFiles(Created) notification alone is not enough for every backend
                # (observed with pyright) to fold a brand-new file into its cross-file reference graph;
                # an open/close cycle forces the parse+bind that Serena's own file tools trigger via
                # SolidLanguageServer.open_file().
                relevant_created_paths: list[str] = []
                for tracked in created_entries:
                    if tracked.is_project_file:
                        if ls.is_ignored_path(tracked.open_path, ignore_unsupported_files=True):
                            continue
                    else:
                        if tracked.external_root is None or not self._ls_owns_external_root(ls, tracked.external_root):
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
