# SPDX-License-Identifier: MIT
"""Short-lived path decisions for a synchronized language server request."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from solidlsp.ls import SolidLanguageServer

_active: ContextVar["QueryPaths | None"] = ContextVar("query_paths", default=None)


class QueryPaths:
    """Reuse a synchronized root and path checks only while preparing one request."""

    def __init__(self, server: "SolidLanguageServer", root: Path) -> None:
        self._server = server
        self._paths = {str(root): root}
        self.ignored: dict[str, bool] = {}

    @staticmethod
    @contextmanager
    def prepare(server: "SolidLanguageServer", root: Path) -> Iterator[None]:
        token = _active.set(QueryPaths(server, root))
        try:
            yield
        finally:
            _active.reset(token)

    @staticmethod
    def current(server: "SolidLanguageServer") -> "QueryPaths | None":
        state = _active.get()
        return state if state is not None and server is state._server else None

    @classmethod
    def resolve(cls, server: "SolidLanguageServer", path: str) -> Path:
        state = cls.current(server)
        if state is None:
            return Path(path).resolve()
        if path not in state._paths:
            state._paths[path] = Path(path).resolve()
        return state._paths[path]

    @classmethod
    def sent(cls, server: "SolidLanguageServer") -> None:
        """Require new path and policy checks for all response evidence."""
        if cls.current(server) is not None:
            _active.set(None)
