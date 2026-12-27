"""
Tracking of the work which language servers report as work-done progress.
"""
# SPDX-License-Identifier: MIT

import logging
import math
import threading
import time
from enum import Enum

from solidlsp.ls_process import LanguageServerInterface
from solidlsp.lsp_protocol_handler.lsp_types import ProgressParams, ProgressToken, WorkDoneProgressCreateParams

log = logging.getLogger(__name__)


class ServerWorkOutcome(Enum):
    """
    The way in which a wait for a language server's work ended
    """

    IDLE = "idle"
    """the server has finished its work"""

    NO_WORK = "no-work"
    """the server did not begin the expected work within the time granted for it"""

    TIMEOUT = "timeout"
    """the server still had work to do when the time was up"""

    STOPPED = "stopped"
    """the server is no longer running"""

    def is_ready(self) -> bool:
        """
        :return: whether the server has no work left to do
        """
        return self in (ServerWorkOutcome.IDLE, ServerWorkOutcome.NO_WORK)


class WorkDoneProgressTracker:
    """
    Tracks the work which a language server reports via the request `window/workDoneProgress/create` and the
    notification `$/progress`, such that one can wait for the server to finish it.

    Servers report work throughout a session, e.g. whenever a file is opened.
    The tracker therefore tells whether there is work at present, never whether the server has finished for good.

    A server is considered to have work from the moment at which it creates a progress token, i.e. before the work begins.
    Since servers may create tokens which they never use, such an announcement is treated like work which the client expects.
    """

    _SERVER_CHECK_INTERVAL = 0.25
    """the time, in seconds, after which a wait checks whether the server is still running"""

    def __init__(self, server: LanguageServerInterface, server_name: str) -> None:
        """
        :param server: the server whose messages to handle
        :param server_name: the name of the server to use in log messages
        """
        self._server = server
        self._server_name = server_name
        self._condition = threading.Condition()
        self._active_work: dict[ProgressToken, str] = {}
        """maps the tokens of the work which has begun to the titles"""
        self._announced_work: set[ProgressToken] = set()
        self._is_work_expected = False
        self._last_report_time = -math.inf

        server.on_request("window/workDoneProgress/create", self._handle_token_creation)
        server.on_notification("$/progress", self._handle_progress)

    def _handle_token_creation(self, params: WorkDoneProgressCreateParams) -> None:
        with self._condition:
            self._announced_work.add(params["token"])
            self._register_report()

    def _handle_progress(self, params: ProgressParams) -> None:
        # disregard partial results, which are reported via the same notification
        token, value = params["token"], params["value"]
        if not isinstance(value, dict):
            return

        match value.get("kind"):
            case "begin":
                title = value.get("title", "")
                with self._condition:
                    self._announced_work.discard(token)
                    self._active_work[token] = title
                    self._register_report()
                log.info("%s began work [%s]: %s", self._server_name, token, title)
            case "report":
                log.debug("%s reports [%s]: %s (%s%%)", self._server_name, token, value.get("message"), value.get("percentage"))
            case "end":
                with self._condition:
                    self._announced_work.discard(token)
                    title = self._active_work.pop(token, "")
                    if not self._active_work:
                        self._is_work_expected = False
                    self._register_report()
                log.info("%s finished work [%s]: %s", self._server_name, token, value.get("message") or title)

    def _register_report(self) -> None:
        self._last_report_time = time.monotonic()
        self._condition.notify_all()

    def _is_work_pending(self) -> bool:
        """
        :return: whether the server has yet to begin the work which is expected or announced
        """
        return not self._active_work and (self._is_work_expected or bool(self._announced_work))

    def reset(self) -> None:
        """
        Discards all work, e.g. because the process which performs it has ended.
        """
        with self._condition:
            self._active_work.clear()
            self._announced_work.clear()
            self._is_work_expected = False
            self._condition.notify_all()

    def expect_work(self) -> None:
        """
        Declares that the server is about to begin work which it has not reported yet.
        The expectation is met as soon as the server has finished all work that has begun.
        """
        with self._condition:
            self._is_work_expected = True

    def cancel_expected_work(self) -> None:
        """
        Declares that no further work is expected, because the server has indicated its readiness in another way.
        Work which the server itself has reported is unaffected.
        """
        with self._condition:
            self._is_work_expected = False
            self._condition.notify_all()

    def has_active_work(self) -> bool:
        """
        :return: whether there is work which has begun but not ended
        """
        with self._condition:
            return bool(self._active_work)

    def describe(self) -> str:
        """
        :return: a compact description of the present work
        """
        with self._condition:
            active_work = sorted(title or str(token) for token, title in self._active_work.items())
            announced_work = sorted(str(token) for token in self._announced_work)
            return f"active={active_work}, announced={announced_work}, expected={self._is_work_expected}"

    def wait_until_idle(self, timeout: float, start_grace: float | None = None, quiet_period: float = 0.0) -> ServerWorkOutcome:
        """
        Waits until the server has finished all work which it has reported and which is expected.

        :param timeout: the maximum time, in seconds, to wait for the work to end
        :param start_grace: the maximum time, in seconds, to first wait for expected or announced work to begin, if none has;
            thereafter, such work is no longer expected. If None, it may begin at any time before the timeout.
        :param quiet_period: the time, in seconds, for which the server must not have reported anything in order to be
            considered idle. Specify this for servers which pause between successive pieces of work.
        :return: the outcome
        """
        log.info("Waiting for %s to finish its work ...", self._server_name)
        outcome = self._wait_until_idle(timeout, start_grace, quiet_period)
        match outcome:
            case ServerWorkOutcome.IDLE:
                log.info("%s has finished its work", self._server_name)
            case ServerWorkOutcome.NO_WORK:
                log.info("%s did not begin any work within %.1fs; assuming that it is ready", self._server_name, start_grace)
            case ServerWorkOutcome.TIMEOUT:
                log.warning("%s did not finish its work within %.1fs: %s", self._server_name, timeout, self.describe())
            case ServerWorkOutcome.STOPPED:
                log.warning("%s stopped before finishing its work: %s", self._server_name, self.describe())
        return outcome

    def _wait_until_idle(self, timeout: float, start_grace: float | None, quiet_period: float) -> ServerWorkOutcome:
        with self._condition:
            wait_start_time = time.monotonic()
            deadline = wait_start_time + timeout
            if start_grace is not None and self._is_work_pending():
                deadline += start_grace
            while True:
                now = time.monotonic()
                next_check_time = min(deadline, now + self._SERVER_CHECK_INTERVAL)

                # determine whether the server is idle
                if self._is_work_pending():
                    if start_grace is not None:
                        start_deadline = max(wait_start_time, self._last_report_time) + start_grace
                        if now >= start_deadline:
                            self._is_work_expected = False
                            self._announced_work.clear()
                            return ServerWorkOutcome.NO_WORK
                        next_check_time = min(next_check_time, start_deadline)
                elif not self._active_work:
                    quiet_deadline = self._last_report_time + quiet_period
                    if now >= quiet_deadline:
                        return ServerWorkOutcome.IDLE
                    next_check_time = min(next_check_time, quiet_deadline)

                # determine whether further waiting is futile
                if not self._server.is_running():
                    return ServerWorkOutcome.STOPPED
                if now >= deadline:
                    return ServerWorkOutcome.TIMEOUT

                self._condition.wait(next_check_time - now)
