# SPDX-License-Identifier: GPL-3.0-or-later

import concurrent.futures
import contextvars
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass, field
from threading import Thread
from typing import Generic, TypeVar

from sensai.util import logging
from sensai.util.logging import LogTime
from sensai.util.string import ToStringMixin

from solidlsp.ls_process import RequestCancellationToken, RequestCancelledError, request_cancellation_scope

log = logging.getLogger(__name__)
T = TypeVar("T")


class TaskExecutor:
    def __init__(self, name: str, task_completion_callback: Callable[[], None] | None = None):
        """
        :param name: the name of the task executor, used for logging purposes
        :param task_completion_callback: an optional callback function that will be called after each task completion
            (regardless of success, failure, or cancellation)
        """
        self._task_executor_lock = threading.Lock()
        self._task_executor_queue: list[TaskExecutor.Task] = []
        self._task_executor_thread = Thread(target=self._process_task_queue, name=name, daemon=True)
        self._task_executor_thread.start()
        self._task_executor_task_index = 1
        self._task_executor_current_task: TaskExecutor.Task | None = None
        self._task_executor_last_executed_task_info: TaskExecutor.TaskInfo | None = None
        self._task_completion_callback = task_completion_callback

    class Task(ToStringMixin, Generic[T]):
        def __init__(self, function: Callable[[], T], name: str, logged: bool = True, timeout: float | None = None):
            """
            :param function: the function representing the task to execute
            :param name: the name of the task
            :param logged: whether to log management of the task; if False, only errors will be logged
            :param timeout: the maximum time to wait for task completion in seconds, or None to wait indefinitely
            """
            self.name = name
            self.future: concurrent.futures.Future = concurrent.futures.Future()
            self.logged = logged
            self.timeout = timeout
            self._function = function
            self._context = contextvars.copy_context()
            self._cancel_token = RequestCancellationToken()
            self._thread: Thread | None = None

        def _tostring_includes(self) -> list[str]:
            return ["name"]

        def start(self) -> None:
            """
            Executes the task in a separate thread, setting the result or exception on the future.
            """
            if self.future.done():
                if self.logged:
                    log.info(f"Task {self.name} was already completed/cancelled; skipping execution")
                return

            def run_task() -> None:
                try:
                    if self.future.done():
                        if self.logged:
                            log.info(f"Task {self.name} was already completed/cancelled; skipping execution")
                        return

                    def _run_in_context() -> T:
                        with request_cancellation_scope(self._cancel_token):
                            with LogTime(self.name, logger=log, enabled=self.logged):
                                return self._function()

                    result = self._context.run(_run_in_context)
                    if not self.future.done():
                        self.future.set_result(result)
                except RequestCancelledError:
                    if not self.future.done():
                        self.future.cancel()
                    if self.logged:
                        log.info(f"Task {self.name} unwound cleanly after cancellation")
                except BaseException as e:
                    if not self.future.done():
                        log.error(f"Error during execution of {self.name}: {e}", exc_info=e)
                        self.future.set_exception(e)

            thread = Thread(target=run_task, name=self.name, daemon=True)
            self._thread = thread
            thread.start()

        def is_done(self) -> bool:
            """
            :return: whether the task has completed (either successfully, with failure, or via cancellation)
            """
            return self.future.done()

        def result(self, timeout: float | None = None, cancel_on_timeout: bool = True) -> T:
            """
            Blocks until the task is done or the timeout is reached, and returns the result.
            If an exception occurred during task execution, it is raised here.
            If the timeout is reached, a TimeoutError is raised.
            If the task is cancelled, a CancelledError is raised.

            :param timeout: the maximum time to wait in seconds; if None, wait indefinitely
            :param cancel_on_timeout: whether to cancel the task if the timeout is reached.
                If the task has not yet started, cancellation prevents its execution entirely;
                if it is already running, the underlying thread continues to run, but its result
                is discarded and any waiter will receive a CancelledError.
            :return: the result of the task
            """
            try:
                return self.future.result(timeout=timeout)
            except concurrent.futures.TimeoutError:
                if cancel_on_timeout:
                    self.cancel()
                raise

        def cancel(self) -> None:
            """
            Cancels the task. If it has not yet started, it will not be executed.
            If it has already started, its future is marked cancelled and its cancellation token
            is signaled so any in-flight language server requests abort cooperatively.
            """
            self.future.cancel()
            self._cancel_token.cancel()

        def wait_until_done(self) -> bool:
            """
            Waits until the task is done or its timeout is reached.
            The task is done if it either completed successfully, failed with an exception, or was cancelled.

            :return: True if the task is done (successfully, with failure, or via cancellation), False if the timeout was reached
            """
            try:
                self.future.result(timeout=self.timeout)
            except concurrent.futures.TimeoutError:
                return False
            except:
                pass
            return True

    def _process_task_queue(self) -> None:
        while True:
            # obtain task from the queue
            task: TaskExecutor.Task | None = None
            with self._task_executor_lock:
                if len(self._task_executor_queue) > 0:
                    task = self._task_executor_queue.pop(0)
            if task is None:
                time.sleep(0.1)
                continue

            # start task execution asynchronously
            with self._task_executor_lock:
                self._task_executor_current_task = task
            if task.logged:
                log.info("Starting execution of %s", task.name)
            task.start()

            # wait for task completion
            is_done = task.wait_until_done()
            was_timed_out = not is_done
            if was_timed_out:
                log.warning("Task %s did not complete within the timeout of %s seconds; continuing ...", task.name, task.timeout)
                task.cancel()
            elif task.future.cancelled():
                task._cancel_token.cancel()

            with self._task_executor_lock:
                self._task_executor_current_task = None
                if task.logged:
                    self._task_executor_last_executed_task_info = self.TaskInfo.from_task(task, is_running=False)

            if (
                (was_timed_out or task.future.cancelled() or task._cancel_token.is_cancelled)
                and task._thread is not None
                and task._thread.is_alive()
            ):
                task._thread.join(timeout=1.0)

            # call the task completion callback if provided
            if self._task_completion_callback is not None:
                try:
                    self._task_completion_callback()
                except Exception as e:
                    log.error(f"Error in task completion callback after executing {task.name}: {e}", exc_info=e)

    @dataclass
    class TaskInfo:
        name: str
        is_running: bool
        future: Future
        """
        future for accessing the task's result
        """
        task_id: int
        """
        unique identifier of the task
        """
        logged: bool
        _cancel_fn: Callable[[], None] | None = field(default=None, repr=False, compare=False)

        def finished_successfully(self) -> bool:
            return self.future.done() and not self.future.cancelled() and self.future.exception() is None

        @staticmethod
        def from_task(task: "TaskExecutor.Task", is_running: bool) -> "TaskExecutor.TaskInfo":
            return TaskExecutor.TaskInfo(
                name=task.name,
                is_running=is_running,
                future=task.future,
                task_id=id(task),
                logged=task.logged,
                _cancel_fn=task.cancel,
            )

        def cancel(self) -> None:
            if self._cancel_fn is not None:
                self._cancel_fn()
            else:
                self.future.cancel()

    def get_current_tasks(self) -> list[TaskInfo]:
        """
        Gets the list of tasks currently running or queued for execution.
        The function returns a list of thread-safe TaskInfo objects (specifically created for the caller).

        :return: the list of tasks in the execution order (running task first)
        """
        tasks = []
        with self._task_executor_lock:
            if self._task_executor_current_task is not None:
                tasks.append(self.TaskInfo.from_task(self._task_executor_current_task, True))
            for task in self._task_executor_queue:
                if not task.is_done():
                    tasks.append(self.TaskInfo.from_task(task, False))
        return tasks

    def issue_task(self, task: Callable[[], T], name: str | None = None, logged: bool = True, timeout: float | None = None) -> Task[T]:
        """
        Issue a task to the executor for asynchronous execution.
        It is ensured that tasks are executed in the order they are issued, one after another.

        :param task: the task to execute
        :param name: the name of the task for logging purposes; if None, use the task function's name
        :param logged: whether to log management of the task; if False, only errors will be logged
        :param timeout: the maximum time to wait for task completion in seconds, or None to wait indefinitely
        :return: the task object, through which the task's future result can be accessed
        """
        with self._task_executor_lock:
            if logged:
                task_prefix_name = f"Task-{self._task_executor_task_index}"
                self._task_executor_task_index += 1
            else:
                task_prefix_name = "BackgroundTask"
            task_name = f"{task_prefix_name}:{name or getattr(task, '__name__', 'task')}"
            if logged:
                log.info(f"Scheduling {task_name}")
            task_obj = self.Task(function=task, name=task_name, logged=logged, timeout=timeout)
            self._task_executor_queue.append(task_obj)
            return task_obj

    def execute_task(self, task: Callable[[], T], name: str | None = None, logged: bool = True, timeout: float | None = None) -> T:
        """
        Executes the given task synchronously via the agent's task executor.
        This is useful for tasks that need to be executed immediately and whose results are needed right away.

        :param task: the task to execute
        :param name: the name of the task for logging purposes; if None, use the task function's name
        :param logged: whether to log management of the task; if False, only errors will be logged
        :param timeout: the maximum time to wait for task completion in seconds, or None to wait indefinitely
        :return: the result of the task execution
        """
        task_obj = self.issue_task(task, name=name, logged=logged, timeout=timeout)
        return task_obj.result(timeout=timeout)

    def get_last_executed_task(self) -> TaskInfo | None:
        """
        Gets information about the last executed task.

        :return: TaskInfo of the last executed task, or None if no task has been executed yet.
        """
        with self._task_executor_lock:
            return self._task_executor_last_executed_task_info
