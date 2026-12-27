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

from solidlsp.dependency_provider import LanguageServerDependencyProvider
from solidlsp.ls import SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig, LanguageServerId
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.settings import SolidLSPSettings
from solidlsp.workspace_configuration import WorkspaceConfiguration

_SERVER_SCRIPT = """
import json, sys

def send(message):
    body = json.dumps({"jsonrpc": "2.0", **message}).encode()
    sys.stdout.buffer.write(b"Content-Length: %d\\r\\n\\r\\n" % len(body) + body)
    sys.stdout.buffer.flush()

REQUESTS = {
    "client/registerCapability": {"registrations": []},
    "window/workDoneProgress/create": {"token": 2},
    "workspace/workspaceFolders": None,
    "workspace/configuration": {"items": [{"section": "python.analysis"}, {"section": "editor.tabSize"}, {}]},
    "workspace/applyEdit": {"edit": {"changes": {}}},
    "workspace/diagnostic/refresh": None,
    "workspace/semanticTokens/refresh": None,
}
replies = {}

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
        for method, params in REQUESTS.items():
            send({"id": method, "method": method, "params": params})
    elif message.get("id") in REQUESTS:
        replies[message["id"]] = message["error"] if "error" in message else message["result"]
        if len(replies) == len(REQUESTS):
            send({"method": "test/replies", "params": replies})
    elif message.get("method") == "shutdown":
        send({"id": message["id"], "result": None})
    elif message.get("method") == "exit":
        break
"""


class _FixedCommandProvider(LanguageServerDependencyProvider):
    def __init__(self, command: list[str]):
        super().__init__(SolidLSPSettings.CustomLSSettings({}), ls_resources_dir="")
        self._command = command

    def create_launch_command(self) -> list[str]:
        return self._command


class _MinimalLanguageServer(SolidLanguageServer):
    """
    Requires definitions, expects references and is ready as soon as the server has processed the client's replies to its requests.
    """

    _REQUIRED_SERVER_CAPABILITIES = ("definitionProvider",)
    _EXPECTED_SERVER_CAPABILITIES = ("referencesProvider",)

    def __init__(self, project_path: Path, initialize_result: Any):
        script_path = project_path / "server.py"
        script_path.write_text(_SERVER_SCRIPT, encoding="utf-8")
        self._command = [sys.executable, str(script_path), json.dumps(initialize_result)]
        super().__init__(
            LanguageServerConfig(ls_id=LanguageServerId.PYTHON),
            str(project_path),
            "python",
            SolidLSPSettings(solidlsp_dir=str(project_path / "solidlsp"), project_data_path=str(project_path / "data")),
        )
        self.set_request_timeout(30)
        self._replies_received = threading.Event()
        self.client_replies: dict | None = None

    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return _FixedCommandProvider(self._command)

    def _create_base_initialize_params(self) -> dict:
        return {"capabilities": {}}

    def _create_workspace_configuration(self) -> WorkspaceConfiguration:
        return WorkspaceConfiguration({"python": {"analysis": {"strict": True}}})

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
            "client/registerCapability": None,
            "window/workDoneProgress/create": None,
            "workspace/workspaceFolders": [{"uri": tmp_path.as_uri(), "name": tmp_path.name}],
            "workspace/configuration": [{"strict": True}, None, {"python": {"analysis": {"strict": True}}}],
            "workspace/applyEdit": {"applied": False},
            "workspace/diagnostic/refresh": None,
            "workspace/semanticTokens/refresh": None,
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
