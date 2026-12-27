"""
Tests of the start-up sequence which :class:`SolidLanguageServer` provides, using a minimal language server process.
"""

import json
import logging
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from solidlsp.ls import SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig, LanguageServerId
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.ls_process import ProcessLaunchInfo
from solidlsp.settings import SolidLSPSettings

_SERVER_SCRIPT = """
import json, sys

def send(message):
    body = json.dumps({"jsonrpc": "2.0", **message}).encode()
    sys.stdout.buffer.write(b"Content-Length: %d\\r\\n\\r\\n" % len(body) + body)
    sys.stdout.buffer.flush()

while True:
    length = 0
    while (line := sys.stdin.buffer.readline().strip()):
        if line.lower().startswith(b"content-length:"):
            length = int(line.split(b":")[1])
    if length == 0:
        break
    message = json.loads(sys.stdin.buffer.read(length))
    if message.get("method") == "initialize":
        send({"id": message["id"], "result": json.loads(sys.argv[1])})
    elif message.get("method") == "initialized":
        send({"method": "window/logMessage", "params": {"type": 3, "message": "project loaded"}})
        send({"method": "$/progress", "params": {"token": 1, "value": {"kind": "end"}}})
        send({"method": "textDocument/publishDiagnostics", "params": {"uri": "file:///a.py", "diagnostics": []}})
        send({"id": "r1", "method": "client/registerCapability", "params": {"registrations": []}})
    elif message.get("id") == "r1":
        registration_error = message.get("error")
        send({"id": "r2", "method": "window/workDoneProgress/create", "params": {"token": 2}})
    elif message.get("id") == "r2":
        token_creation_error = message.get("error")
        send({"id": "r3", "method": "workspace/workspaceFolders"})
    elif message.get("id") == "r3":
        send({"method": "test/replies", "params": {
            "registrationError": registration_error, "tokenCreationError": token_creation_error, "workspaceFolders": message.get("result")
        }})
    elif message.get("method") == "shutdown":
        send({"id": message["id"], "result": None})
    elif message.get("method") == "exit":
        break
"""


class _MinimalLanguageServer(SolidLanguageServer):
    """
    Requires definitions, expects references and is ready as soon as the server has processed the client's replies to its requests.
    """

    _REQUIRED_SERVER_CAPABILITIES = ("definitionProvider",)
    _EXPECTED_SERVER_CAPABILITIES = ("referencesProvider",)

    def __init__(self, project_path: Path, initialize_result: Any):
        script_path = project_path / "server.py"
        script_path.write_text(_SERVER_SCRIPT, encoding="utf-8")
        super().__init__(
            LanguageServerConfig(ls_id=LanguageServerId.PYTHON),
            str(project_path),
            ProcessLaunchInfo(cmd=[sys.executable, str(script_path), json.dumps(initialize_result)], cwd=str(project_path)),
            "python",
            SolidLSPSettings(solidlsp_dir=str(project_path / "solidlsp"), project_data_path=str(project_path / "data")),
        )
        self.set_request_timeout(30)
        self._replies_received = threading.Event()
        self.client_replies: dict | None = None

    def _create_base_initialize_params(self) -> dict:
        return {"capabilities": {}}

    def _prepare_launch(self) -> None:
        def handle_replies(params: dict) -> None:
            self.client_replies = params
            self._replies_received.set()

        self.server.on_notification("test/replies", handle_replies)

    def _complete_startup(self) -> None:
        assert self._replies_received.wait(timeout=30)


class _LogReadingLanguageServer(_MinimalLanguageServer):
    """
    Additionally processes the server's log messages
    """

    def __init__(self, project_path: Path, initialize_result: Any):
        super().__init__(project_path, initialize_result)
        self.server_log: list[str] = []

    def _prepare_launch(self) -> None:
        super()._prepare_launch()
        self.server.on_notification("window/logMessage", lambda params: self.server_log.append(params["message"]))


@pytest.fixture
def warnings() -> Iterator[list[str]]:
    messages: list[str] = []

    class Handler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            messages.append(record.getMessage())

    handler = Handler(logging.WARNING)
    logger = logging.getLogger("solidlsp")
    logger.addHandler(handler)
    yield messages
    logger.removeHandler(handler)


def test_start_returns_once_server_is_operational_and_handles_common_messages(tmp_path: Path, warnings: list[str]) -> None:
    ls = _MinimalLanguageServer(tmp_path, {"capabilities": {"definitionProvider": True, "referencesProvider": True}})

    with ls.start_server_context():
        assert ls.is_running()
        assert ls.client_replies == {
            "registrationError": None,
            "tokenCreationError": None,
            "workspaceFolders": [{"uri": tmp_path.as_uri(), "name": tmp_path.name}],
        }

    assert warnings == []


def test_server_specific_handler_replaces_default_handler(tmp_path: Path) -> None:
    ls = _LogReadingLanguageServer(tmp_path, {"capabilities": {"definitionProvider": True}})

    with ls.start_server_context():
        assert ls.server_log == ["project loaded"]


def test_missing_expected_capability_is_reported_but_does_not_prevent_start(tmp_path: Path, warnings: list[str]) -> None:
    ls = _MinimalLanguageServer(tmp_path, {"capabilities": {"definitionProvider": True}})

    with ls.start_server_context():
        assert ls.is_running()

    assert any("referencesProvider" in message for message in warnings)


@pytest.mark.parametrize(
    ("initialize_result", "expected_message"),
    [
        ({"capabilities": {"referencesProvider": True}}, "definitionProvider"),
        ({}, "invalid response"),
        (None, "invalid response"),
    ],
)
def test_unsuitable_server_is_rejected_and_stopped(tmp_path: Path, initialize_result: Any, expected_message: str) -> None:
    ls = _MinimalLanguageServer(tmp_path, initialize_result)

    with pytest.raises(SolidLSPException, match=expected_message):
        ls.start()

    assert not ls.is_running()
