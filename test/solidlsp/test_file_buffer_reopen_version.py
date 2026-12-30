"""A full-document ``textDocument/didChange`` sent when an already-open file is re-opened
after changing on disk must carry a new document version, as the range-based didChange
notifications for edits do; reusing the number breaks everything a server keys on it.
"""

import os
from unittest.mock import MagicMock

import pytest

from solidlsp.ls import LSPFileBuffer


def _buffer(tmp_path, notify: MagicMock) -> LSPFileBuffer:
    path = tmp_path / "main.py"
    path.write_text("x = 1\n", encoding="utf-8")
    language_server = MagicMock()
    language_server.server.notify = notify
    return LSPFileBuffer(
        abs_path=path,
        uri=path.as_uri(),
        encoding="utf-8",
        version=0,
        language_id="python",
        ref_count=1,
        language_server=language_server,
    )


@pytest.mark.parametrize("replacement", [False, True])
def test_reopen_after_disk_change_bumps_version(tmp_path, replacement: bool) -> None:
    notify = MagicMock()
    buffer = _buffer(tmp_path, notify)
    opened = notify.did_open_text_document.call_args.args[0]["textDocument"]
    assert opened["version"] == 0

    # give successive writes distinct timestamps even on a coarse filesystem clock
    initial = buffer.abs_path.stat()
    if replacement:
        other = tmp_path / "replacement.py"
        other.write_text("x = 2\n", encoding="utf-8")
        os.utime(other, ns=(initial.st_atime_ns, initial.st_mtime_ns))
        other.replace(buffer.abs_path)
    else:
        buffer.abs_path.write_text("x = 2\n", encoding="utf-8")
        os.utime(buffer.abs_path, (initial.st_atime, initial.st_mtime + 10))
    buffer.ensure_open_in_ls()

    notify.did_change_text_document.assert_called_once()
    changed = notify.did_change_text_document.call_args.args[0]
    assert changed["textDocument"]["version"] == 1
    assert changed["contentChanges"] == [{"text": "x = 2\n"}]
    assert buffer.version == 1

    buffer.abs_path.write_text("x = 3\n", encoding="utf-8")
    os.utime(buffer.abs_path, (initial.st_atime, initial.st_mtime + 20))
    buffer.ensure_open_in_ls()
    assert notify.did_change_text_document.call_args.args[0]["textDocument"]["version"] == 2


def test_reopen_without_disk_change_sends_nothing(tmp_path) -> None:
    notify = MagicMock()
    buffer = _buffer(tmp_path, notify)

    buffer.ensure_open_in_ls()

    notify.did_change_text_document.assert_not_called()
    assert buffer.version == 0
