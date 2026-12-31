# SPDX-License-Identifier: MIT
"""Short-lived path decisions for a synchronized language server request."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING, Any, NotRequired, TypedDict

if TYPE_CHECKING:
    from solidlsp.ls import SolidLanguageServer
    from solidlsp.navigation import AuthoritativeReferenceOccurrence

_active: ContextVar["QueryPaths | None"] = ContextVar("query_paths", default=None)


class ReferenceDelta(TypedDict):
    cursor: int
    base: NotRequired[int]
    order: NotRequired[list[int]]
    inputsUnchanged: NotRequired[bool]


@dataclass(frozen=True)
class ReferenceBase:
    """Complete admitted groups from one server response, including the target file."""

    cursor: int
    session: object
    policy: object
    inputs: tuple[str, ...]
    groups: tuple[tuple["AuthoritativeReferenceOccurrence", ...], ...]


@dataclass(frozen=True)
class ReadLease:
    """A server-owned, never-reset revocation event and its issuing process."""

    epoch: object
    policy: object
    event: Any
    process: Any
    matlab: Any
    inputs: tuple[str, ...] | None

    @classmethod
    def open(cls, server: "SolidLanguageServer", epoch: object, grant: dict[str, Any]) -> "ReadLease | None":
        events = import_module("win32event")
        api = import_module("win32api")
        try:
            event = events.OpenEvent(0x100000, False, grant["event"])
            process = api.OpenProcess(0x100000, False, grant["pid"])
            matlab = api.OpenProcess(0x100000, False, grant["matlabPid"])
        except api.error:
            # revocation can race receipt of the answer
            return None
        return cls(epoch, server.get_ignore_spec(), event, process, matlab, tuple(grant["inputs"]) if "inputs" in grant else None)

    def valid(self, server: "SolidLanguageServer") -> bool:
        events = import_module("win32event")
        return (
            server.server.write_epoch is self.epoch
            and server.get_ignore_spec() is self.policy
            and server.server.is_running()
            and events.WaitForMultipleObjects((self.event, self.process, self.matlab), False, 0) == events.WAIT_TIMEOUT
        )


class QueryPaths:
    """Reuse a synchronized root and path checks only while preparing one request."""

    def __init__(self, server: "SolidLanguageServer", root: Path) -> None:
        self._server = server
        self._paths = {str(root): root}
        self.ignored: dict[str, bool] = {}
        self.lease: ReadLease | None = None
        self.previous: ReferenceBase | None = None
        self.references: ReferenceBase | None = None
        self.delta: ReferenceDelta | None = None

    @staticmethod
    @contextmanager
    def prepare(server: "SolidLanguageServer", root: Path) -> Iterator["QueryPaths"]:
        paths = QueryPaths(server, root)
        token = _active.set(paths)
        try:
            yield paths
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
    def send(cls, server: "SolidLanguageServer", method: str, params: dict[str, Any]) -> Any:
        """End preparation before response admission. Ask for revocation evidence only on eligible reads."""
        paths = cls.current(server)
        if paths is None:
            return server.server.send_request(method, params)
        _active.set(None)
        transport = server.server
        if method not in transport.read_lease_methods:
            return transport.send_request(method, params)
        epoch = transport.write_epoch
        response = transport.send_request(method, {**params, "readLease": True})
        if "referenceCursor" in params and isinstance(response, dict) and "referenceDelta" in response:
            delta = response.pop("referenceDelta")
            base = paths.previous
            if "base" in delta and (
                base is None
                or base.cursor != delta["base"]
                or server.workspace_read_session() is not base.session
                or server.get_ignore_spec() is not base.policy
            ):
                # Repeat only the affected request. The server always sends all groups without a cursor.
                return transport.send_request(method, {k: v for k, v in params.items() if k != "referenceCursor"})
            if delta.get("inputsUnchanged") is True:
                assert base is not None
                response["readLease"]["inputs"] = base.inputs
            paths.delta = delta
        if isinstance(response, dict) and "readLease" in response:
            paths.lease = ReadLease.open(server, epoch, response.pop("readLease"))
        return response
