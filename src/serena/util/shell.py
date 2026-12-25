# SPDX-License-Identifier: GPL-3.0-or-later

import os
import subprocess
import threading
from typing import IO

from pydantic import BaseModel

from solidlsp.ls_process import _CURRENT_REQUEST_CANCELLATION_TOKEN, RequestCancelledError
from solidlsp.util.subprocess_util import subprocess_kwargs, terminate_process_tree_with_kill_fallback


class ShellCommandResult(BaseModel):
    stdout: str
    return_code: int
    cwd: str
    stderr: str | None = None


def execute_shell_command(command: str, cwd: str | None = None, capture_stderr: bool = False) -> ShellCommandResult:
    """
    Execute a shell command and return the output, honoring active request cancellation tokens
    and terminating the child process tree if cancelled or interrupted.

    :param command: The command to execute.
    :param cwd: The working directory to execute the command in. If None, the current working directory will be used.
    :param capture_stderr: Whether to capture the stderr output.
    :return: The output of the command.
    """
    if cwd is None:
        cwd = os.getcwd()

    process = subprocess.Popen(
        command,
        shell=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE if capture_stderr else None,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=cwd,
        start_new_session=(os.name != "nt"),
        **subprocess_kwargs(),
    )

    stdout_chunks: list[str] = []
    stderr_chunks: list[str] = []

    def _drain(stream: IO[str], bucket: list[str]) -> None:
        try:
            while True:
                chunk = stream.read(4096)
                if not chunk:
                    break
                bucket.append(chunk)
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass

    t_out = threading.Thread(target=_drain, args=(process.stdout, stdout_chunks), daemon=True) if process.stdout else None
    t_err = threading.Thread(target=_drain, args=(process.stderr, stderr_chunks), daemon=True) if process.stderr else None
    if t_out is not None:
        t_out.start()
    if t_err is not None:
        t_err.start()

    cancel_token = _CURRENT_REQUEST_CANCELLATION_TOKEN.get()
    pgid = process.pid if os.name != "nt" else None
    try:
        while True:
            if cancel_token is not None and cancel_token.is_cancelled:
                terminate_process_tree_with_kill_fallback(
                    process, terminate_timeout=1.0, process_name="ShellCommand", process_group_id=pgid
                )
                raise RequestCancelledError("Shell command was cancelled")
            try:
                process.wait(timeout=0.1)
                break
            except subprocess.TimeoutExpired:
                continue
    except BaseException:
        if process.poll() is None:
            terminate_process_tree_with_kill_fallback(process, terminate_timeout=1.0, process_name="ShellCommand", process_group_id=pgid)
        raise

    if t_out is not None:
        t_out.join(timeout=2.0)
    if t_err is not None:
        t_err.join(timeout=2.0)
    stdout = "".join(stdout_chunks)
    stderr = "".join(stderr_chunks) if capture_stderr else None
    return ShellCommandResult(stdout=stdout, stderr=stderr, return_code=process.returncode, cwd=cwd)


def subprocess_check_output(
    args: list[str], encoding: str = "utf-8", strip: bool = True, timeout: float | None = None, cwd: str | None = None
) -> str:
    output = subprocess.check_output(
        args, stdin=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=timeout, env=os.environ.copy(), cwd=cwd, **subprocess_kwargs()
    ).decode(encoding)
    if strip:
        output = output.strip()
    return output
