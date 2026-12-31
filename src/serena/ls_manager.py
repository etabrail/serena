# SPDX-License-Identifier: GPL-3.0-or-later

import logging
import os
import os.path
import sys
import threading
import time
from abc import ABC, abstractmethod
from collections import deque
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING

from sensai.util.logging import LogTime

from serena.config.serena_config import LanguageServerFileSystemSyncStrategy, ProjectConfig, SerenaPaths
from serena.util.file_system import is_symlink_or_junction
from serena.workspace_read import WorkspaceRead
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

    Lock ordering invariant (strictly acyclic across all threads):
    ``tx_lock -> _poll_lock -> ls_manager._lock -> (_buffer_reservation_lock | _published_diagnostics_condition)``
    """

    _CACHE_SAVE_INTERVAL = 30.0
    """
    the minimum time, in seconds, between two cache saves triggered by tool calls (see `save_all_caches_if_due`)
    """

    _IDLE_CHECK_INTERVAL = 60.0
    """
    the time, in seconds, between two checks for language servers that have been idle for longer than the idle shutdown timeout
    """

    def __init__(
        self,
        language_servers: dict[LanguageServerIdLike, SolidLanguageServer],
        language_server_factory: LanguageServerFactory,
        project: "Project",
        idle_shutdown_timeout: float | None = None,
    ) -> None:
        """
        :param language_servers: a mapping from language to language server; the servers are assumed to be already started.
            The first server in the iteration order is used as the default server.
            All servers are assumed to serve the same project root.
        :param language_server_factory: factory for language server creation; if None, dynamic (re)creation of language servers
            is not supported
        :param project: the project for which the language servers are managed
        :param idle_shutdown_timeout: the time, in seconds, after which a language server that has not been used is stopped
            (saving its cache); it is restarted when it is next used. No server is stopped while the servers are marked
            as in use (see `in_use`). If None, language servers are never stopped for being idle.
        """
        self._language_servers = language_servers
        self._language_server_factory = language_server_factory
        self._project = project
        self._last_cache_save_time: float | None = None
        self._lock = threading.RLock()
        self._file_change_notifier = LanguageServerFileChangeNotifier(project, self)

        self._num_uses_in_progress = 0
        self._stopped = threading.Event()
        self._start_idle_timer(idle_shutdown_timeout)

    def _start_idle_timer(self, idle_shutdown_timeout: float | None) -> None:
        self._idle_shutdown_timeout = idle_shutdown_timeout
        self._last_usage_times = {ls_id: time.monotonic() for ls_id in self._language_servers}
        if idle_shutdown_timeout is not None:
            threading.Thread(target=self._stop_idle_language_servers_periodically, name="LSIdleShutdown", daemon=True).start()

    @property
    def _default_language_server(self) -> SolidLanguageServer:
        if len(self._language_servers) == 0:
            raise ValueError("No language servers available in the manager")
        return next(iter(self._language_servers.values()))

    @staticmethod
    def from_languages(
        languages: list[LanguageServerIdLike],
        factory: LanguageServerFactory,
        project: "Project",
        idle_shutdown_timeout: float | None = None,
    ) -> "LanguageServerManager":
        """
        Creates a manager with language servers for the given languages using the given factory.
        The language servers are started in parallel threads.

        :param languages: the languages for which to spawn language servers
        :param factory: the factory for language server creation
        :param project: the project for which the language servers are created
        :param idle_shutdown_timeout: see the constructor
        :return: the instance
        """
        # Take the initial snapshot before any server indexes the workspace.
        instances: dict[LanguageServerIdLike, SolidLanguageServer] = {}
        for language in languages:
            try:
                instances[language] = factory.create_language_server(language)
            except Exception as exc:
                raise LanguageServerManagerInitialisationError(f"Failed to create {language.get_key()}: {exc}") from exc
        manager = LanguageServerManager(instances, factory, project)

        class StartLSThread(threading.Thread):
            def __init__(self, ls_id: LanguageServerIdLike):
                super().__init__(target=self._start_language_server, name="StartLS:" + ls_id.get_key())
                self.ls_id = ls_id
                self.language_server = instances[ls_id]
                self.exception: Exception | None = None

            def _start_language_server(self) -> None:
                try:
                    with LogTime(f"Language server startup (ls_id={self.ls_id.get_key()})"):
                        self.language_server.start()
                        if not self.language_server.is_running():
                            try:
                                self.language_server.stop()
                            except Exception:
                                log.debug("Failed to stop partially started LS %s", self.ls_id.get_key(), exc_info=True)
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
        exceptions: dict[LanguageServerIdLike, Exception] = {}
        for thread in threads:
            thread.join()
            if thread.exception is not None:
                exceptions[thread.ls_id] = thread.exception

        # If any server failed to start up, raise an exception and stop all started language servers.
        # A server whose own thread raised has already stopped its own process, since
        # SolidLanguageServer.start() cleans up after itself on failure; only the servers that
        # started successfully (and are therefore absent from `exceptions`) still need stopping.
        # We intentionally fail fast here. The user's intention is to work with all the specified languages,
        # so if any of them is not available, it is better to make symbolic tool calls fail, bringing the issue to the
        # user's attention instead of silently continuing with a subset of the language servers and potentially
        # causing suboptimal agent behaviour.
        if exceptions:
            manager._file_change_notifier.close()
            for ls_id, ls in instances.items():
                if ls_id in exceptions:
                    continue
                try:
                    ls.stop()
                except Exception:
                    log.debug("Failed to stop language server %s during init cleanup", ls.ls_id.get_key(), exc_info=True)
            failure_messages = "\n".join([f"{ls_id.get_key()}: {e}" for ls_id, e in exceptions.items()])
            raise LanguageServerManagerInitialisationError(f"Failed to start {len(exceptions)} language server(s):\n{failure_messages}")

        manager._start_idle_timer(idle_shutdown_timeout)
        return manager

    def _ensure_functional_ls(self, ls: SolidLanguageServer) -> SolidLanguageServer:
        with self._lock:
            if self._stopped.is_set():
                raise RuntimeError("LanguageServerManager has been shut down")
            current = self._language_servers.get(ls.ls_id)
            if current is None:
                raise ValueError(f"Language server for language {ls.ls_id.get_key()} is no longer managed")
            if not current.is_running():
                log.info(f"Language server for language {current.ls_id} is not running; restarting ...")
                current = self.restart_language_server(current.ls_id)
            self._last_usage_times[current.ls_id] = time.monotonic()
            return current

    @contextmanager
    def in_use(self) -> Iterator[None]:
        """
        Marks the managed language servers as in use for the duration of the context, during which none of them
        is stopped for being idle (e.g. while a tool is being executed). The servers used within the context are
        considered last used when it ends.
        """
        with self._lock:
            self._num_uses_in_progress += 1
            start_time = time.monotonic()
        try:
            yield
        finally:
            with self._lock:
                self._num_uses_in_progress -= 1
                end_time = time.monotonic()
                for ls_id, last_usage_time in self._last_usage_times.items():
                    if last_usage_time >= start_time:
                        self._last_usage_times[ls_id] = end_time

    def _stop_idle_language_servers_periodically(self) -> None:
        assert self._idle_shutdown_timeout is not None
        while not self._stopped.wait(self._IDLE_CHECK_INTERVAL):
            with self._lock:
                if self._num_uses_in_progress > 0:
                    continue
                for ls_id, ls in list(self._language_servers.items()):
                    if ls.is_running() and time.monotonic() - self._last_usage_times[ls_id] > self._idle_shutdown_timeout:
                        log.info(f"Language server for language {ls_id} has been idle for more than {self._idle_shutdown_timeout} s")
                        self._stop_language_server(ls, save_cache=True)

    def _get_suitable_language_server(self, relative_path: str) -> SolidLanguageServer | None:
        """:param relative_path: relative path to a file"""
        with self._lock:
            candidates = list(self._language_servers.values())
        for candidate in candidates:
            if not candidate.is_ignored_path(relative_path, ignore_unsupported_files=True):
                return candidate
        return None

    def get_language_server(self, relative_path: str) -> SolidLanguageServer:
        """:param relative_path: relative path to a file"""
        with self._lock:
            ls: SolidLanguageServer | None = None
            if len(self._language_servers) > 1:
                if os.path.isdir(os.path.join(self._project.project_root, relative_path)):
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
        self._last_usage_times[ls_id] = time.monotonic()
        return language_server

    def restart_language_server(self, ls_id: LanguageServerIdLike) -> SolidLanguageServer:
        """
        Forces recreation and restart of the language server for the given language.
        The previous instance is stopped first, releasing any processes it left behind.

        :param ls_id: the language server identifier
        :return: the newly created language server
        """
        with self._lock:
            if self._stopped.is_set():
                raise RuntimeError("LanguageServerManager has been shut down; cannot restart language server")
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
        with self.hold_file_change_poll_lock(), self._lock:
            if self._stopped.is_set():
                raise RuntimeError("LanguageServerManager has been shut down; cannot add language server")
            if ls_id in self._language_servers:
                raise ValueError(f"Language server {ls_id.get_key()} already present")
            server = self._language_server_factory.create_language_server(ls_id)
            self._language_servers[ls_id] = server
            try:
                # Establish eligibility now. Saves during startup belong to the next query.
                self._file_change_notifier.detect_locked()
                server.start()
            except BaseException:
                del self._language_servers[ls_id]
                raise
            self._last_usage_times[ls_id] = time.monotonic()
            return server

    def remove_language_server(self, ls_id: LanguageServerIdLike, save_cache: bool = False) -> None:
        """
        Removes the language server for the given language, stopping it if it is running.

        :param ls_id: the language
        """
        with self._lock:
            if ls_id not in self._language_servers:
                raise ValueError(f"No language server for language {ls_id.get_key()} present; cannot remove")
            ls = self._language_servers.pop(ls_id)
            self._last_usage_times.pop(ls_id, None)
            self._stop_language_server(ls, save_cache=save_cache)

    def get_active_language_server_ids(self) -> list[LanguageServerIdLike]:
        """
        Returns the list of languages for which language servers are currently managed.

        :return: list of languages
        """
        with self._lock:
            return list(self._language_servers.keys())

    @staticmethod
    def _stop_language_server(ls: SolidLanguageServer, save_cache: bool = False, timeout: float = 2.0) -> None:
        if save_cache and ls.is_running():
            ls.save_cache()
        log.info(f"Stopping language server for language {ls.ls_id} ...")
        ls.stop(shutdown_timeout=timeout)

    def iter_language_servers(self) -> Iterator[SolidLanguageServer]:
        with self._lock:
            if self._stopped.is_set():
                return
            ls_ids = list(self._language_servers.keys())
        for ls_id in ls_ids:
            with self._lock:
                if self._stopped.is_set():
                    return
                current = self._language_servers.get(ls_id)
                if current is None:
                    continue
                if not current.is_running():
                    log.info(f"Language server for language {current.ls_id} is not running; restarting ...")
                    current = self.restart_language_server(current.ls_id)
                self._last_usage_times[current.ls_id] = time.monotonic()
            yield current

    def iter_configured_language_servers(self) -> Iterator[SolidLanguageServer]:
        """
        Iterates over all configured language servers without restarting any that are stopped.
        """
        with self._lock:
            servers = list(self._language_servers.values())
        yield from servers

    def iter_running_language_servers(self) -> Iterator[SolidLanguageServer]:
        """
        Iterates over the managed language servers that are currently running, without restarting any that are not.
        """
        with self._lock:
            running = [ls for ls in self._language_servers.values() if ls.is_running()]
        yield from running

    def shutdown(self, save_cache: bool = False, timeout: float = 2.0) -> None:
        """
        Shuts down this manager, stopping all language servers and releasing their resources.
        The manager must not be used again after shutdown.

        :param save_cache: whether to save the cache before stopping
        :param timeout: timeout for shutdown of each language server
        """
        self._stopped.set()
        with self._lock:
            servers_to_stop = list(self._language_servers.values())
            self._language_servers.clear()
            self._last_usage_times.clear()

        # stopping a server can unblock a pipe write that holds the poll lock
        try:
            for ls in servers_to_stop:
                self._stop_language_server(ls, save_cache=save_cache, timeout=timeout)
        finally:
            self._file_change_notifier.close()

    def save_all_caches(self) -> None:
        """
        Saves the caches of all running language servers.
        """
        with self._lock:
            for ls in self.iter_running_language_servers():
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
        with LogTime("File system synchronization", logger=log):
            return self._file_change_notifier.poll_and_notify()

    def send_project_file_events(self, events: list["LanguageServerFileChangeEvent"]) -> None:
        """
        Notifies managed language servers of the given events, which are assumed to have happened in the project.

        :param events: the file change events to send
        """
        self._file_change_notifier.notify_external_events(events)

    @contextmanager
    def hold_file_change_poll_lock(self) -> Iterator[None]:
        """
        Holds the file-change notifier's ``_poll_lock`` across a transactional workspace edit
        (strictly obeying ``tx_lock -> _poll_lock -> ls_manager._lock -> buffer_reservation_lock``)
        so a concurrent poll or external file event cannot race while paths are reserved and mutated.
        """
        with self._file_change_notifier._poll_lock:
            yield

    def update_file_change_baseline(
        self,
        abs_paths: Sequence[Path | str],
        *,
        observations: Sequence["LanguageServerFileChangeEvent"] = (),
        _poll_lock_held: bool = False,
    ) -> None:
        """
        Atomically updates the file-change polling baseline for ``abs_paths`` after a
        transactional workspace mutation commits or rolls back, preventing duplicate
        watched-file notifications on the next poll.
        """
        self._file_change_notifier.update_baseline_for_paths(abs_paths, observations=observations, _poll_lock_held=_poll_lock_held)

    @property
    def file_delivery(self) -> "FileChangeDelivery":
        """Ordered file updates shared by transactions and polling."""
        return self._file_change_notifier.delivery

    def reset_file_change_baseline(self) -> None:
        """
        Resets the file-change polling baseline after changing the project's active language set
        so newly added or removed languages do not trigger spurious Created/Deleted bursts.
        """
        self._file_change_notifier.reset_baseline()


@dataclass
class LanguageServerFileChangeEvent:
    """
    Represents a file-related event that occurred in the project and should be sent to the language servers.
    """

    relative_path: str
    """
    the relative path within the project that changed
    """
    change_type: FileChangeType
    observation: os.stat_result | None = field(default=None, compare=False)
    resolved_path: Path | None = field(default=None, compare=False)

    @classmethod
    def capture(cls, relative_path: str, change_type: FileChangeType, path: Path) -> "LanguageServerFileChangeEvent":
        """Record the version we report before server callbacks can delay acknowledgement."""
        try:
            resolved = path.resolve()
            info = None if change_type == FileChangeType.Deleted else resolved.stat()
            return cls(relative_path, change_type, info, resolved)
        except OSError:
            return cls(relative_path, change_type, None, path)


@dataclass(frozen=True)
class _TrackedSourceFile:
    resolved_path: Path
    lexical_path: Path
    open_path: str
    lexical_name: str
    is_project_file: bool
    external_root: Path | None
    stat_sig: tuple[int, int]
    identity: tuple[int, int] | None = None
    reload: bool = False


@dataclass
class FileChangeBatch:
    """Outstanding work for a single server instance. Remove each step only after success."""

    changes: list[FileEvent]
    invalidate: list[Path]
    prefixes: list[str] = field(default_factory=list)
    deleted: deque[Path] = field(default_factory=deque)
    changed: deque[Path] = field(default_factory=deque)
    created: deque[_TrackedSourceFile] = field(default_factory=deque)
    force: bool = False
    reload: set[Path] = field(default_factory=set)
    notified_created: bool = False

    def send(self, server: SolidLanguageServer, refresh: dict[Path, _TrackedSourceFile]) -> None:
        if self.invalidate or self.prefixes:
            server.invalidate_caches_for_paths(self.invalidate, self.prefixes)
            self.invalidate = []
            self.prefixes = []
        while self.deleted:
            refresh.pop(self.deleted[0], None)
            server.close_workspace_activation_buffer_for_path(self.deleted[0])
            self.deleted.popleft()
        if self.changes:
            params: DidChangeWatchedFilesParams = {"changes": self.changes}
            if isinstance(server, SolidLanguageServer):
                server.notify_watched_files_changed(params)
            else:
                server.server.notify.did_change_watched_files(params)
            self.changes = []
        while self.changed:
            if not self.changed[0].is_file():
                # a newer deletion can supersede a refresh that failed during delivery
                self.changed.popleft()
                continue
            if self.force:
                server.resync_open_buffer_for_path(self.changed[0], force=True)
            elif self.changed[0] in self.reload and isinstance(server, SolidLanguageServer):
                server.resync_open_buffer_for_path(self.changed[0], reload_clean=True)
            else:
                server.resync_open_buffer_for_path(self.changed[0])
            self.changed.popleft()
        if self.created and not self.notified_created:
            server.notify_files_created([item.open_path for item in self.created])
            self.notified_created = True
        for item in self.created:
            refresh[item.resolved_path] = item


class FileChangeDelivery:
    """Serialize file batches per recipient while the notifier's poll lock is held."""

    def __init__(self) -> None:
        self._pending: dict[SolidLanguageServer, deque[FileChangeBatch]] = {}
        self._refresh: dict[SolidLanguageServer, dict[Path, _TrackedSourceFile]] = {}
        self._deferred: dict[SolidLanguageServer, WorkspaceRead] = {}

    @staticmethod
    def recipients(servers: Sequence[SolidLanguageServer]) -> list[SolidLanguageServer]:
        return list(
            dict.fromkeys(
                recipient
                for server in servers
                for recipient in (server.file_event_recipients() if isinstance(server, SolidLanguageServer) else [server])
            )
        )

    def enqueue(self, server: SolidLanguageServer, batch: FileChangeBatch) -> None:
        self._pending.setdefault(server, deque()).append(batch)

    def _refresh_created(self, server: SolidLanguageServer, refresh: dict[Path, _TrackedSourceFile], read: WorkspaceRead | None) -> None:
        """Prime new documents independently after the server has received the creation events."""
        for path, item in tuple(refresh.items()):
            if read is not None and read.can_defer(server, path):
                self._deferred[server] = read
                continue
            try:
                if item.lexical_path.is_file():
                    with server.open_file(item.open_path):
                        pass
            except OSError:
                # retry sharing violations on the next query without holding up other files
                log.debug("Could not open new source file %s", item.lexical_path, exc_info=True)
                continue
            except Exception:
                log.warning("Cannot open new source file %s", item.lexical_path, exc_info=True)
            del refresh[path]

    def flush(self, recipients: Sequence[SolidLanguageServer], read: WorkspaceRead | None = None) -> None:
        # keep failed batches in order without replaying successful sends on other servers
        error: Exception | None = None
        for server in dict.fromkeys((*self._pending, *self._refresh)):
            previous = self._deferred.pop(server, None)
            if server not in recipients:
                self._pending.pop(server, None)
                self._refresh.pop(server, None)
                continue
            queue = self._pending.get(server)
            refresh = self._refresh.setdefault(server, {})
            defer = read
            if previous is not None:
                if previous.confirmed(server):
                    refresh.pop(previous.path, None)
                else:
                    # retry a failed or unfinished query before deferring any more work
                    defer = None
            try:
                with server.local_file_delivery() if isinstance(server, SolidLanguageServer) else nullcontext():
                    while queue:
                        batch = queue[0]
                        batch.send(server, refresh)
                        queue.popleft()
                    self._refresh_created(server, refresh, defer)
            except Exception as exc:
                if error is None:
                    error = exc
                log.exception("Failed to synchronize a language server.")
            finally:
                if not queue:
                    self._pending.pop(server, None)
                if not refresh:
                    del self._refresh[server]
        if error is not None:
            raise error

    def __bool__(self) -> bool:
        return bool(self._pending or self._refresh)


class LanguageServerFileChangeNotifier:
    """
    Detects changes to source files on disk and notifies language servers of those changes.
    """

    def __init__(self, project: "Project", language_server_manager: LanguageServerManager, initial_poll: bool = True) -> None:
        self._project = project
        self._language_server_manager = language_server_manager
        self._poll_lock = threading.Lock()
        self._closed = False
        self.delivery = FileChangeDelivery()
        self._previous_servers: tuple[SolidLanguageServer, ...] = ()
        self._watch_only_extensions: tuple[str, ...] = ()
        strategy = project.ls_file_system_sync_strategy
        self._event_detector: LanguageServerFileChangeEventDetector
        if strategy == LanguageServerFileSystemSyncStrategy.AUTO and sys.platform == "win32":
            from serena.workspace_sync import WorkspaceChangeDetector

            self._event_detector = WorkspaceChangeDetector(project, self)
        elif strategy in (LanguageServerFileSystemSyncStrategy.FULL, LanguageServerFileSystemSyncStrategy.AUTO):
            self._event_detector = LanguageServerFileChangeEventDetectorFullTraversal(project, self)
        elif project.ls_file_system_sync_strategy == LanguageServerFileSystemSyncStrategy.NONE:
            self._event_detector = LanguageServerFileChangeEventDetectorNone()
        else:
            raise ValueError(f"Unsupported language-server file-system synchronization strategy: {project.ls_file_system_sync_strategy}")

        if initial_poll:
            # establish the initial view before accepting queries
            with LogTime("Initialising file change notifier"):
                try:
                    self.poll_and_notify()
                except BaseException:
                    self.close()
                    raise

    @property
    def _freshness_last_seen_stats(self) -> dict[str, _TrackedSourceFile] | None:
        if isinstance(self._event_detector, LanguageServerFileChangeEventDetectorFullTraversal):
            return self._event_detector._freshness_last_seen_stats
        return None

    _STAGING_PREFIXES: tuple[str, ...] = (".serena_rollback_", ".serena_caserename_", ".serena_caseundo_")

    @classmethod
    def _is_staging_name(cls, name: str) -> bool:
        return name.startswith(cls._STAGING_PREFIXES)

    @classmethod
    def _path_has_staging_component(cls, path_parts: Sequence[str]) -> bool:
        return any(cls._is_staging_name(part) for part in path_parts)

    def _snapshot_servers(self) -> list[SolidLanguageServer]:
        """Capture the servers and their resolution dependencies under the poll lock."""
        servers = list(self._language_server_manager.iter_configured_language_servers())
        self._watch_only_extensions = tuple(
            suffix for ls in servers if hasattr(ls, "get_source_fn_matcher") for suffix in ls.get_source_fn_matcher().watch_only_extensions
        )
        return servers

    def tracking_key(self, lexical: Path, resolved: Path) -> str:
        """Track each name that can affect resolution independently. Deduplicate source buffers by target."""
        return os.path.normcase(str(lexical if lexical.name.endswith(self._watch_only_extensions) else resolved))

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
                folder_path = Path(os.path.abspath(folder))
                if not folder_path.is_dir() or folder_path.resolve().is_relative_to(project_root_resolved):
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
        aliases: dict[Path, _TrackedSourceFile] | None = None,
    ) -> None:
        """Shared directory walker for external additional workspace roots (used by BOTH polling and baseline updates)."""
        stack: list[tuple[Path, frozenset[str]]] = [(start_dir, frozenset())]
        while stack:
            current_dir, ancestors = stack.pop()
            try:
                dir_real = os.path.normcase(str(current_dir.resolve()))
            except OSError:
                continue
            if dir_real in ancestors:
                continue
            branch = ancestors | {dir_real}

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
                                stack.append((Path(entry.path), branch))
                            elif entry.is_file(follow_symlinks=follow_symlinks):
                                if not any(ls.get_source_fn_matcher().is_watched_file(entry.path) for ls in root_servers):
                                    continue
                                stat = os.stat(entry.path, follow_symlinks=follow_symlinks)
                                lexical_path = Path(os.path.abspath(entry.path))
                                resolved_path = lexical_path.resolve()
                                norm_key = self.tracking_key(lexical_path, resolved_path)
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
                                    identity=(stat.st_dev, stat.st_ino),
                                )
                                if aliases is not None and lexical_path != resolved_path:
                                    aliases[lexical_path] = candidate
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
        aliases: dict[Path, _TrackedSourceFile],
    ) -> None:
        """Scan external (out-of-project-root) additional workspace folders configured on active language servers."""
        is_trusted_fn = getattr(self._project, "is_trusted", None)
        follow_symlinks = bool(is_trusted_fn()) if callable(is_trusted_fn) else True
        external_roots_to_servers = self._build_external_roots_to_servers(project_root_resolved, language_servers)
        for ext_root, root_servers in external_roots_to_servers.values():
            self._walk_external_dir_into(ext_root, ext_root, root_servers, follow_symlinks, current, aliases)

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
            ext_root = Path(os.path.abspath(ws))
            rel_parts: tuple[str, ...] | None = None
            try:
                rel_parts = lexical_abs.relative_to(ext_root).parts
            except ValueError:
                try:
                    rel_parts = resolved_path.relative_to(ext_root.resolve()).parts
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
                rel_res = resolved_path.relative_to(ext_root.resolve())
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

    def update_baseline_for_paths(
        self,
        abs_paths: Sequence[Path | str],
        *,
        observations: Sequence["LanguageServerFileChangeEvent"] = (),
        _poll_lock_held: bool = False,
    ) -> None:
        """
        Record the paths changed by a workspace edit while holding the poll lock.

        When called inside a transaction already holding ``_poll_lock`` via
        :meth:`LanguageServerManager.hold_file_change_poll_lock`, pass ``_poll_lock_held=True``
        to avoid recursively acquiring the non-reentrant lock.
        """
        with nullcontext() if _poll_lock_held else self._poll_lock:
            servers = self._snapshot_servers()
            # The transaction owns its reservations.
            expected = self._build_tracked_external_events(observations, ())
            self._event_detector.update_paths(abs_paths, servers, expected)

    def close(self) -> None:
        with self._poll_lock:
            self._closed = True
            self._event_detector.close()
            self._previous_servers = ()
            self.delivery = FileChangeDelivery()

    @staticmethod
    def is_reserved(server: SolidLanguageServer, item: _TrackedSourceFile) -> bool:
        return server.is_path_reserved(item.resolved_path, ignore_owner=True) is True or (
            item.resolved_path != item.lexical_path and server.is_path_reserved(item.lexical_path, ignore_owner=True) is True
        )

    @staticmethod
    def compare_entries(old: _TrackedSourceFile | None, new: _TrackedSourceFile | None) -> list[tuple[_TrackedSourceFile, FileChangeType]]:
        """Compare the selected paths, including changes of spelling alone on Windows."""
        if old is None:
            return [(new, FileChangeType.Created)] if new else []
        if new is None:
            return [(old, FileChangeType.Deleted)]
        if str(old.lexical_path) != str(new.lexical_path):
            return [(old, FileChangeType.Deleted), (new, FileChangeType.Created)]
        if old.identity is not None and new.identity is not None and old.identity != new.identity:
            return [(replace(new, reload=True), FileChangeType.Changed)]
        return [(new, FileChangeType.Changed)] if old.stat_sig != new.stat_sig else []

    def reset_baseline(self) -> None:
        """Reconsider source eligibility on the next poll. Preserve edits to existing files."""
        with self._poll_lock:
            self._event_detector.reset_baseline()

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
        if sys.platform not in ("win32", "darwin"):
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

    def _update_baseline_for_paths_locked(
        self,
        abs_paths: Sequence[Path | str],
        configured_servers: Sequence[SolidLanguageServer],
        stats: dict[str, _TrackedSourceFile] | None,
    ) -> None:
        if stats is None:
            return
        project_root_raw = getattr(self._project, "project_root", None)
        if not project_root_raw:
            return
        project_root_lexical = Path(os.path.abspath(project_root_raw))
        project_root_resolved = Path(project_root_raw).resolve()
        language_servers = list(configured_servers)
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

            lexical_abs = Path(os.path.abspath(str(lexical_path)))
            norm_key = self.tracking_key(lexical_abs, resolved)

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
                    any(
                        not ls.is_ignored_path(
                            rel_path, ignore_unsupported_files=not ls.get_source_fn_matcher().is_watch_only_file(rel_path)
                        )
                        for ls in language_servers
                    )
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
                        identity=(stat.st_dev, stat.st_ino),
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
                    ls.get_source_fn_matcher().is_watched_file(str(lexical_abs)) for ls in root_servers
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
                    identity=(stat.st_dev, stat.st_ino),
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
            norm_key = self.tracking_key(lexical_obj, resolved)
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
                    visited_real_dirs: set[str] = set()
                    for walk_root, dirs, files in os.walk(lexical_obj, followlinks=follow_symlinks):
                        if follow_symlinks:
                            real_root = os.path.normcase(os.path.realpath(walk_root))
                            if real_root in visited_real_dirs:
                                dirs[:] = []
                                continue
                            visited_real_dirs.add(real_root)
                        kept_dirs: list[str] = []
                        for d in dirs:
                            if self._is_staging_name(d):
                                continue
                            d_path = Path(walk_root, d)
                            if not follow_symlinks and is_symlink_or_junction(d_path):
                                continue
                            if language_servers and all(ls.is_ignored_dirname(d) for ls in language_servers):
                                continue
                            if follow_symlinks and os.path.normcase(os.path.realpath(d_path)) in visited_real_dirs:
                                continue
                            kept_dirs.append(d)
                        dirs[:] = kept_dirs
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
        and notifies every running language server managed for this project via the LSP
        ``workspace/didChangeWatchedFiles`` notification (plus open-buffer ``didChange`` resync
        for changed files that remain open in a language server).

        Serialize detection and delivery for the project and additional workspace folders.
        A poll with no new changes still retries unfinished work for running servers.

        :return: number of newly detected file events, excluding retries
        """
        with self._poll_lock:
            if self._closed:
                return 0
            count = self.detect_locked()
            if self.delivery:
                self.delivery.flush(self._running_recipients(), WorkspaceRead.current(self._project))
            return count

    def detect_locked(self) -> int:
        """Record changes under the poll lock. Deliver only after the servers have started."""
        configured_servers = self._snapshot_servers()
        if self._languages_changed(configured_servers):
            self._event_detector.reset_baseline()
        events = self._event_detector.detect_events(configured_servers)
        self._previous_servers = tuple(configured_servers)
        return len(events)

    def _running_recipients(self) -> list[SolidLanguageServer]:
        return self.delivery.recipients(list(self._language_server_manager.iter_running_language_servers()))

    def _languages_changed(self, servers: Sequence[SolidLanguageServer]) -> bool:
        return self._previous_servers != tuple(servers)

    def record_changes(
        self,
        events: list[tuple[_TrackedSourceFile, FileChangeType]],
        servers: Sequence[SolidLanguageServer],
        aliases: dict[Path, _TrackedSourceFile],
    ) -> None:
        """Queue all recipients before the detector accepts its new disk observations."""
        # a link can switch between two unchanged files whose direct paths win deduplication
        if aliases:
            covered = {item.lexical_path for item, kind in events if kind != FileChangeType.Deleted}
            for recipient in self._running_recipients():
                if not isinstance(recipient, SolidLanguageServer):
                    continue
                for path, identity in recipient.clean_document_identities().items():
                    alias = aliases.get(path)
                    if alias is None or alias.identity == identity or path in covered:
                        continue
                    if not any(self.is_reserved(s, alias) for s in servers):
                        events.append((alias, FileChangeType.Changed))
                        covered.add(path)
        if not events:
            return
        if self._languages_changed(servers):
            # distinguish physical changes from files entering or leaving the language set
            events[:] = [
                (item, kind)
                for item, kind in events
                if kind == FileChangeType.Changed
                or (kind == FileChangeType.Deleted and not item.lexical_path.is_file())
                or (
                    kind == FileChangeType.Created
                    and any(
                        (item.is_project_file or self._ls_owns_external_file(server, item.lexical_path, item.resolved_path))
                        and server.get_source_fn_matcher().is_watched_file(str(item.lexical_path))
                        for server in self._previous_servers
                    )
                )
            ]
        if events:
            self._queue_tracked_events(events)

    def notify_external_events(self, events: list[LanguageServerFileChangeEvent]) -> None:
        """
        Notifies running language servers of file changes explicitly reported outside polling
        (for example, file creation/overwrite through ``CodeEditor``), serialized under ``_poll_lock``.
        """
        with self._poll_lock:
            if self._closed or not events:
                return
            configured_servers = self._snapshot_servers()
            tracked_events = self._build_tracked_external_events(events, configured_servers)
            if tracked_events:
                self._queue_tracked_events(tracked_events)
                self._event_detector.update_paths([item.lexical_path for item, _ in tracked_events], configured_servers, tracked_events)
            if self.delivery:
                self.delivery.flush(self._running_recipients())

    def _build_tracked_external_events(
        self,
        events: Sequence[LanguageServerFileChangeEvent],
        configured_servers: Sequence[SolidLanguageServer],
    ) -> list[tuple[_TrackedSourceFile, FileChangeType]]:
        project_root_raw = getattr(self._project, "project_root", None)
        if not project_root_raw:
            return []
        tracked_events: list[tuple[_TrackedSourceFile, FileChangeType]] = []
        for event in events:
            lexical_path = Path(os.path.abspath(os.path.join(project_root_raw, event.relative_path)))
            if event.resolved_path is None:
                event = LanguageServerFileChangeEvent.capture(event.relative_path, event.change_type, lexical_path)
            resolved_path = event.resolved_path or lexical_path
            if any(
                ls.is_path_reserved(resolved_path, ignore_owner=True) is True
                or ls.is_path_reserved(lexical_path, ignore_owner=True) is True
                for ls in configured_servers
            ):
                continue
            stat = event.observation
            tracked_events.append(
                (
                    _TrackedSourceFile(
                        resolved_path=resolved_path,
                        lexical_path=lexical_path,
                        open_path=event.relative_path,
                        lexical_name=lexical_path.name,
                        is_project_file=True,
                        external_root=None,
                        stat_sig=(stat.st_mtime_ns, stat.st_size) if stat else (0, 0),
                        identity=(stat.st_dev, stat.st_ino) if stat else None,
                        reload=True,
                    ),
                    event.change_type,
                )
            )
        return tracked_events

    def _queue_tracked_events(self, events: Sequence[tuple[_TrackedSourceFile, FileChangeType]]) -> None:
        # send original path URIs, including the old spelling of renamed links
        order = (FileChangeType.Deleted, FileChangeType.Created, FileChangeType.Changed)
        changes: list[tuple[_TrackedSourceFile, FileEvent]] = [
            (item, {"uri": item.lexical_path.as_uri(), "type": kind}) for kind in order for item, change in events if change == kind
        ]
        batches: dict[SolidLanguageServer, FileChangeBatch] = {}
        for server in self._running_recipients():
            batch = FileChangeBatch([], [])
            for item, event in changes:
                kind = event["type"]
                if item.lexical_name.endswith(self._watch_only_extensions):
                    matcher = server.get_source_fn_matcher()
                    if not matcher.is_watched_file(str(item.lexical_path)):
                        continue
                    if not item.is_project_file and not self._ls_owns_external_file(server, item.lexical_path, item.resolved_path):
                        continue
                    if matcher.is_watch_only_file(item.lexical_name):
                        batch.changes.append(event)
                        continue
                batch.changes.append(event)
                if kind != FileChangeType.Created:
                    batch.invalidate.append(item.lexical_path)
                    if item.lexical_path != item.resolved_path:
                        batch.invalidate.append(item.resolved_path)
                if kind == FileChangeType.Deleted:
                    batch.deleted.append(item.resolved_path)
                    if item.lexical_path != item.resolved_path:
                        batch.deleted.append(item.lexical_path)
                elif kind == FileChangeType.Changed:
                    batch.changed.append(item.resolved_path)
                    if item.reload:
                        batch.reload.add(item.resolved_path)
                elif item.is_project_file:
                    if not server.is_ignored_path(item.open_path, ignore_unsupported_files=True):
                        batch.created.append(item)
                elif self._ls_owns_external_file(
                    server, item.lexical_path, item.resolved_path
                ) and server.get_source_fn_matcher().is_relevant_file(str(item.lexical_path)):
                    batch.created.append(item)
            if batch.changes:
                batches[server] = batch
        for server, batch in batches.items():
            self.delivery.enqueue(server, batch)


class LanguageServerFileChangeEventDetector(ABC):
    """Detects source-file changes made outside Serena."""

    _notifier: LanguageServerFileChangeNotifier

    def close(self) -> None:
        """Release resources owned by this detector."""

    def update_paths(
        self,
        paths: Sequence[Path | str],
        servers: Sequence[SolidLanguageServer],
        observations: Sequence[tuple[_TrackedSourceFile, FileChangeType]] = (),
    ) -> None:
        """Register paths included in the current workspace edit."""

    def _retain_reported_versions(
        self, baseline: dict[str, _TrackedSourceFile], observations: Sequence[tuple[_TrackedSourceFile, FileChangeType]]
    ) -> set[str]:
        """Keep a racing edit visible to the next poll, including a delete followed by recreation."""
        pending: set[str] = set()
        # A case-only rename can have two events for the same Windows path.
        final = {item.lexical_path: (item, kind) for item, kind in observations}
        for item, kind in final.values():
            key = self._notifier.tracking_key(item.lexical_path, item.resolved_path)
            current = baseline.get(key)
            if kind == FileChangeType.Deleted:
                if current is not None and current.lexical_path == item.lexical_path:
                    del baseline[key]
                    pending.add(key)
            elif current is None:
                if not item.lexical_path.is_file():
                    baseline[key] = item
                    pending.add(key)
            elif (current.stat_sig, current.identity) != (item.stat_sig, item.identity):
                baseline[key] = replace(current, stat_sig=item.stat_sig, identity=item.identity)
                pending.add(key)
        return pending

    @abstractmethod
    def detect_events(self, configured_servers: Sequence[SolidLanguageServer]) -> list[tuple[_TrackedSourceFile, FileChangeType]]:
        """
        Detects file changes since the previous call.

        :param configured_servers: configured language servers (not restarted if idle)
        :return: list of tracked file change events
        """

    def reset_baseline(self) -> None:
        """Reset any cached polling baseline."""


class LanguageServerFileChangeEventDetectorFullTraversal(LanguageServerFileChangeEventDetector):
    """
    Detects source file changes by comparing full file system snapshots across project files
    and external additional workspace folders.
    """

    def __init__(self, project: "Project", notifier: LanguageServerFileChangeNotifier) -> None:
        self._project = project
        self._notifier = notifier
        self._freshness_last_seen_stats: dict[str, _TrackedSourceFile] | None = None

    def update_paths(
        self,
        paths: Sequence[Path | str],
        servers: Sequence[SolidLanguageServer],
        observations: Sequence[tuple[_TrackedSourceFile, FileChangeType]] = (),
    ) -> None:
        self._notifier._update_baseline_for_paths_locked(paths, servers, self._freshness_last_seen_stats)
        if self._freshness_last_seen_stats is not None:
            self._retain_reported_versions(self._freshness_last_seen_stats, observations)

    def detect_events(self, configured_servers: Sequence[SolidLanguageServer]) -> list[tuple[_TrackedSourceFile, FileChangeType]]:
        project_root_raw = getattr(self._project, "project_root", None)
        if not project_root_raw:
            if self._freshness_last_seen_stats is None:
                self._freshness_last_seen_stats = {}
            return []
        project_root_resolved = Path(project_root_raw).resolve()

        from serena.lsp.lsp_backend import configured_language_servers_context

        current: dict[str, _TrackedSourceFile] = {}
        aliases: dict[Path, _TrackedSourceFile] = {}
        with configured_language_servers_context(configured_servers):
            source_files = list(self._project.gather_source_files())
        for source_file in source_files:
            if self._notifier._path_has_staging_component(Path(source_file.rel_path).parts):
                continue
            try:
                lexical_path = Path(os.path.abspath(os.path.join(self._project.project_root, source_file.rel_path)))
                stat = os.stat(lexical_path) if sys.platform == "win32" else source_file.dir_entry.stat()
                resolved_path = lexical_path.resolve()
                norm_key = self._notifier.tracking_key(lexical_path, resolved_path)
                candidate = _TrackedSourceFile(
                    resolved_path=resolved_path,
                    lexical_path=lexical_path,
                    open_path=source_file.rel_path,
                    lexical_name=os.path.basename(source_file.rel_path),
                    is_project_file=True,
                    external_root=None,
                    stat_sig=(stat.st_mtime_ns, stat.st_size),
                    identity=(stat.st_dev, stat.st_ino),
                )
                if lexical_path != resolved_path:
                    aliases[lexical_path] = candidate
                if self._notifier._should_prefer_tracked_candidate(current.get(norm_key), candidate):
                    current[norm_key] = candidate
            except OSError:
                continue

        self._notifier._collect_external_additional_folder_stats(project_root_resolved, configured_servers, current, aliases)

        previous = self._freshness_last_seen_stats
        if previous is None:
            self._freshness_last_seen_stats = current
            return []

        events: list[tuple[_TrackedSourceFile, FileChangeType]] = []
        next_baseline = dict(current)
        for key in current.keys() | previous.keys():
            old = previous.get(key)
            new = current.get(key)
            if any(self._notifier.is_reserved(server, item) for server in configured_servers for item in (old, new) if item is not None):
                if old is not None:
                    next_baseline[key] = old
                else:
                    next_baseline.pop(key, None)
                continue
            events.extend(self._notifier.compare_entries(old, new))

        self._notifier.record_changes(events, configured_servers, aliases)
        self._freshness_last_seen_stats = next_baseline
        return events


class LanguageServerFileChangeEventDetectorNone(LanguageServerFileChangeEventDetector):
    """
    A dummy detector, which does not detect any changes and does not maintain any state.
    """

    def detect_events(self, configured_servers: Sequence[SolidLanguageServer]) -> list[tuple[_TrackedSourceFile, FileChangeType]]:
        return []
