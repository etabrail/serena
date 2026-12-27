"""
Tests of the tracking of the work which language servers report as work-done progress.
"""

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any, cast

import pytest

from solidlsp.ls_progress import ServerWorkOutcome, WorkDoneProgressTracker
from test.solidlsp.util.fake_server import FakeLanguageServerInterface

_LONG = 30.0
"""a duration, in seconds, which elapses only if a wait does not end as intended"""


@pytest.fixture
def server() -> FakeLanguageServerInterface:
    return FakeLanguageServerInterface()


@pytest.fixture
def tracker(server: FakeLanguageServerInterface) -> WorkDoneProgressTracker:
    return WorkDoneProgressTracker(cast(Any, server), "test server")


@contextmanager
def _in_background(*steps: Callable[[], None], interval: float = 0.1) -> Iterator[None]:
    """
    Executes the given steps in a separate thread, pausing before each step.
    """

    def run() -> None:
        for step in steps:
            time.sleep(interval)
            step()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    yield
    thread.join()


@contextmanager
def _assert_faster_than(duration: float) -> Iterator[None]:
    start_time = time.monotonic()
    yield
    assert time.monotonic() - start_time < duration


def test_server_without_work_is_idle(tracker: WorkDoneProgressTracker) -> None:
    with _assert_faster_than(_LONG / 2):
        assert tracker.wait_until_idle(_LONG, start_grace=_LONG, quiet_period=_LONG) == ServerWorkOutcome.IDLE


def test_waits_until_all_work_has_ended(server: FakeLanguageServerInterface, tracker: WorkDoneProgressTracker) -> None:
    server.begin_work("index", "Indexing")
    server.begin_work("compile", "Compiling core")
    server.report_work("index", 50)
    server.end_work("index")

    assert tracker.has_active_work()
    assert tracker.wait_until_idle(0.1) == ServerWorkOutcome.TIMEOUT
    assert "Compiling core" in tracker.describe()
    assert "Indexing" not in tracker.describe()

    with _in_background(lambda: server.end_work("compile")):
        assert tracker.wait_until_idle(_LONG) == ServerWorkOutcome.IDLE
    assert not tracker.has_active_work()


def test_end_of_unknown_or_ended_work_does_not_affect_other_work(
    server: FakeLanguageServerInterface, tracker: WorkDoneProgressTracker
) -> None:
    server.begin_work("a")
    server.begin_work("b")
    server.end_work("unknown")
    server.end_work("a")
    server.end_work("a")

    assert tracker.wait_until_idle(0.1) == ServerWorkOutcome.TIMEOUT


def test_partial_results_are_not_work(server: FakeLanguageServerInterface, tracker: WorkDoneProgressTracker) -> None:
    server.emit("$/progress", {"token": "references", "value": [{"uri": "file:///a.py"}]})

    assert tracker.wait_until_idle(0.0) == ServerWorkOutcome.IDLE


def test_waits_for_expected_work_to_begin_and_end(server: FakeLanguageServerInterface, tracker: WorkDoneProgressTracker) -> None:
    tracker.expect_work()

    with _in_background(lambda: server.begin_work("a"), lambda: server.end_work("a")):
        assert tracker.wait_until_idle(_LONG, start_grace=_LONG) == ServerWorkOutcome.IDLE


def test_expected_work_which_ended_before_the_wait_is_not_awaited_again(
    server: FakeLanguageServerInterface, tracker: WorkDoneProgressTracker
) -> None:
    tracker.expect_work()
    server.begin_work("a")
    server.end_work("a")

    assert tracker.wait_until_idle(0.0) == ServerWorkOutcome.IDLE


@pytest.mark.parametrize("is_announced", [False, True])
def test_gives_up_on_work_which_does_not_begin(
    server: FakeLanguageServerInterface, tracker: WorkDoneProgressTracker, is_announced: bool
) -> None:
    # servers such as Gleam's create tokens at start-up which they use only if there is work to do
    if is_announced:
        server.create_token("download")
    else:
        tracker.expect_work()

    with _assert_faster_than(_LONG / 2):
        assert tracker.wait_until_idle(_LONG, start_grace=0.1) == ServerWorkOutcome.NO_WORK
    assert tracker.wait_until_idle(0.0) == ServerWorkOutcome.IDLE


def test_time_granted_for_work_to_begin_does_not_prolong_wait_for_work_which_has_begun(
    server: FakeLanguageServerInterface, tracker: WorkDoneProgressTracker
) -> None:
    server.begin_work("a")

    with _assert_faster_than(_LONG / 2):
        assert tracker.wait_until_idle(0.1, start_grace=_LONG) == ServerWorkOutcome.TIMEOUT


def test_announced_work_is_awaited(server: FakeLanguageServerInterface, tracker: WorkDoneProgressTracker) -> None:
    server.create_token("a")

    assert tracker.wait_until_idle(0.1) == ServerWorkOutcome.TIMEOUT
    with _in_background(lambda: server.begin_work("a"), lambda: server.end_work("a")):
        assert tracker.wait_until_idle(_LONG) == ServerWorkOutcome.IDLE


def test_quiet_period_bridges_gap_between_successive_work(server: FakeLanguageServerInterface, tracker: WorkDoneProgressTracker) -> None:
    server.begin_work("import")

    with _in_background(
        lambda: server.end_work("import"),
        lambda: server.begin_work("index"),
        lambda: server.end_work("index"),
    ):
        assert tracker.wait_until_idle(_LONG, quiet_period=1.0) == ServerWorkOutcome.IDLE
        assert not tracker.has_active_work()


def test_other_indication_of_readiness_ends_expectation_but_not_reported_work(
    server: FakeLanguageServerInterface, tracker: WorkDoneProgressTracker
) -> None:
    tracker.expect_work()
    with _in_background(tracker.cancel_expected_work):
        assert tracker.wait_until_idle(_LONG) == ServerWorkOutcome.IDLE

    server.begin_work("a")
    tracker.cancel_expected_work()
    assert tracker.wait_until_idle(0.1) == ServerWorkOutcome.TIMEOUT


@pytest.mark.parametrize("start_grace", [None, _LONG])
def test_wait_ends_if_server_stops(
    server: FakeLanguageServerInterface, tracker: WorkDoneProgressTracker, start_grace: float | None
) -> None:
    tracker.expect_work()

    with _assert_faster_than(_LONG / 2), _in_background(server.stop):
        assert tracker.wait_until_idle(_LONG, start_grace=start_grace) == ServerWorkOutcome.STOPPED


def test_reset_ends_wait(server: FakeLanguageServerInterface, tracker: WorkDoneProgressTracker) -> None:
    server.create_token("a")
    server.begin_work("b")
    tracker.expect_work()

    with _in_background(tracker.reset):
        assert tracker.wait_until_idle(_LONG) == ServerWorkOutcome.IDLE
