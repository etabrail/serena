# SPDX-License-Identifier: GPL-3.0-or-later
"""Share synchronized disk observations and verified answers for file queries."""

from collections import OrderedDict
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING

from solidlsp.ls import SolidLanguageServer, SymbolQueryResult
from solidlsp.navigation import AuthoritativeReferencesResult
from solidlsp.query_paths import QueryPaths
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


@dataclass(frozen=True)
class _Source:
    snapshot: SymbolSourceSnapshot
    view: VerifiedSourceView


class WorkspaceReadCache:
    """Bounded views of tracked files and one complete rendering per operation.

    A new revision retires every rendering. Only unchanged files keep verified views.
    Each lookup follows live analysis and project admission.
    """

    def __init__(self) -> None:
        self._lock = Lock()
        self._revision = 0
        self._session: object | None = None
        self._answers: dict[type, _Answer] = {}
        self._views: OrderedDict[Path, _Source] = OrderedDict()
        self._tracked: set[Path] = set()

    def track(self, path: Path) -> None:
        with self._lock:
            self._tracked.add(path)

    def discard(self, path: Path) -> None:
        with self._lock:
            self._tracked.discard(path)
            self._views.pop(path, None)
            self._advance()

    def _advance(self) -> None:
        self._answers.clear()
        self._revision += 1

    def reset(self) -> None:
        with self._lock:
            self._tracked.clear()
            self._views.clear()
            self._advance()

    def publish(self, session: object | None, changed: bool) -> int:
        """Publish a synchronized revision, including edits already acknowledged by the client."""
        with self._lock:
            if session is None or session is not self._session:
                self._session = session
                self._views.clear()
                changed = True
            if changed:
                self._advance()
            return self._revision

    def source(
        self, revision: int, snapshot: SymbolSourceSnapshot, verified: VerifiedSourceView | None = None
    ) -> VerifiedSourceView | None:
        path = Path(snapshot.absolute_path)
        with self._lock:
            if revision != self._revision or path not in self._tracked:
                return None
            if verified is not None and len(verified.analysis_text) <= 64 * 1024:
                self._views[path] = _Source(snapshot, verified)
                if len(self._views) > 128:
                    self._views.popitem(last=False)
            source = self._views.get(path)
            if source is not None and source.snapshot == snapshot:
                self._views.move_to_end(path)
                return source.view
            return None

    def render(self, revision: int, response: _Response, arguments: tuple[object, ...], result: "Representable") -> str:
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
            previous = self._answers.get(type(response))
            if revision == self._revision and previous is not None and previous.arguments == arguments and previous.response == response:
                return previous.text

        # do not publish an old result after a concurrent sync
        text = result.represent()
        with self._lock:
            if revision == self._revision and len(text) <= 256 * 1024:
                self._answers[type(response)] = _Answer(arguments, response, text)
        return text


class WorkspaceRead:
    """One tool invocation. Bind a path hint to its own project and live server."""

    def __init__(self, project: "Project", relative_path: str, overview: bool) -> None:
        self.project = project
        self.path = Path(project.project_root) / relative_path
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
        self._scope.enter_context(QueryPaths.prepare(server, Path(self.project.project_root)))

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

    def render(self, result: "Representable", *arguments: object) -> str:
        server = self._server
        if server is None or self._response is None or self._cache is None or not self._eligible(server):
            return result.represent()
        return self._cache.render(self._revision, self._response, arguments, result)
