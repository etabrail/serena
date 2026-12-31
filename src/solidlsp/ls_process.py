# SPDX-License-Identifier: MIT

import asyncio
import json
import logging
import socket
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from queue import Empty, Queue
from typing import IO, Any, AnyStr

from sensai.util.string import ToStringMixin

from solidlsp.ls_config import LanguageServerIdLike
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.ls_request import LanguageServerRequest
from solidlsp.lsp_protocol_handler.lsp_requests import LspNotification
from solidlsp.lsp_protocol_handler.lsp_types import ErrorCodes, LSPErrorCodes
from solidlsp.lsp_protocol_handler.server import (
    ENCODING,
    LSPError,
    PayloadLike,
    ProcessLaunchInfo,
    StringDict,
    content_length,
    create_message,
    make_error_response,
    make_notification,
    make_request,
    make_response,
)
from solidlsp.util import subprocess_util
from solidlsp.util.subprocess_util import ManagedSubprocess

log = logging.getLogger(__name__)


DEFAULT_LS_REQUEST_TIMEOUT: float = 300.0
"""
Default request timeout, in seconds, when callers do not pass an explicit timeout
"""

# Per the LSP spec, `ContentModified` (-32801) means the server discarded a stale, in-flight
# computation because the workspace changed underneath it, not that the request itself is
# invalid. A well-behaved client is expected to retry such requests -- but only requests it has
# declared, via `general.staleRequestSupport.retryOnContentModified` in its InitializeParams, that
# it will retry. We honor that contract: `send_request` only retries methods a given language
# server implementation has actually opted into via `set_content_modified_retry_methods` (see
# `SolidLanguageServer._create_initialize_params`), so this mechanism is a no-op for any server
# that hasn't declared such methods.
_CONTENT_MODIFIED_MAX_ATTEMPTS = 3
_CONTENT_MODIFIED_RETRY_DELAY = 0.2


class LanguageServerTerminatedException(Exception):
    """
    Exception raised when the language server process has terminated unexpectedly.
    """

    def __init__(self, message: str, ls_id: LanguageServerIdLike, cause: Exception | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.ls_id = ls_id
        self.cause = cause

    def __str__(self) -> str:
        return f"LanguageServerTerminatedException: {self.message}" + (f"; Cause: {self.cause}" if self.cause else "")


class RequestCancelledError(BaseException):
    """
    Raised when an in-flight language server request is cancelled via a ``RequestCancellationToken``.

    Inherits from ``BaseException`` so broad ``except Exception:`` handlers cannot swallow cancellation.
    """


class RequestCancellationToken:
    """
    Thread-safe cooperative cancellation token for in-flight language server requests.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._event = threading.Event()
        self._callbacks: dict[int, Callable[[], None]] = {}
        self._next_callback_id = 1

    @property
    def is_cancelled(self) -> bool:
        """
        :return: whether cancellation has been requested
        """
        return self._event.is_set()

    def cancel(self) -> None:
        """
        Marks the token as cancelled and invokes any registered callbacks outside the lock.
        """
        with self._lock:
            if self._event.is_set():
                return
            self._event.set()
            callbacks = list(self._callbacks.values())
            self._callbacks.clear()

        for cb in callbacks:
            try:
                cb()
            except Exception as e:
                log.debug("Cancellation callback raised %s: %s", type(e).__name__, e)

    def register(self, callback: Callable[[], None]) -> int | None:
        """
        Registers a callback to be invoked upon cancellation.

        If the token is already cancelled, invokes the callback immediately outside the lock and returns ``None``.

        :param callback: zero-argument callback to invoke on cancellation
        :return: registration identifier for :meth:`unregister`, or ``None`` if invoked immediately
        """
        with self._lock:
            if not self._event.is_set():
                reg_id = self._next_callback_id
                self._next_callback_id += 1
                self._callbacks[reg_id] = callback
                return reg_id

        try:
            callback()
        except Exception as e:
            log.debug("Immediate cancellation callback raised %s: %s", type(e).__name__, e)
        return None

    def unregister(self, reg_id: int | None) -> None:
        """
        Removes a previously registered callback if it has not yet fired.

        :param reg_id: registration identifier returned by :meth:`register`
        """
        if reg_id is None:
            return
        with self._lock:
            self._callbacks.pop(reg_id, None)

    def wait(self, timeout: float | None = None) -> bool:
        """
        Waits until the token is cancelled or the timeout elapses.

        :param timeout: maximum wait duration in seconds, or ``None`` to wait indefinitely
        :return: ``True`` if cancelled, ``False`` if the timeout elapsed
        """
        return self._event.wait(timeout=timeout)


_CURRENT_REQUEST_CANCELLATION_TOKEN: ContextVar[RequestCancellationToken | None] = ContextVar(
    "solidlsp_current_request_cancellation_token",
    default=None,
)


@contextmanager
def request_cancellation_scope(token: RequestCancellationToken | None) -> Iterator[None]:
    """
    Binds a cancellation token (or ``None`` to isolate cleanup/sync operations) to the current context.

    :param token: cancellation token to activate, or ``None`` to clear the active token
    """
    reset_token = _CURRENT_REQUEST_CANCELLATION_TOKEN.set(token)
    try:
        yield
    finally:
        _CURRENT_REQUEST_CANCELLATION_TOKEN.reset(reset_token)


def get_current_request_cancellation_token() -> RequestCancellationToken | None:
    """
    :return: the active ``RequestCancellationToken`` for the current context, or ``None``
    """
    return _CURRENT_REQUEST_CANCELLATION_TOKEN.get()


def is_current_request_cancelled() -> bool:
    """
    :return: whether the active context has a cancelled ``RequestCancellationToken``
    """
    token = _CURRENT_REQUEST_CANCELLATION_TOKEN.get()
    return token is not None and token.is_cancelled


class Request(ToStringMixin):
    @dataclass
    class Result:
        payload: PayloadLike | None = None
        error: Exception | None = None
        cancelled_error: RequestCancelledError | None = None

        def is_error(self) -> bool:
            return self.error is not None or self.cancelled_error is not None

    def __init__(self, request_id: int, method: str) -> None:
        self._request_id = request_id
        self._method = method
        self._status = "pending"
        self._result_queue: Queue[Request.Result] = Queue()

    def _tostring_includes(self) -> list[str]:
        return ["_request_id", "_status", "_method"]

    def on_result(self, params: PayloadLike) -> None:
        self._status = "completed"
        self._result_queue.put(Request.Result(payload=params))

    def on_error(self, err: Exception) -> None:
        """
        :param err: the error that occurred while processing the request (typically an LSPError
            for errors returned by the LS or LanguageServerTerminatedException if the error
            is due to the language server process terminating unexpectedly).
        """
        self._status = "error"
        self._result_queue.put(Request.Result(error=err))

    def on_cancelled(self) -> None:
        """
        Marks the request as cancelled and wakes any thread blocked in :meth:`get_result`.
        """
        self._status = "cancelled"
        self._result_queue.put(
            Request.Result(cancelled_error=RequestCancelledError(f"Request {self._method} ({self._request_id}) was cancelled"))
        )

    def get_result(self, timeout: float | None = None) -> Result:
        try:
            return self._result_queue.get(timeout=timeout)
        except Empty as e:
            if timeout is not None:
                raise TimeoutError(f"Request timed out ({timeout=})") from e
            raise e


class LanguageServerInterface(ABC):
    """
    Represents an interface to a language server, providing methods for communicating with it using the
    Language Server Protocol (LSP).

    It provides methods for sending requests, responses, and notifications to the server
    and for registering handlers for requests and notifications from the server.

    Uses JSON-RPC 2.0 for communication with the server over stdin/stdout.
    """

    def __init__(
        self,
        ls_id: LanguageServerIdLike,
        determine_log_level: Callable[[str], int],
        logger: Callable[[str, str, StringDict | str], None] | None = None,
        request_timeout: float | None = None,
    ) -> None:
        """
        :param ls_id: the language server identifier
        :param determine_log_level: a function for log lines read from stderr, which determines the log level
        :param logger: the trace logger function
        :param request_timeout: the timeout, in seconds, for all requests sent to the language server. If None, no timeout will be applied.
        """
        self.ls_id = ls_id
        self._determine_log_level = determine_log_level
        self.send = LanguageServerRequest(self)
        """
        an object that can be used to send requests to the server 
        """
        self.notify = LspNotification(self.send_notification)
        """
        an object that can be used to send notifications to the server
        """
        self.request_id = 1
        """
        the next request id to use for requests
        """
        self._pending_requests: dict[Any, Request] = {}
        """
        maps request ids to Request objects that store the results or errors of the requests
        """
        self.read_lease_methods: frozenset[str] = frozenset()
        self.write_epoch = object()
        self.on_request_handlers: dict[str, Callable[[Any], Any]] = {}
        self.on_notification_handlers: dict[str, Callable[[Any], None]] = {}
        """
        maps method names to callback functions that handle notifications from the server
        """
        self._notification_observers: list[Callable[[str, Any], None]] = []
        self._capabilities_lock = threading.Lock()
        self._server_capabilities: dict[str, Any] = {}
        self._dynamic_registrations: dict[str, dict[str, Any]] = {}
        self._trace_log_fn = logger
        self.task_counter = 0
        self._is_stopping = False
        """
        Flag indicating whether the interface is in the process of stopping (or already stopped).
        Exception handlers should check this flag to avoid logging errors that are caused by the interface being stopped.
        """
        self._transport_closed = False
        self._session_generation = 0
        self._incoming_messages_queue: Queue[bytes] = Queue()
        self._request_timeout = request_timeout

        # Add thread locks for shared resources to prevent race conditions
        self._request_id_lock = threading.Lock()
        self._response_handlers_lock = threading.Lock()
        self._tasks_lock = threading.Lock()

        self._content_modified_retry_methods: frozenset[str] = frozenset()
        """
        The set of LSP method names for which `send_request` will retry a `ContentModified`
        (-32801) response instead of raising immediately. Empty by default, i.e. no retries,
        since retrying is only correct for methods this client has told the server (via
        `general.staleRequestSupport.retryOnContentModified`) that it will reissue; see
        `set_content_modified_retry_methods`.
        """
        self._content_modified_max_attempts = _CONTENT_MODIFIED_MAX_ATTEMPTS

    def set_request_timeout(self, timeout: float | None) -> None:
        """
        :param timeout: the timeout, in seconds, for all requests sent to the language server.
        """
        self._request_timeout = timeout

    def set_content_modified_retry_methods(self, methods: Iterable[str]) -> None:
        """
        Declares the LSP method names for which `send_request` should retry `ContentModified`
        (-32801) responses. This should mirror whatever methods are declared in
        `general.staleRequestSupport.retryOnContentModified` of the InitializeParams sent to the
        server: that declaration is a promise to the server about which requests the client will
        reissue on cancellation, so retrying anything outside of it would contradict what the
        server was told.

        :param methods: LSP method names (e.g. ``"textDocument/hover"``) eligible for retry.
        """
        self._content_modified_retry_methods = frozenset(methods)

    def set_content_modified_max_attempts(self, max_attempts: int) -> None:
        """Set the bounded attempt count for declared stale requests, including the first attempt."""
        if max_attempts < 1:
            raise ValueError("ContentModified max_attempts must be at least 1")
        self._content_modified_max_attempts = max_attempts

    @abstractmethod
    def is_running(self) -> bool:
        """
        Checks whether the language server interface is running
        """

    @property
    def server_capabilities(self) -> dict[str, Any]:
        """Negotiated static ``ServerCapabilities`` captured from the ``initialize`` response."""
        with self._capabilities_lock:
            return dict(self._server_capabilities)

    @server_capabilities.setter
    def server_capabilities(self, value: dict[str, Any]) -> None:
        with self._capabilities_lock:
            self._server_capabilities = dict(value) if isinstance(value, dict) else {}

    def get_server_capabilities(self) -> dict[str, Any]:
        """Return a thread-safe snapshot of negotiated static ``ServerCapabilities``."""
        return self.server_capabilities

    def has_dynamic_registration(self, method: str) -> bool:
        """Return whether ``method`` is currently dynamically registered via ``client/registerCapability``."""
        with self._capabilities_lock:
            return any(reg.get("method") == method for reg in self._dynamic_registrations.values())

    def get_dynamic_registration_options(self, method: str) -> list[Any]:
        """Return all ``registerOptions`` payloads registered dynamically for ``method``."""
        with self._capabilities_lock:
            return [reg.get("registerOptions") for reg in self._dynamic_registrations.values() if reg.get("method") == method]

    def _reset_capabilities(self) -> None:
        with self._capabilities_lock:
            self._server_capabilities.clear()
            self._dynamic_registrations.clear()

    def _capture_initialize_capabilities(self, method: str, payload: Any) -> None:
        if method == "initialize" and isinstance(payload, dict):
            raw_caps = payload.get("capabilities")
            if isinstance(raw_caps, dict):
                with self._capabilities_lock:
                    self._server_capabilities = dict(raw_caps)

    def _observe_capability_registration(self, method: str, params: Any) -> None:
        if not isinstance(params, dict):
            return
        if method == "client/registerCapability":
            registrations = params.get("registrations")
            if not isinstance(registrations, list):
                return
            with self._capabilities_lock:
                for reg in registrations:
                    if not isinstance(reg, dict):
                        continue
                    reg_id = reg.get("id")
                    reg_method = reg.get("method")
                    if isinstance(reg_id, str) and isinstance(reg_method, str):
                        self._dynamic_registrations[reg_id] = {
                            "method": reg_method,
                            "registerOptions": reg.get("registerOptions"),
                        }
        elif method == "client/unregisterCapability":
            unregistrations = params.get("unregisterations")
            if not isinstance(unregistrations, list):
                unregistrations = params.get("unregistrations")
            if not isinstance(unregistrations, list):
                return
            with self._capabilities_lock:
                for unreg in unregistrations:
                    if not isinstance(unreg, dict):
                        continue
                    reg_id = unreg.get("id")
                    if isinstance(reg_id, str):
                        self._dynamic_registrations.pop(reg_id, None)

    def start(self) -> None:
        """
        Starts communication with the language server
        """
        self._is_stopping = False
        with self._response_handlers_lock:
            self._session_generation += 1
            self._transport_closed = False
        self._reset_capabilities()
        self._start()

    @abstractmethod
    def _start(self) -> None:
        """
        Starts the actual communication mechanism with the language server, calling `_handle_body` for each message received from the
        language server
        """

    def stop(self, timeout: float = 5.0) -> None:
        """
        Terminates communication with the language server, freeing resources.
        Resources are freed even if the server has already exited, since processes it started may outlive it.

        :param timeout: the maximum time, in seconds, to wait for the language server to terminate before forcefully killing it
            (if applicable)
        """
        self._is_stopping = True

        log.info(f"Initiating shutdown with a {timeout}s timeout...")
        try:
            self._stop(timeout)
        finally:
            self._mark_transport_closed_and_cancel(LanguageServerTerminatedException("Language server stopped", self.ls_id))
            self._reset_capabilities()

    @abstractmethod
    def _stop(self, timeout: float) -> None:
        pass

    def _send_shutdown(self) -> None:
        """
        Signals shutdown to the server
        """
        log.info("Sending shutdown request to server")
        self.send_request("shutdown", timeout=2.0)
        log.info("Received shutdown response from server")
        log.info("Sending exit notification to server")
        self.notify.exit()
        log.info("Sent exit notification to server")

    def _send_shutdown_in_thread(self) -> None:
        """
        Signals shutdown to the server in a separate thread (requests can hang),
        and waits for the thread to complete with a timeout.

        :param timeout: timeout, in seconds, to wait for the requests to be handled
        """
        log.debug("Sending LSP shutdown request...")
        shutdown_thread = threading.Thread(target=self._send_shutdown)
        shutdown_thread.daemon = True
        shutdown_thread.start()
        shutdown_thread.join(timeout=2.0)
        if shutdown_thread.is_alive():
            log.debug("LSP shutdown request timed out, proceeding to terminate...")
        else:
            log.debug("LSP shutdown request completed.")

    def _trace(self, src: str, dest: str, message: str | StringDict) -> None:
        """
        Traces LS communication by logging the message with the source and destination of the message
        """
        if self._trace_log_fn is not None:
            self._trace_log_fn(src, dest, message)

    def _handle_body(self, body: bytes) -> None:
        """
        Parses the body text received from the language server process and invokes the appropriate handler
        """
        try:
            self._receive_payload(json.loads(body))
        except OSError as ex:
            log.error(f"Error processing payload: {ex}", exc_info=ex)
        except UnicodeDecodeError as ex:
            log.error(f"Decoding error for encoding={ENCODING}: {ex}")
        except json.JSONDecodeError as ex:
            log.error(f"JSON decoding error: {ex}")

    def _receive_payload(self, payload: StringDict) -> None:
        """
        Determine if the payload received from server is for a request, response, or notification and invoke the appropriate handler
        """
        self._trace("ls", "solidlsp", payload)
        try:
            if "method" in payload:
                if "id" in payload:
                    self._request_handler(payload)
                else:
                    self._notification_handler(payload)
            elif "id" in payload:
                self._response_handler(payload)
            else:
                log.error(f"Unknown payload type: {payload}")
        except Exception as err:
            log.error(f"Error handling server payload: {err}")

    def send_notification(self, method: str, params: dict | None = None) -> None:
        """
        Send notification pertaining to the given method to the server with the given parameters
        """
        self._send_payload(make_notification(method, params))

    def send_response(self, request_id: Any, params: PayloadLike) -> None:
        """
        Send response to the given request id to the server with the given parameters
        """
        self._send_payload(make_response(request_id, params))

    def send_error_response(self, request_id: Any, err: LSPError) -> None:
        """
        Send error response to the given request id to the server with the given error
        """
        self._send_payload(make_error_response(request_id, err))

    def _mark_transport_closed_and_cancel(self, exception: Exception, *, expected_generation: int | None = None) -> None:
        """Atomically mark the transport closed and fail all pending requests under the response lock."""
        with self._response_handlers_lock:
            if expected_generation is not None and self._session_generation != expected_generation:
                return
            self._transport_closed = True
            log.info("Cancelling %d pending language server requests", len(self._pending_requests))
            for request in self._pending_requests.values():
                log.info("Cancelling %s", request)
                request.on_error(exception)
            self._pending_requests.clear()

    def _cancel_pending_requests(self, exception: Exception) -> None:
        """
        Cancel all pending requests by setting their results to an error
        """
        with self._response_handlers_lock:
            log.info("Cancelling %d pending language server requests", len(self._pending_requests))
            for request in self._pending_requests.values():
                log.info("Cancelling %s", request)
                request.on_error(exception)
            self._pending_requests.clear()

    def _send_request_once(self, method: str, params: dict | None, *, timeout: float | None = None) -> Request.Result:
        """
        Sends a single request to the server (no retries) and waits for its response.
        """
        cancel_token = _CURRENT_REQUEST_CANCELLATION_TOKEN.get()
        if cancel_token is not None and cancel_token.is_cancelled:
            raise RequestCancelledError(f"Request {method} was cancelled before sending")

        with self._request_id_lock:
            request_id = self.request_id
            self.request_id += 1

        request = Request(request_id=request_id, method=method)
        log.debug("Starting: %s", request)

        with self._response_handlers_lock:
            if self._transport_closed:
                return Request.Result(error=LanguageServerTerminatedException("Language server transport is closed", self.ls_id))
            self._pending_requests[request_id] = request

        reg_id: int | None = None
        sent = False
        effective_timeout = self._request_timeout if timeout is None else timeout
        try:
            if cancel_token is not None:
                reg_id = cancel_token.register(request.on_cancelled)
                if cancel_token.is_cancelled:
                    raise RequestCancelledError(f"Request {method} ({request_id}) was cancelled before sending")

            self._send_payload(make_request(method, request_id, params))
            sent = True

            log.debug("Waiting for response to request %s with params:\n%s", method, params)
            result = request.get_result(timeout=effective_timeout)
            if result.cancelled_error is not None:
                raise result.cancelled_error
            if cancel_token is not None and cancel_token.is_cancelled:
                raise RequestCancelledError(f"Request {method} ({request_id}) was cancelled")
            log.debug("Completed: %s", request)
            return result
        except (TimeoutError, RequestCancelledError):
            with self._response_handlers_lock:
                removed = self._pending_requests.pop(request_id, None)
            if sent and removed is not None:
                try:
                    self.notify.cancel_request({"id": request_id})
                except Exception as cancel_err:
                    log.debug("Failed to send $/cancelRequest for %s (%s): %s", method, request_id, cancel_err)
            raise
        except BaseException:
            with self._response_handlers_lock:
                self._pending_requests.pop(request_id, None)
            raise
        finally:
            if cancel_token is not None:
                cancel_token.unregister(reg_id)

    def send_request(self, method: str, params: dict | None = None, *, timeout: float | None = None) -> PayloadLike:
        """
        Send request to the server, register the request id, and wait for the response.

        If `method` is one of the methods registered via `set_content_modified_retry_methods`,
        a response failing with the LSP `ContentModified` error (-32801) is retried a bounded
        number of times with a short delay instead of being surfaced to the caller immediately;
        see `_CONTENT_MODIFIED_MAX_ATTEMPTS` above. Methods that were not registered are never
        retried, regardless of the error, so as to not retry requests behind the server's back.
        """
        result = self._send_request_once(method, params, timeout=timeout)
        if not result.is_error():
            log.debug("Returning result:\n%s", result.payload)
            self._capture_initialize_capabilities(method, result.payload)
            return result.payload

        if method in self._content_modified_retry_methods:
            for attempt in range(2, self._content_modified_max_attempts + 1):
                is_content_modified = isinstance(result.error, LSPError) and result.error.code == LSPErrorCodes.ContentModified
                if not is_content_modified:
                    break
                log.info("Request %s got ContentModified (-32801); retrying (%d/%d)", method, attempt, self._content_modified_max_attempts)
                cancel_token = _CURRENT_REQUEST_CANCELLATION_TOKEN.get()
                if cancel_token is not None:
                    if cancel_token.wait(_CONTENT_MODIFIED_RETRY_DELAY):
                        raise RequestCancelledError(f"Request {method} was cancelled during ContentModified retry delay")
                else:
                    time.sleep(_CONTENT_MODIFIED_RETRY_DELAY)
                result = self._send_request_once(method, params, timeout=timeout)
                if not result.is_error():
                    log.debug("Returning result:\n%s", result.payload)
                    self._capture_initialize_capabilities(method, result.payload)
                    return result.payload

        raise SolidLSPException(f"Error processing request {method} with params:\n{params}", cause=result.error) from result.error

    @abstractmethod
    def _send_payload(self, payload: StringDict) -> None:
        """
        Send the given payload to the server
        """

    def on_request(self, method: str, cb: Callable[[Any], Any]) -> None:
        """
        Register the callback function to handle requests from the server to the client for the given method
        """
        self.on_request_handlers[method] = cb

    def on_notification(self, method: str, cb: Callable[[Any], None]) -> None:
        """
        Register the callback function to handle notifications from the server to the client for the given method
        """
        self.on_notification_handlers[method] = cb

    def on_any_notification(self, cb: Callable[[str, Any], None]) -> None:
        """
        Register an observer that is invoked for every notification received from the server.
        """
        self._notification_observers.append(cb)

    def _response_handler(self, response: StringDict) -> None:
        """
        Handle the response received from the server for a request, using the id to determine the request
        """
        response_id = response["id"]
        with self._response_handlers_lock:
            request = self._pending_requests.pop(response_id, None)
            if request is None and isinstance(response_id, str) and response_id.isdigit():
                request = self._pending_requests.pop(int(response_id), None)

            if request is None:  # need to convert response_id to the right type
                log.debug("Request interrupted by user or not found for ID %s", response_id)
                return

        if "result" in response and "error" not in response:
            request.on_result(response["result"])
        elif "result" not in response and "error" in response:
            request.on_error(LSPError.from_lsp(response["error"]))
        else:
            request.on_error(LSPError(ErrorCodes.InvalidRequest, ""))

    def _request_handler(self, response: StringDict) -> None:
        """
        Handle the request received from the server: call the appropriate callback function and return the result
        """
        method = response.get("method", "")
        params = response.get("params")
        request_id = response.get("id")
        handler = self.on_request_handlers.get(method)
        if not handler:
            if method in ("client/registerCapability", "client/unregisterCapability"):
                try:
                    self._observe_capability_registration(method, params)
                    self.send_response(request_id, None)
                except Exception as ex:
                    self.send_error_response(request_id, LSPError(ErrorCodes.InternalError, str(ex)))
                return
            self.send_error_response(
                request_id,
                LSPError(
                    ErrorCodes.MethodNotFound,
                    f"method '{method}' not handled on client.",
                ),
            )
            return
        try:
            response_payload = handler(params)
            self._observe_capability_registration(method, params)
            self.send_response(request_id, response_payload)
        except LSPError as ex:
            self.send_error_response(request_id, ex)
        except Exception as ex:
            self.send_error_response(request_id, LSPError(ErrorCodes.InternalError, str(ex)))

    def _notification_handler(self, response: StringDict) -> None:
        """
        Handle the notification received from the server: call the appropriate callback function
        """
        method = response.get("method", "")
        params = response.get("params")

        for observer in self._notification_observers:
            try:
                observer(method, params)
            except asyncio.CancelledError:
                return
            except Exception as ex:
                if not self._is_stopping:
                    log.error("Error handling notification observer for method '%s': %s", method, ex, exc_info=ex)

        handler = self.on_notification_handlers.get(method)
        if not handler:
            log.warning("Unhandled method '%s'", method)
            return
        try:
            handler(params)
        except asyncio.CancelledError:
            return
        except Exception as ex:
            if not self._is_stopping:
                log.error("Error handling notification for method '%s': %s", method, ex, exc_info=ex)


class StdioLanguageServer(LanguageServerInterface):
    """
    Represents a language server interface where the language server is launched as a subprocess
    and communication takes place over the process' stdin/stdout streams.
    """

    def __init__(
        self,
        process_launch_info: ProcessLaunchInfo,
        ls_id: LanguageServerIdLike,
        determine_log_level: Callable[[str], int],
        logger: Callable[[str, str, StringDict | str], None] | None = None,
        start_independent_lsp_process: bool = True,
        request_timeout: float | None = None,
    ) -> None:
        """
        :param process_launch_info: the information required to launch the language server process
        :param ls_id: the language
        :param determine_log_level: a function for log lines read from stderr, which determines the log level
        :param logger: the trace logger function
        :param start_independent_lsp_process: whether to start the language server process in an independent process group
        :param request_timeout: the timeout, in seconds, for all requests sent to the language server. If None, no timeout will be applied.
        """
        super().__init__(ls_id, determine_log_level, logger, request_timeout)

        self._process_launch_info = process_launch_info
        self._process: ManagedSubprocess[bytes] | None = None
        self._start_independent_lsp_process = start_independent_lsp_process
        self._stdin_lock = threading.Lock()
        self._stdout_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None

    def is_running(self) -> bool:
        return self._process is not None and self._process.poll() is None and not self._transport_closed

    def _start(self) -> None:
        log.info("Starting language server process via command: %s", self._process_launch_info.cmd)

        process = subprocess_util.ManagedSubprocessLauncher.get_instance().launch(
            self._process_launch_info, name=f"LS[{self.ls_id.get_key()}]", start_new_session=self._start_independent_lsp_process
        )
        self._process = process

        # Check if process terminated immediately
        if process.returncode is not None:
            log.error("Language server has already terminated/could not be started")
            # Process has already terminated
            stderr_data = process.stderr.read() if process.stderr else b""
            error_message = stderr_data.decode("utf-8", errors="replace")
            raise RuntimeError(f"Process terminated immediately with code {process.returncode}. Error: {error_message}")

        # start threads to read stdout and stderr of the process
        session_generation = self._session_generation
        self._stdout_thread = threading.Thread(
            target=self._read_ls_process_stdout,
            args=(process, session_generation),
            name=f"LSP-stdout-reader:{self.ls_id.get_key()}",
            daemon=True,
        )
        self._stdout_thread.start()
        self._stderr_thread = threading.Thread(
            target=self._read_ls_process_stderr,
            args=(process,),
            name=f"LSP-stderr-reader:{self.ls_id.get_key()}",
            daemon=True,
        )
        self._stderr_thread.start()

    def _stop(self, timeout: float) -> None:
        process = self._process
        if process is None:
            log.debug("Server process is None, cannot shutdown.")
            return

        stdin_closed = False
        try:
            # send LSP shutdown and close stdin to signal no more input (without blocking on a wedged writer)
            try:
                if self.is_running():
                    self._send_shutdown_in_thread()
                if self._stdin_lock.acquire(blocking=False):
                    try:
                        self._safely_close_pipe(process.stdin)
                        stdin_closed = True
                    finally:
                        self._stdin_lock.release()
            except Exception as e:
                log.debug(f"Exception during graceful shutdown: {e}")
                # Ignore errors here, we are proceeding to terminate anyway.
            # terminate the process
            process.terminate(timeout=timeout)
        finally:
            self._process = None
            if not stdin_closed and self._stdin_lock.acquire(blocking=False):
                try:
                    self._safely_close_pipe(process.stdin)
                finally:
                    self._stdin_lock.release()
            # Reader threads own closing stdout/stderr in their own finally blocks so _stop()
            # never deadlocks on CPython's BufferedReader internal lock while readline() is blocked.
            for reader_thread, pipe in ((self._stdout_thread, process.stdout), (self._stderr_thread, process.stderr)):
                if reader_thread is not None:
                    reader_thread.join(timeout=0.2)
                    if not reader_thread.is_alive():
                        self._safely_close_pipe(pipe)
            self._stdout_thread = None
            self._stderr_thread = None

    @staticmethod
    def _safely_close_pipe(pipe: IO[AnyStr] | None) -> None:
        """Safely close a pipe, ignoring any exceptions."""
        if pipe and not pipe.closed:
            try:
                pipe.close()
            except Exception:
                pass

    def _read_bytes_from_process(self, process: ManagedSubprocess[bytes], stream: IO[bytes], num_bytes: int) -> bytes:
        """Read exactly num_bytes from process stdout"""
        data = b""
        empty_reads = 0
        while len(data) < num_bytes:
            chunk = stream.read(num_bytes - len(data))
            if not chunk:
                empty_reads += 1
                if process.poll() is not None or empty_reads >= 50:
                    raise LanguageServerTerminatedException(
                        f"Process terminated while trying to read response (read {len(data)} of {num_bytes} bytes before termination)",
                        ls_id=self.ls_id,
                    )
                # Process still running but no data available yet, retry briefly
                time.sleep(0.01)
                continue
            empty_reads = 0
            data += chunk
        return data

    def _read_ls_process_stdout(
        self,
        process: ManagedSubprocess[bytes] | None = None,
        session_generation: int | None = None,
    ) -> None:
        """
        Continuously read from the language server process stdout and handle the messages
        invoking the registered response and notification handlers
        """
        if process is None:
            process = self._process
        if session_generation is None:
            session_generation = self._session_generation
        stdout = process.stdout if process else None
        exception: Exception | None = None
        try:
            while process is not None and stdout is not None:
                line = stdout.readline()
                if not line:
                    break
                try:
                    num_bytes = content_length(line)
                except ValueError:
                    continue
                if num_bytes is None:
                    continue
                while line and line.strip():
                    line = stdout.readline()
                if not line:
                    break
                body = self._read_bytes_from_process(process, stdout, num_bytes)

                self._handle_body(body)
        except LanguageServerTerminatedException as e:
            exception = e
        except (BrokenPipeError, ConnectionResetError, ValueError, OSError) as e:
            if not self._is_stopping:
                exception = LanguageServerTerminatedException(
                    "Language server process terminated while reading stdout", self.ls_id, cause=e
                )
        except Exception as e:
            exception = LanguageServerTerminatedException(
                "Unexpected error while reading stdout from language server process", self.ls_id, cause=e
            )
        finally:
            self._safely_close_pipe(stdout)
        log.info("Language server stdout reader thread has terminated")
        with self._response_handlers_lock:
            if self._session_generation != session_generation:
                return
            is_stopping = self._is_stopping
            if is_stopping:
                self._transport_closed = True
                return
        if exception is None:
            exception = LanguageServerTerminatedException("Language server stdout read process terminated unexpectedly", self.ls_id)
        log.error(str(exception))
        self._mark_transport_closed_and_cancel(exception, expected_generation=session_generation)

    def _read_ls_process_stderr(self, process: ManagedSubprocess[bytes] | None = None) -> None:
        """
        Continuously read from the language server process stderr and log the messages
        """
        if process is None:
            process = self._process
        stderr = process.stderr if process else None
        try:
            while process is not None and stderr is not None:
                line = stderr.readline()
                if not line:
                    break
                line_str = line.decode(ENCODING, errors="replace").rstrip("\r\n")
                if not line_str:
                    continue
                level = self._determine_log_level(line_str)
                log.log(level, line_str)
        except (ValueError, OSError) as e:
            if not self._is_stopping:
                log.error("Error while reading stderr from language server process: %s", e, exc_info=e)
        except Exception as e:
            log.error("Error while reading stderr from language server process: %s", e, exc_info=e)
        finally:
            self._safely_close_pipe(stderr)
        if not self._is_stopping:
            log.error("Language server stderr reader thread terminated unexpectedly")
        else:
            log.info("Language server stderr reader thread has terminated")

    def _send_payload(self, payload: StringDict) -> None:
        # Read the session generation, process, and stdin once: `_stop` closes stdin, waits for the
        # process to terminate and only then nulls `_process`, so a second read could see a different
        # session than the one that was checked.
        session_generation = self._session_generation
        process = self._process
        stdin = process.stdin if process else None
        if not stdin or self._transport_closed:
            if "id" in payload and "method" in payload:
                self._mark_transport_closed_and_cancel(
                    LanguageServerTerminatedException("Stdio server is not running", self.ls_id),
                    expected_generation=session_generation,
                )
            return
        self._trace("solidlsp", "ls", payload)
        msg = create_message(payload)

        # Use lock to prevent concurrent writes to stdin that cause buffer corruption
        with self._stdin_lock:
            try:
                # fence changes still in the pipe before a local read can use an older answer
                if self.read_lease_methods and payload.get("method") not in self.read_lease_methods:
                    self.write_epoch = object()
                stdin.writelines(msg)
                stdin.flush()
            except (BrokenPipeError, ConnectionResetError, OSError, ValueError) as e:
                # The server is gone; a pipe that broke raises OSError, a stdin which `_stop`
                # already closed raises ValueError. Either way fail fast with
                # LanguageServerTerminatedException (the restart path's signal) instead of
                # stranding the just-registered request until its timeout (#2004).
                # Mirrors TCPLanguageServer.
                log.error(f"Failed to write to stdin: {e}")
                self._mark_transport_closed_and_cancel(
                    LanguageServerTerminatedException("Stdio send error", self.ls_id, cause=e),
                    expected_generation=session_generation,
                )
                return


@dataclass
class TCPConnectionInfo:
    """Connection parameters for an LSP server reachable over a TCP socket."""

    host: str = "127.0.0.1"
    port: int = 6008
    connection_timeout: float = 30.0
    retry_interval: float = 1.0


class TCPLanguageServer(LanguageServerInterface):
    """LanguageServerInterface that connects to an already-running LSP server over TCP.

    Unlike :class:`StdioLanguageServer`, this class does not own the server process — it
    connects to an externally-managed server (e.g. the Godot editor) and simply closes
    the socket on stop. No LSP ``shutdown``/``exit`` sequence is sent, because the remote
    server is expected to keep running after Serena disconnects.
    """

    def __init__(
        self,
        connection_info: TCPConnectionInfo,
        ls_id: LanguageServerIdLike,
        determine_log_level: Callable[[str], int],
        logger: Callable[[str, str, StringDict | str], None] | None = None,
        request_timeout: float | None = None,
    ) -> None:
        super().__init__(ls_id, determine_log_level, logger, request_timeout)
        self._connection_info = connection_info
        self._sock: socket.socket | None = None
        self._file: Any = None  # socket.makefile("rb") - buffered reader
        self._write_lock = threading.Lock()

    def is_running(self) -> bool:
        return self._sock is not None and not self._transport_closed

    def _start(self) -> None:
        deadline = time.monotonic() + self._connection_info.connection_timeout
        last_exc: Exception | None = None
        while True:
            try:
                sock = socket.create_connection((self._connection_info.host, self._connection_info.port), timeout=5.0)
                sock.settimeout(None)
                self._sock = sock
                self._file = sock.makefile("rb")
                log.info("TCPLanguageServer connected to %s:%d", self._connection_info.host, self._connection_info.port)
                break
            except OSError as exc:
                last_exc = exc
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError(
                        f"Could not connect to {self._connection_info.host}:{self._connection_info.port} "
                        f"within {self._connection_info.connection_timeout}s"
                    ) from last_exc
                log.debug(
                    "TCPLanguageServer: connection failed (%s), retrying in %.1fs (%.0fs left)",
                    exc,
                    self._connection_info.retry_interval,
                    remaining,
                )
                time.sleep(min(self._connection_info.retry_interval, remaining))

        session_generation = self._session_generation
        local_sock = self._sock
        local_file = self._file
        self._reader_thread: threading.Thread | None = threading.Thread(
            target=self._read_loop,
            args=(local_sock, local_file, session_generation),
            name=f"LSP-tcp-reader:{self.ls_id.get_key()}",
            daemon=True,
        )
        self._reader_thread.start()

    def _stop(self, timeout: float) -> None:
        # Close the socket first — this unblocks any readline() in the reader thread.
        # BufferedReader.close() acquires an internal lock that readline() holds while
        # blocked waiting for data; closing the socket first causes readline() to return
        # with an error, releasing the lock before we call f.close().
        sock = self._sock
        self._sock = None
        f = self._file
        self._file = None
        if sock:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                sock.close()
            except Exception:
                pass
        reader = getattr(self, "_reader_thread", None)
        if reader is not None and reader.is_alive() and reader is not threading.current_thread():
            reader.join(timeout=min(timeout, 2.0))
        if f:
            try:
                f.close()
            except Exception:
                pass

    def _send_payload(self, payload: StringDict) -> None:
        session_generation = self._session_generation
        sock = self._sock
        if sock is None or self._transport_closed:
            if "id" in payload and "method" in payload:
                self._mark_transport_closed_and_cancel(
                    LanguageServerTerminatedException("TCP server is not connected", self.ls_id),
                    expected_generation=session_generation,
                )
            return
        self._trace("solidlsp", "ls", payload)
        data = b"".join(create_message(payload))
        with self._write_lock:
            try:
                sock.sendall(data)
            except OSError as e:
                log.error("Failed to write to TCP language server: %s", e)
                if self._sock is sock:
                    self._sock = None
                    self._file = None
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except Exception:
                    pass
                try:
                    sock.close()
                except Exception:
                    pass
                self._mark_transport_closed_and_cancel(
                    LanguageServerTerminatedException("TCP send error", self.ls_id, cause=e),
                    expected_generation=session_generation,
                )

    def _read_loop(
        self,
        local_sock: socket.socket | None = None,
        local_file: Any = None,
        session_generation: int | None = None,
    ) -> None:
        """Read Content-Length-framed LSP messages from the TCP socket and dispatch them."""
        exception: Exception | None = None
        if local_sock is None:
            local_sock = self._sock
        if local_file is None:
            local_file = self._file
        if session_generation is None:
            session_generation = self._session_generation
        try:
            while local_sock is not None and self._sock is local_sock:
                f = local_file
                if f is None:
                    break
                try:
                    line = f.readline()
                except OSError as exc:
                    if not self._is_stopping and self._session_generation == session_generation:
                        exception = LanguageServerTerminatedException("TCP read error", self.ls_id, cause=exc)
                    break
                if not line:
                    break
                try:
                    num_bytes = content_length(line)
                except ValueError:
                    continue
                if num_bytes is None:
                    continue
                while line and line.strip():
                    try:
                        line = f.readline()
                    except OSError:
                        line = b""
                        break
                if not line:
                    continue
                try:
                    body = f.read(num_bytes)
                except OSError as exc:
                    if not self._is_stopping and self._session_generation == session_generation:
                        exception = LanguageServerTerminatedException("TCP read error", self.ls_id, cause=exc)
                    break
                if len(body) < num_bytes:
                    break
                self._handle_body(body)
        except Exception as exc:
            exception = LanguageServerTerminatedException("Unexpected error in TCP language server read loop", self.ls_id, cause=exc)
        finally:
            if local_sock is not None and self._sock is local_sock:
                self._sock = None
            if local_file is not None and self._file is local_file:
                self._file = None
            if local_file is not None:
                try:
                    local_file.close()
                except Exception:
                    pass
            if local_sock is not None:
                try:
                    local_sock.close()
                except Exception:
                    pass
        log.info("TCP language server read loop has terminated")
        with self._response_handlers_lock:
            if self._session_generation != session_generation:
                return
            is_stopping = self._is_stopping
            if is_stopping:
                self._transport_closed = True
                return
        if exception is None:
            exception = LanguageServerTerminatedException("TCP language server read loop terminated unexpectedly", self.ls_id)
        log.error(str(exception))
        self._mark_transport_closed_and_cancel(exception, expected_generation=session_generation)
