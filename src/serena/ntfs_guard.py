# SPDX-License-Identifier: GPL-3.0-or-later
"""Retain NTFS filter oplocks between observations of MATLAB sources."""

import json
import os
import sys
import threading
from dataclasses import dataclass
from importlib import import_module
from typing import Any

if __name__ == "__main__":
    _dlls = os.add_dll_directory(sys.argv[2])
    sys.path.extend(sys.argv[3:])

win32file = import_module("win32file")
win32event = import_module("win32event")
win32con = import_module("win32con")
winerror = import_module("winerror")


@dataclass(slots=True)
class _Request:
    number: int
    handle: Any
    operation: Any


class _GuardPort:
    """One completion port per volume. All aliases of a stream share one request.

    A writable section can change bytes without a journal record. A filter oplock
    excludes existing writers and breaks before admitting a new one. Publish the
    affected identity before releasing the handle. The worker must never acquire
    the workspace poll lock, which can be held by a writer.
    """

    _FILTER_OPLOCK = 0x9005C
    _OPEN_REPARSE_POINT = 0x00200000
    _SHARE = win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE | win32con.FILE_SHARE_DELETE

    def __init__(self, event: str) -> None:
        self._signal = win32event.OpenEvent(win32event.EVENT_MODIFY_STATE, False, event)
        self._port = win32file.CreateIoCompletionPort(-1, None, 0, 1)
        self._lock = threading.Lock()
        self._active: dict[int, _Request] = {}
        self._pending: dict[int, _Request] = {}
        self._broken: set[int] = set()
        self._thread = threading.Thread(target=self._serve, name="NTFS source guards", daemon=True)
        self._thread.start()

    def arm(self, number: int, path: str) -> bool:
        """Cover this stream or require another observation on the next poll."""
        with self._lock:
            if number in self._active:
                return True

        # An editor's reader can briefly outlive the save. Retry a denied guard once.
        for _ in range(2):
            try:
                return self._arm(number, path)
            except win32file.error as exc:
                if exc.winerror != winerror.ERROR_OPLOCK_NOT_GRANTED:
                    break
        return False

    def _arm(self, number: int, path: str) -> bool:
        # request attribute access only and allow other applications to rename or replace the file
        handle = None
        try:
            handle = win32file.CreateFile(
                path, 0x80, self._SHARE, None, win32con.OPEN_EXISTING, win32con.FILE_FLAG_OVERLAPPED | self._OPEN_REPARSE_POINT, None
            )
            info = win32file.GetFileInformationByHandle(handle)
            if ((info[8] & 0xFFFFFFFF) << 32 | (info[9] & 0xFFFFFFFF)) != number or info[0] & win32con.FILE_ATTRIBUTE_REPARSE_POINT:
                return False

            # hold the OVERLAPPED until its completion packet has been consumed, including cancellations
            operation = win32file.OVERLAPPED()
            request = _Request(number, handle, operation)
            key = id(operation)
            win32file.CreateIoCompletionPort(handle, self._port, key, 0)
            with self._lock:
                try:
                    win32file.DeviceIoControl(handle, self._FILTER_OPLOCK, None, 0, operation)
                except win32file.error as exc:
                    if exc.winerror != winerror.ERROR_IO_PENDING:
                        raise
                self._pending[key] = request
                self._active[number] = request
                handle = None
                return operation.Internal == 259  # STATUS_PENDING
        finally:
            if handle is not None:
                handle.Close()

    def drain(self) -> set[int]:
        """Take breaks through the start of the current observation."""
        with self._lock:
            win32event.ResetEvent(self._signal)
            broken, self._broken = self._broken, set()
            return broken

    def release(self, number: int) -> None:
        """Stop covering a stream after its last name leaves the workspace."""
        with self._lock:
            request = self._active.pop(number, None)
        if request is not None:
            request.handle.Close()

    def _serve(self) -> None:
        stopping = False
        try:
            while not stopping or self._pending:
                _, _, key, _ = win32file.GetQueuedCompletionStatus(self._port, win32event.INFINITE)
                with self._lock:
                    if key == 0:
                        stopping = True
                        continue
                    request = self._pending.pop(key)
                    if self._active.get(request.number) is request:
                        self._broken.add(request.number)
                        win32event.SetEvent(self._signal)
                        del self._active[request.number]
                    else:
                        continue
                request.handle.Close()
        except BaseException:
            # A failed consumer must release every waiting writer. The project
            # watches the process handle and rechecks all its streams on exit.
            os._exit(1)

    def close(self) -> None:
        """Cancel outstanding requests and drain the port before freeing their storage."""
        with self._lock:
            active, self._active = self._active, {}
        for request in active.values():
            request.handle.Close()
        win32file.PostQueuedCompletionStatus(self._port, 0, 0, None)
        self._thread.join()
        self._port.Close()


def _main(event: str) -> None:
    port = _GuardPort(event)
    try:
        for line in sys.stdin.buffer:
            command = json.loads(line)
            if command is None:
                result = list(port.drain())
            else:
                additions, removals = command
                for number in removals:
                    port.release(number)
                result = [number for number, path in additions if not port.arm(number, path)]
            print(json.dumps(result), flush=True)
    finally:
        port.close()


if __name__ == "__main__":
    _main(sys.argv[1])
