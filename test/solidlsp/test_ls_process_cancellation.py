"""Unit tests for LSP $/cancelRequest on timeout and cooperative request cancellation."""

from __future__ import annotations

import logging
import threading
import time
from unittest.mock import MagicMock

import pytest

from solidlsp.ls import SolidLanguageServer
from solidlsp.ls_config import LanguageServerId
from solidlsp.ls_process import (
    LanguageServerInterface,
    RequestCancellationToken,
    RequestCancelledError,
    is_current_request_cancelled,
    request_cancellation_scope,
)
from solidlsp.lsp_protocol_handler.lsp_types import LSPErrorCodes
from solidlsp.lsp_protocol_handler.server import LSPError


class _ControllableServer(LanguageServerInterface):
    """Minimal in-memory LSP transport for testing request timeouts, $/cancelRequest, and cancellation."""

    def __init__(self, *, request_timeout: float | None = 5.0) -> None:
        super().__init__(LanguageServerId.PYTHON, lambda _line: logging.INFO, request_timeout=request_timeout)
        self.sent_payloads: list[dict] = []
        self.cancel_lock_was_free: list[bool] = []
        self.request_sent_event = threading.Event()
        self.on_request_payload = None
        self.fail_on_send: Exception | None = None

    def is_running(self) -> bool:
        return True

    def _start(self) -> None:
        pass

    def _stop(self, timeout: float) -> None:
        pass

    def _send_payload(self, payload: dict) -> None:
        if self.fail_on_send is not None and "id" in payload:
            raise self.fail_on_send
        if payload.get("method") == "$/cancelRequest":
            # Verify _response_handlers_lock is NOT held when writing $/cancelRequest (prevents AB-BA deadlock).
            acquired = self._response_handlers_lock.acquire(blocking=False)
            if acquired:
                self._response_handlers_lock.release()
            self.cancel_lock_was_free.append(acquired)
        self.sent_payloads.append(payload)
        if "id" in payload:
            self.request_sent_event.set()
            if self.on_request_payload is not None:
                self.on_request_payload(payload)


def test_timeout_emits_cancel_request_outside_lock_and_clears_pending() -> None:
    server = _ControllableServer(request_timeout=0.05)

    with pytest.raises(TimeoutError):
        server.send_request("textDocument/hover", {"position": {"line": 0, "character": 0}})

    assert server._pending_requests == {}
    cancel_notifications = [p for p in server.sent_payloads if p.get("method") == "$/cancelRequest"]
    assert len(cancel_notifications) == 1
    assert cancel_notifications[0]["params"] == {"id": 1}
    assert server.cancel_lock_was_free == [True]


def test_pre_cancelled_token_aborts_before_sending_request() -> None:
    server = _ControllableServer(request_timeout=5.0)
    token = RequestCancellationToken()
    token.cancel()

    with request_cancellation_scope(token):
        assert is_current_request_cancelled() is True
        with pytest.raises(RequestCancelledError):
            server.send_request("textDocument/hover")

    assert server.sent_payloads == []
    assert server._pending_requests == {}


def test_in_flight_cancellation_wakes_immediately_and_emits_cancel_request() -> None:
    server = _ControllableServer(request_timeout=5.0)
    token = RequestCancellationToken()

    def _cancel_once_sent() -> None:
        assert server.request_sent_event.wait(timeout=2.0)
        token.cancel()

    canceller = threading.Thread(target=_cancel_once_sent, daemon=True)
    canceller.start()

    t0 = time.monotonic()
    swallowed = False
    with request_cancellation_scope(token):
        with pytest.raises(RequestCancelledError):
            try:
                server.send_request("matlab/structShape")
            except Exception:
                swallowed = True
    elapsed = time.monotonic() - t0
    canceller.join(timeout=2.0)

    assert swallowed is False, "RequestCancelledError must inherit from BaseException so except Exception cannot swallow it"
    assert elapsed < 1.0
    assert server._pending_requests == {}
    cancel_notifications = [p for p in server.sent_payloads if p.get("method") == "$/cancelRequest"]
    assert len(cancel_notifications) == 1
    assert cancel_notifications[0]["params"] == {"id": 1}
    assert server.cancel_lock_was_free == [True]


def test_content_modified_retry_delay_aborts_immediately_on_cancellation() -> None:
    server = _ControllableServer(request_timeout=5.0)
    server.set_content_modified_retry_methods(("textDocument/hover",))
    token = RequestCancellationToken()

    def _reply_content_modified(payload: dict) -> None:
        req = server._pending_requests.pop(payload["id"])
        req.on_error(LSPError(LSPErrorCodes.ContentModified, "stale"))
        # Cancel shortly after the first ContentModified response arrives while sleeping before retry
        threading.Timer(0.02, token.cancel).start()

    server.on_request_payload = _reply_content_modified

    t0 = time.monotonic()
    with request_cancellation_scope(token):
        with pytest.raises(RequestCancelledError):
            server.send_request("textDocument/hover")
    elapsed = time.monotonic() - t0

    assert elapsed < 0.15
    request_payloads = [p for p in server.sent_payloads if "id" in p]
    assert len(request_payloads) == 1


def test_late_response_race_raises_cancelled_without_duplicate_cancel_notification() -> None:
    server = _ControllableServer(request_timeout=5.0)
    token = RequestCancellationToken()

    def _reply_and_cancel(payload: dict) -> None:
        req = server._pending_requests.pop(payload["id"])
        token.cancel()
        req.on_result({"ok": True})

    server.on_request_payload = _reply_and_cancel

    with request_cancellation_scope(token):
        with pytest.raises(RequestCancelledError):
            server.send_request("textDocument/hover")

    cancel_notifications = [p for p in server.sent_payloads if p.get("method") == "$/cancelRequest"]
    assert cancel_notifications == []
    assert server._pending_requests == {}


def test_send_payload_failure_clears_pending_without_cancel_notification() -> None:
    server = _ControllableServer(request_timeout=5.0)
    server.fail_on_send = BrokenPipeError("broken pipe")

    with pytest.raises(BrokenPipeError):
        server.send_request("textDocument/hover")

    assert server._pending_requests == {}
    assert server.sent_payloads == []


def test_request_cancellation_scope_none_isolates_sync_operations_from_cancelled_parent() -> None:
    server = _ControllableServer(request_timeout=5.0)

    def _reply_ok(payload: dict) -> None:
        req = server._pending_requests.pop(payload["id"])
        req.on_result({"synced": True})

    server.on_request_payload = _reply_ok
    token = RequestCancellationToken()
    token.cancel()

    with request_cancellation_scope(token):
        assert is_current_request_cancelled() is True
        with request_cancellation_scope(None):
            assert is_current_request_cancelled() is False
            assert server.send_request("matlab/syncWorkspaceMutation") == {"synced": True}
        assert is_current_request_cancelled() is True


class _CancellingStartServer(SolidLanguageServer):
    def _start_server(self) -> None:
        raise RequestCancelledError("cancelled during startup")

    def _create_base_initialize_params(self) -> dict:
        return {}


def test_start_stops_process_when_start_server_is_cancelled_post_spawn() -> None:
    server = object.__new__(_CancellingStartServer)
    server.ls_id = "python"
    server.repository_root_path = "/tmp/project"
    server.server_started = False
    server.server = MagicMock()
    server._progress = MagicMock()
    server.server.is_running.return_value = True

    with pytest.raises(RequestCancelledError):
        server.start()

    server.server.stop.assert_called_once()
    assert server.server_started is False
