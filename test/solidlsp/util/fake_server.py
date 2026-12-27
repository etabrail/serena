"""
An in-memory replacement for the connection to a language server
"""

from collections.abc import Callable, Iterable
from types import SimpleNamespace
from typing import Any


class FakeLanguageServerInterface:
    """
    Replaces the low-level interface to a language server, such that a test determines which messages the server sends.
    """

    def __init__(
        self,
        initialize_result: dict[str, Any] | None = None,
        on_initialized: Callable[["FakeLanguageServerInterface"], None] = lambda server: None,
    ) -> None:
        """
        :param initialize_result: the server's response to the initialize request
        :param on_initialized: the server's behaviour upon being initialized (e.g. reporting progress)
        """
        self.on_initialized = on_initialized
        self.send = SimpleNamespace(initialize=lambda params: initialize_result or {"capabilities": {}})
        self.notify = SimpleNamespace(initialized=lambda params: self.on_initialized(self))
        self._handlers: dict[str, Callable[[Any], Any]] = {}
        self._is_running = True

    def start(self) -> None:
        self._is_running = True

    def stop(self, timeout: float = 0.0) -> None:
        self._is_running = False

    def is_running(self) -> bool:
        return self._is_running

    def on_request(self, method: str, handler: Callable[[Any], Any]) -> None:
        self._handlers[method] = handler

    def on_notification(self, method: str, handler: Callable[[Any], Any]) -> None:
        self._handlers[method] = handler

    def on_any_notification(self, observer: Callable[[str, Any], None]) -> None:
        pass

    def set_content_modified_retry_methods(self, methods: Iterable[str]) -> None:
        pass

    def emit(self, method: str, params: Any) -> Any:
        """
        Sends a request or notification to the client

        :return: the client's response
        """
        return self._handlers[method](params)

    def create_token(self, token: str) -> None:
        self.emit("window/workDoneProgress/create", {"token": token})

    def begin_work(self, token: str, title: str = "") -> None:
        self.emit("$/progress", {"token": token, "value": {"kind": "begin", "title": title}})

    def report_work(self, token: str, percentage: int) -> None:
        self.emit("$/progress", {"token": token, "value": {"kind": "report", "percentage": percentage}})

    def end_work(self, token: str) -> None:
        self.emit("$/progress", {"token": token, "value": {"kind": "end"}})
