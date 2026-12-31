# SPDX-License-Identifier: GPL-3.0-or-later
"""Read the existing NTFS change journal as an ordinary user."""

import json
import logging
import os
import struct
import subprocess
import sys
from collections.abc import Set
from contextlib import closing
from dataclasses import dataclass, field
from importlib import import_module
from pathlib import Path
from uuid import uuid4

# The PyWin32 extension modules are present only on Windows.
win32api = import_module("win32api")
win32con = import_module("win32con")
win32event = import_module("win32event")
win32file = import_module("win32file")
winerror = import_module("winerror")


class NtfsSourceGuards:
    """Maintain stream coverage in an isolated completion worker.

    The editor must be able to finish a save while Serena holds the GIL.
    The event and process handle let an unchanged poll run entirely locally.
    Commands run under the project's poll lock. Closing stdin also releases
    guards when the parent exits unexpectedly.
    """

    def __init__(self) -> None:
        name = rf"Local\SerenaSources-{os.getpid()}-{uuid4()}"
        self._signal = win32event.CreateEvent(None, True, False, name)
        self._covered: set[int] = set()
        self._retired: set[int] = set()
        self._worker: subprocess.Popen[bytes] | None = None
        try:
            # isolate the worker from project imports and avoid loading unrelated site startup hooks
            extensions = Path(str(win32file.__file__)).parent
            modules = Path(str(win32con.__file__)).parent
            dlls = Path(str(import_module("pywintypes").__file__)).parent
            self._worker = subprocess.Popen(
                [
                    sys.executable,
                    "-I",
                    "-S",
                    str(Path(__file__).with_name("ntfs_guard.py")),
                    name,
                    str(dlls),
                    str(extensions),
                    str(modules),
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except OSError:
            logging.getLogger(__name__).warning("Cannot start NTFS source guards. Rechecking MATLAB files.", exc_info=True)

    def _send(self, command: object) -> set[int] | None:
        worker = self._worker
        if worker is None:
            return None
        assert worker.stdin is not None and worker.stdout is not None
        try:
            worker.stdin.write(json.dumps(command).encode("ascii") + b"\n")
            worker.stdin.flush()
            if reply := worker.stdout.readline():
                return set(json.loads(reply))
        except OSError:
            pass
        self._stop()
        return None

    def unchanged(self) -> bool:
        return (
            self._worker is not None
            and self._worker.poll() is None
            and win32event.WaitForSingleObject(self._signal, 0) == win32event.WAIT_TIMEOUT
        )

    def drain(self) -> set[int]:
        """Consume breaks, treating worker exit as lost coverage for every guarded file."""
        if self.unchanged():
            return set()
        broken = self._send(None)
        if broken is None:
            broken, self._covered = self._covered, set()
        else:
            self._covered.difference_update(broken)
        return broken

    def retire(self, number: int) -> None:
        """Defer release until reconciliation can distinguish removal from a refresh."""
        self._retired.add(number)

    def reset(self) -> None:
        self._retired.update(self._covered)

    def reconcile(self, sources: dict[int, Path]) -> set[int]:
        """Install new guards in one batch. Return identities that still need observation."""
        self._retired.difference_update(sources)
        removed = self._retired & self._covered
        self._retired.clear()
        added = [(n, str(p)) for n, p in sources.items() if n not in self._covered]
        if not removed and not added:
            return set()
        self._covered.difference_update(removed)
        failed = self._send((added, list(removed)))
        if failed is None:
            return set(sources)
        self._covered.update(n for n, _ in added if n not in failed)
        return failed

    def _stop(self) -> None:
        worker, self._worker = self._worker, None
        if worker is not None:
            assert worker.stdin is not None and worker.stdout is not None
            try:
                worker.stdin.close()
            except OSError:
                pass
            worker.stdout.close()
            worker.wait()

    def close(self) -> None:
        self._stop()
        self._signal.Close()


@dataclass
class VolumeChanges:
    """File references on a single volume, restricted to the workspace."""

    files: set[int] = field(default_factory=set)
    directories: set[int] = field(default_factory=set)
    creations: dict[int, tuple[int, bool]] = field(default_factory=dict)
    """first new ID and close status for a parent with exactly one creation"""
    writes: dict[int, int] = field(default_factory=dict)
    records: int = 0
    distance: int = 0
    recovery: str | None = None
    continued: bool = False
    """whether the journal was already unavailable at the previous read"""


class NtfsJournal:
    """One read-only cursor per local volume. Never retain paths from the journal."""

    _QUERY = 0x900F4  # FSCTL_QUERY_USN_JOURNAL
    _READ = 0x903AB  # FSCTL_READ_UNPRIVILEGED_USN_JOURNAL
    _FILTER_OPLOCK = 0x9005C  # FSCTL_REQUEST_FILTER_OPLOCK
    _SHARE = win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE | win32con.FILE_SHARE_DELETE
    _HEADER = struct.Struct("<Qqqq")
    _REQUEST = struct.Struct("<qIIQQQHH4x")
    _RECORD = struct.Struct("<IHHQQqqI")
    _NEXT = struct.Struct("<q")
    _NAMESPACE = 0x100 | 0x200 | 0x1000 | 0x2000 | 0x10000 | 0x100000  # create, delete, rename, hard link, reparse
    _BUFFER_SIZE = 65536
    _MAX_INTERVAL = 32 << 20

    def __init__(self, mount: str) -> None:
        self._unclosed_writes: set[int] = set()
        self._unavailable = False
        self._handle = win32file.CreateFile(mount, 0, self._SHARE, None, win32con.OPEN_EXISTING, win32con.FILE_FLAG_BACKUP_SEMANTICS, None)
        try:
            self._journal_id, _, self._position, _ = self._query()
        except BaseException:
            self.close()
            raise

    @staticmethod
    def volume_key(path: Path, device: int) -> tuple[str, int]:
        """Keep network shares separate from local drives with the same volume serial."""
        return path.drive.casefold(), device

    @classmethod
    def open(cls, path: Path) -> "NtfsJournal | None":
        """Return a cursor only on local NTFS with an accessible journal."""
        try:
            if str(path).startswith("\\\\"):
                return None
            mount = win32file.GetVolumePathName(str(path))
            if win32file.GetDriveType(mount) != win32file.DRIVE_FIXED or win32api.GetVolumeInformation(mount)[-1] != "NTFS":
                return None
            return cls(win32file.GetVolumeNameForVolumeMountPoint(mount))
        except win32file.error:
            return None

    @classmethod
    def is_unshared(cls, path: Path) -> bool:
        """Check for an earlier outstanding writer, including a reader delaying the final close.

        NTFS grants a filter oplock only when there are no other opens on the stream.
        Request attribute access with all sharing modes and immediately cancel the request.
        See https://learn.microsoft.com/windows-hardware/drivers/ifs/granting-oplocks.
        """
        return cls._unshared_stream(str(path), check_named=True)

    @classmethod
    def _unshared_stream(cls, name: str, *, check_named: bool = False) -> bool:
        try:
            handle = win32file.CreateFile(name, 0x80, cls._SHARE, None, win32con.OPEN_EXISTING, win32con.FILE_FLAG_OVERLAPPED, None)
            with closing(handle):
                # Oplocks apply to one stream. NTFS coalesces USN reasons across the entire file.
                if check_named:
                    for stream in win32file.GetFileInformationByHandleEx(handle, win32file.FileStreamInfo):
                        suffix = stream["StreamName"]
                        if suffix != "::$DATA" and not cls._unshared_stream(name + suffix):
                            return False
                overlapped = win32file.OVERLAPPED()
                overlapped.hEvent = win32event.CreateEvent(None, True, False, None)
                try:
                    win32file.DeviceIoControl(handle, cls._FILTER_OPLOCK, None, 0, overlapped)
                except win32file.error as exc:
                    if exc.winerror != winerror.ERROR_IO_PENDING:
                        return False
                # keep the OVERLAPPED alive until the cancellation or a concurrent break completes
                win32file.CancelIo(handle)
                try:
                    win32file.GetOverlappedResult(handle, overlapped, True)
                except win32file.error as exc:
                    return exc.winerror == winerror.ERROR_OPERATION_ABORTED
                return False
        except win32file.error:
            return False

    def _query(self) -> tuple[int, int, int, int]:
        return self._HEADER.unpack_from(win32file.DeviceIoControl(self._handle, self._QUERY, None, 128))

    @classmethod
    def children(cls, folder: Path) -> dict[str, tuple[int, int]]:
        """Recover omitted names in one directory, including same-name replacements."""
        names: dict[str, tuple[int, int]] = {}
        try:
            handle = win32file.CreateFile(
                str(folder), 1, cls._SHARE, None, win32con.OPEN_EXISTING, win32con.FILE_FLAG_BACKUP_SEMANTICS, None
            )
            with closing(handle):
                while entries := win32file.GetFileInformationByHandleEx(handle, win32file.FileIdBothDirectoryInfo):
                    for entry in entries:
                        if entry["FileName"] not in (".", ".."):
                            names[entry["FileName"]] = (entry["FileId"] & 0xFFFFFFFFFFFFFFFF, entry["FileAttributes"])
        except win32file.error as exc:
            raise OSError(str(exc)) from exc
        return names

    @classmethod
    def contents(cls, path: Path, limit: int) -> bytes | None:
        """Read a file without preventing others from writing, renaming or deleting it.

        :param path: the file
        :param limit: the maximum size in bytes
        :return: the contents or None if the file is larger
        """
        try:
            handle = win32file.CreateFile(str(path), win32con.GENERIC_READ, cls._SHARE, None, win32con.OPEN_EXISTING, 0, None)
            with closing(handle):
                size = win32file.GetFileSize(handle)
                return None if size > limit else win32file.ReadFile(handle, size + 1)[1]
        except win32file.error as exc:
            raise OSError(str(exc)) from exc

    def boundary(self) -> int:
        """Sample a position for an explicit edit without consuming any other records."""
        try:
            journal_id, _, end, _ = self._query()
            return end if journal_id == self._journal_id else 0
        except win32file.error:
            return 0

    def expect_summary(self, number: int) -> None:
        """Treat the next close record of an open file as the summary of a write that is already known.

        A stream open before discovery can hide all records except this summary.
        """
        self._unclosed_writes.add(number)

    def read(self, tracked: Set[int], *, after_edit: bool = False) -> VolumeChanges:
        """Consume a bounded interval. A gap requires rebuilding the covered trees.

        :param after_edit: retain write positions to distinguish acknowledged edits from subsequent saves
        """
        changes = VolumeChanges()
        self._unclosed_writes = {number for number in self._unclosed_writes if number in tracked}
        try:
            journal_id, first, end, valid = self._query()
            start = self._position
            changes.distance = end - start
            # a rescan loses the order of writes across an edit boundary
            limit = self._MAX_INTERVAL
            if not after_edit:
                limit = min(limit, max(self._BUFFER_SIZE, len(tracked) * 24 * 1024))
            if journal_id != self._journal_id or not max(first, valid) <= start <= end:
                changes.recovery = "journal discontinuity"
            elif changes.distance > limit:
                changes.recovery = "journal backlog"
            else:
                while start < end:
                    request = self._REQUEST.pack(start, 0xFFFFFFFF, 0, 0, 0, journal_id, 2, 2)
                    data = win32file.DeviceIoControl(self._handle, self._READ, request, self._BUFFER_SIZE)
                    (next_position,) = self._NEXT.unpack_from(data)
                    if next_position <= start or not self._collect(data, end, tracked, changes):
                        changes.recovery = "incomplete journal interval"
                        break
                    start = next_position
            self._position = end
            self._journal_id = journal_id
        except (win32file.error, struct.error):
            changes.recovery = "journal unavailable"
            changes.continued, self._unavailable = self._unavailable, True
        else:
            self._unavailable = False
        if changes.recovery:
            self._unclosed_writes.clear()
        return changes

    def _collect(self, data: bytes, end: int, tracked: Set[int], changes: VolumeChanges) -> bool:
        # parse only V2 fixed fields, never decode or save names from the volume
        offset = self._NEXT.size
        while offset < len(data):
            length, version, _, file_id, parent, usn, _, reason = self._RECORD.unpack_from(data, offset)
            if version != 2 or length < 60 or offset + length > len(data):
                return False
            if usn >= end:
                break
            changes.records += 1
            if file_id in tracked:
                changes.files.add(file_id)
                # A close summary is evidence of a write unless we already read that write.
                closed = bool(reason & 0x80000000)
                if reason & 7 and (not closed or file_id not in self._unclosed_writes):
                    changes.writes[file_id] = usn
                    self._unclosed_writes.add(file_id)
                if closed:
                    self._unclosed_writes.discard(file_id)
            if parent in tracked and reason & self._NAMESPACE:
                # Only an isolated creation can be reconciled from a caller's path hint.
                if reason & self._NAMESPACE == 0x100 and file_id not in tracked:
                    previous = changes.creations.get(parent)
                    if parent not in changes.directories or (previous and previous[0] == file_id):
                        changes.creations[parent] = file_id, bool(reason & 0x80000000)
                    else:
                        changes.creations.pop(parent, None)
                else:
                    changes.creations.pop(parent, None)
                changes.directories.add(parent)
            offset += length
        return True

    def close(self) -> None:
        self._handle.Close()
