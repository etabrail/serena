# SPDX-License-Identifier: GPL-3.0-or-later
"""Share synchronized disk observations and verified answers for file queries."""

from collections import OrderedDict
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING

from solidlsp.ls import SolidLanguageServer, SymbolQueryResult
from solidlsp.navigation import AuthoritativeReferencesResult
from solidlsp.query_paths import QueryPaths, ReadLease, ReferenceBase
from solidlsp.symbol_source import DiskSourceEvidence, SymbolSourceSnapshot, VerifiedSourceView

if TYPE_CHECKING:
    from serena.project import Project
    from serena.repl.representable import Representable

_Response = SymbolQueryResult | AuthoritativeReferencesResult
_current: ContextVar["WorkspaceRead | None"] = ContextVar("workspace_read", default=None)


@dataclass(frozen=True)
class _Answer:
    arguments: tuple[object, ...]
    response: _Response
    text: str
    lease: ReadLease | None


@dataclass(frozen=True)
class _Source:
    snapshot: SymbolSourceSnapshot
    view: VerifiedSourceView


@dataclass
class ReferenceDisplay:
    """Snippets and JSON members for complete, unfiltered file groups."""

    contexts: dict[str, tuple[str, ...]] = field(default_factory=dict)
    members: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class _References:
    base: ReferenceBase
    display: ReferenceDisplay | None


class WorkspaceReadCache:
    """Bounded views of tracked files and one complete rendering per operation.

    A new revision retires every rendering. Only unchanged files keep verified views.
    Only a server lease can authorize returning a rendering without live analysis.
    """

    # Let small callers share the existing text budget across alternating searches.
    _MAX_VIEW_CHARS = 64 * 1024
    _MAX_TOTAL_CHARS = 128 * _MAX_VIEW_CHARS
    _MAX_VIEWS = 512

    def __init__(self, root: Path) -> None:
        self._root = root
        self._direct: set[str] = set()
        self._lock = Lock()
        self._revision = 0
        self._session: object | None = None
        self._references: _References | None = None
        self._answers: dict[type, _Answer] = {}
        self._views: OrderedDict[Path, _Source] = OrderedDict()
        self._view_chars = 0
        self._tracked: set[Path] = set()

    def track(self, path: Path) -> None:
        with self._lock:
            self._tracked.add(path)
            if path.parent == self._root:
                self._direct.add(path.name)

    def discard(self, path: Path) -> None:
        with self._lock:
            self._tracked.discard(path)
            if path.parent == self._root:
                self._direct.discard(path.name)
            self._forget_view(path)
            self._advance()

    def _forget_view(self, path: Path) -> None:
        if previous := self._views.pop(path, None):
            self._view_chars -= len(previous.view.analysis_text)

    def _advance(self) -> None:
        self._answers.clear()
        self._revision += 1

    def reset(self) -> None:
        with self._lock:
            self._references = None
            self._tracked.clear()
            self._direct.clear()
            self._views.clear()
            self._view_chars = 0
            self._advance()

    def publish(self, session: object | None, changed: bool) -> int:
        """Publish a synchronized revision, including edits already acknowledged by the client."""
        with self._lock:
            if session is None or session is not self._session:
                self._session = session
                self._references = None
                self._views.clear()
                self._view_chars = 0
                changed = True
            if changed:
                self._advance()
            return self._revision

    def references(self, session: object, policy: object) -> _References | None:
        with self._lock:
            prior = self._references
            if prior is not None and prior.base.session is session and prior.base.policy is policy:
                return prior
            return None

    def source(
        self, revision: int, snapshot: SymbolSourceSnapshot, verified: VerifiedSourceView | None = None
    ) -> VerifiedSourceView | None:
        path = Path(snapshot.absolute_path)
        with self._lock:
            if revision != self._revision or path not in self._tracked:
                return None
            if verified is not None and len(verified.analysis_text) <= self._MAX_VIEW_CHARS:
                self._forget_view(path)
                self._views[path] = _Source(snapshot, verified)
                self._view_chars += len(verified.analysis_text)
                while len(self._views) > self._MAX_VIEWS or self._view_chars > self._MAX_TOTAL_CHARS:
                    self._forget_view(next(iter(self._views)))
            source = self._views.get(path)
            if source is not None and source.snapshot == snapshot:
                self._views.move_to_end(path)
                return source.view
            return None

    def replay(self, server: SolidLanguageServer, revision: int, overview: bool, arguments: tuple[object, ...]) -> str | None:
        with self._lock:
            answer = self._answers.get(SymbolQueryResult if overview else AuthoritativeReferencesResult)
            if (
                revision == self._revision
                and answer is not None
                and answer.arguments == arguments
                and answer.lease is not None
                and answer.lease.valid(server)
            ):
                return answer.text
        return None

    def _covers(self, lease: ReadLease, path: Path, response: _Response) -> bool:
        if path not in self._tracked:
            return False
        if isinstance(response, SymbolQueryResult):
            return (
                lease.inputs is None and bool(response.files) and all(Path(file.snapshot.absolute_path) == path for file in response.files)
            )
        return (
            lease.inputs is not None and path.parent == self._root and path.name in lease.inputs and self._direct.issuperset(lease.inputs)
        )

    def render(
        self,
        revision: int,
        response: _Response,
        arguments: tuple[object, ...],
        result: "Representable",
        path: Path,
        lease: ReadLease | None,
        references: _References | None,
    ) -> str:
        # a truncated answer can still describe a large catalog
        count = (
            len(response.occurrences)
            if isinstance(response, AuthoritativeReferencesResult)
            else sum(len(f.symbols) for f in response.files)
        )
        if count > 2048:
            return result.represent()

        # compare admitted results by value, including source revisions, locations and coverage
        with self._lock:
            if lease and not self._covers(lease, path, response):
                lease = None
            previous = self._answers.get(type(response))
            if (
                references is None
                and revision == self._revision
                and previous is not None
                and previous.arguments == arguments
                and previous.response == response
            ):
                self._answers[type(response)] = _Answer(arguments, response, previous.text, lease)
                return previous.text

        # do not publish an old result after a concurrent sync
        text = result.represent()
        with self._lock:
            if revision == self._revision and len(text) <= 256 * 1024:
                self._answers[type(response)] = _Answer(arguments, response, text, lease)
                if (
                    references is not None
                    and lease is not None
                    and (self._references is None or references.base.cursor > self._references.base.cursor)
                ):
                    self._references = references
        return text


class WorkspaceRead:
    """One tool invocation. Bind a path hint to its own project and live server."""

    def __init__(self, project: "Project", relative_path: str, overview: bool) -> None:
        self.project = project
        self.path = Path(project.project_root) / relative_path
        self._relative = relative_path
        self._prepared = False
        self._paths: QueryPaths | None = None
        self._previous: _References | None = None
        self._display: ReferenceDisplay | None = None
        self._arguments: tuple[object, ...] = ()
        self.overview = overview
        self._cache: WorkspaceReadCache | None = None
        self._server: SolidLanguageServer | None = None
        self._session: object | None = None
        self._revision = 0
        self._response: _Response | None = None
        self._scope = ExitStack()

    @classmethod
    @contextmanager
    def request(cls, project: "Project", relative_path: str, *, overview: bool) -> Iterator["WorkspaceRead"]:
        read = cls(project, relative_path, overview)
        token = _current.set(read)
        try:
            with read._scope:
                yield read
        finally:
            _current.reset(token)

    @staticmethod
    def current(project: "Project") -> "WorkspaceRead | None":
        read = _current.get()
        return read if read is not None and read.project is project else None

    def bind(self, server: SolidLanguageServer, session: object, cache: WorkspaceReadCache, revision: int) -> None:
        self._server = server
        self._session = session
        self._cache = cache
        self._revision = revision
        self._paths = self._scope.enter_context(QueryPaths.prepare(server, Path(self.project.project_root)))
        if not self.overview:
            self._previous = cache.references(session, server.get_ignore_spec())
            if self._previous is not None:
                self._paths.previous = self._previous.base

    def reference_display(self) -> ReferenceDisplay | None:
        """Transfer only files the live analysis matched to the exact preceding group."""
        base = self._paths.references if self._paths else None
        if base is None or self._response is None:
            return None
        display = self._display = ReferenceDisplay()
        previous = self._previous
        if previous is not None and previous.display is not None:
            prior = previous.display
            retained = {id(group) for group in previous.base.groups}
            for group in base.groups:
                if group and id(group) in retained:
                    path = group[0].relative_path
                    if path in prior.members:
                        display.contexts[path] = prior.contexts[path]
                        display.members[path] = prior.members[path]
        return display

    @classmethod
    def synchronize(cls, project: "Project", relative_path: str) -> None:
        """Validate and synchronize once for the tool or a direct facade call."""
        read = cls.current(project)
        if read is not None and read._prepared and read._relative == relative_path:
            read._prepared = False
            return
        project.validate_relative_path(relative_path)
        project.ls_sync_file_system_changes()

    def prepare(self, *arguments: object) -> str | None:
        """Run admission and try the last complete answer after the query-start poll."""
        self._arguments = (self._relative, *arguments)
        self.synchronize(self.project, self._relative)
        self._prepared = True
        server = self._server
        if self._cache is None or server is None or not server.server.read_lease_methods:
            return None
        manager = self.project.get_language_server_manager_or_raise()
        if (
            manager.file_delivery
            or manager.get_language_server(self._relative) is not server
            or not self._eligible(server)
            or server.is_ignored_path(self._relative)
        ):
            return None
        return self._cache.replay(server, self._revision, self.overview, self._arguments)

    def _eligible(self, server: SolidLanguageServer) -> bool:
        return self._server is server and server.workspace_read_session() is self._session

    def confirm(self, server: SolidLanguageServer, response: _Response) -> None:
        if response.coverage.status == "complete" and self._eligible(server):
            self._response = response

    def confirmed(self, server: SolidLanguageServer) -> bool:
        return self._response is not None and self._eligible(server)

    def can_defer(self, server: SolidLanguageServer, path: Path) -> bool:
        return self.overview and self.path == path and self._eligible(server) and server.queries_closed_file(path)

    def source(
        self, server: SolidLanguageServer, snapshot: SymbolSourceSnapshot, verified: VerifiedSourceView | None = None
    ) -> VerifiedSourceView | None:
        if self._cache is not None and self.confirmed(server) and isinstance(snapshot.evidence, DiskSourceEvidence):
            return self._cache.source(self._revision, snapshot, verified)
        return None

    def render(self, result: "Representable") -> str:
        server = self._server
        if server is None or self._response is None or self._cache is None or not self._eligible(server):
            return result.represent()
        base = self._paths.references if self._paths else None
        references = _References(base, self._display) if base is not None else None
        return self._cache.render(
            self._revision, self._response, self._arguments, result, self.path, self._paths.lease if self._paths else None, references
        )
