import threading
import time

import pytest

from serena.task_executor import TaskExecutor


@pytest.fixture
def executor():
    """
    Fixture for a basic SerenaAgent without a project
    """
    return TaskExecutor("TestExecutor")


class Task:
    def __init__(self, delay: float, exception: bool = False):
        self.delay = delay
        self.exception = exception
        self.did_run = False

    def run(self):
        self.did_run = True
        time.sleep(self.delay)
        if self.exception:
            raise ValueError("Task failed")
        return True


def test_task_executor_sequence(executor):
    """
    Tests that a sequence of tasks is executed correctly
    """
    future1 = executor.issue_task(Task(1).run, name="task1")
    future2 = executor.issue_task(Task(1).run, name="task2")
    assert future1.result() is True
    assert future2.result() is True


def test_task_executor_exception(executor):
    """
    Tests that tasks that raise exceptions are handled correctly, i.e. that
      * the exception is propagated,
      * subsequent tasks are still executed.
    """
    future1 = executor.issue_task(Task(1, exception=True).run, name="task1")
    future2 = executor.issue_task(Task(1).run, name="task2")
    have_exception = False
    try:
        assert future1.result()
    except Exception as e:
        assert isinstance(e, ValueError)
        have_exception = True
    assert have_exception
    assert future2.result() is True


def test_task_executor_cancel_current(executor):
    """
    Tests that tasks that are cancelled are handled correctly, i.e. that
      * subsequent tasks are executed as soon as cancellation ensues.
      * the cancelled task raises CancelledError when result() is called.
    """
    start_time = time.time()
    future1 = executor.issue_task(Task(10).run, name="task1")
    future2 = executor.issue_task(Task(1).run, name="task2")
    time.sleep(1)
    future1.cancel()
    assert future2.result() is True
    end_time = time.time()
    assert (end_time - start_time) < 9, "Cancelled task did not stop in time"
    have_cancelled_error = False
    try:
        future1.result()
    except Exception as e:
        assert e.__class__.__name__ == "CancelledError"
        have_cancelled_error = True
    assert have_cancelled_error


def test_task_executor_cancel_future(executor):
    """
    Tests that when a future task is cancelled, it is never run at all
    """
    task1 = Task(10)
    task2 = Task(1)
    future1 = executor.issue_task(task1.run, name="task1")
    future2 = executor.issue_task(task2.run, name="task2")
    time.sleep(1)
    future2.cancel()
    future1.cancel()
    try:
        future2.result()
    except:
        pass
    assert task1.did_run
    assert not task2.did_run


def test_task_executor_cancellation_via_task_info(executor):
    start_time = time.time()
    executor.issue_task(Task(10).run, "task1")
    executor.issue_task(Task(10).run, "task2")
    task_infos = executor.get_current_tasks()
    task_infos2 = executor.get_current_tasks()

    # test expected tasks
    assert len(task_infos) == 2
    assert "task1" in task_infos[0].name
    assert "task2" in task_infos[1].name

    # test task identifiers being stable
    assert task_infos2[0].task_id == task_infos[0].task_id

    # test cancellation
    task_infos[0].cancel()
    time.sleep(0.5)
    task_infos3 = executor.get_current_tasks()
    assert len(task_infos3) == 1  # Cancelled task is gone from the queue
    task_infos3[0].cancel()
    try:
        task_infos3[0].future.result()
    except:
        pass
    end_time = time.time()
    assert (end_time - start_time) < 9, "Cancelled task did not stop in time"


@pytest.mark.parametrize("is_caller_timeout", [False, True], ids=["task_timeout", "caller_timeout"])
def test_task_executor_timeout_cancels_cooperative_token_before_next_task(executor, is_caller_timeout: bool):
    """
    Tests that when a running task exceeds its own timeout or the one of the caller waiting for its result,
    its cooperative cancellation token is signaled so the worker unwinds before the next queued task starts.
    """
    from solidlsp.ls_process import RequestCancelledError, get_current_request_cancellation_token

    events: list[str] = []
    is_task1_running = threading.Event()

    def cooperative_slow_task():
        token = get_current_request_cancellation_token()
        assert token is not None
        events.append("task1_start")
        is_task1_running.set()
        try:
            if token.wait(timeout=5.0):
                raise RequestCancelledError("cancelled")
        except Exception:
            events.append("swallowed_exception")
        finally:
            events.append("task1_unwind")
        return "unreachable"

    def follow_up_task():
        events.append("task2_run")
        return "ok"

    # only one of the two timeouts applies, such that they do not compete
    task1 = executor.issue_task(cooperative_slow_task, name="coop_slow", timeout=None if is_caller_timeout else 0.5)
    task2 = executor.issue_task(follow_up_task, name="follow_up", timeout=5.0)

    if is_caller_timeout:
        # a task which is not yet running would be cancelled without being executed
        assert is_task1_running.wait(timeout=5.0)
        with pytest.raises(TimeoutError):
            task1.result(timeout=0.1)

    assert task2.result(timeout=10.0) == "ok"
    assert task1.future.cancelled()
    assert events == ["task1_start", "task1_unwind", "task2_run"]


def test_task_info_cancel_signals_cooperative_token(executor):
    """
    Tests that cancelling a running task via TaskInfo.cancel() signals its RequestCancellationToken.
    """
    from solidlsp.ls_process import get_current_request_cancellation_token

    started = time.monotonic()
    token_cancelled_at: list[float] = []

    def wait_for_token():
        token = get_current_request_cancellation_token()
        assert token is not None
        if token.wait(timeout=5.0):
            token_cancelled_at.append(time.monotonic() - started)

    task = executor.issue_task(wait_for_token, name="wait_token", timeout=5.0)
    time.sleep(0.15)
    infos = executor.get_current_tasks()
    assert len(infos) == 1
    infos[0].cancel()

    # Wait briefly for worker thread to observe the cancellation event
    deadline = time.monotonic() + 2.0
    while not token_cancelled_at and time.monotonic() < deadline:
        time.sleep(0.02)

    assert len(token_cancelled_at) == 1
    assert token_cancelled_at[0] < 1.5
    assert task.future.cancelled()
