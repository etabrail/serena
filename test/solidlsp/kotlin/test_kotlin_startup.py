"""Regression tests for Kotlin LSP startup readiness handling."""

import logging
import threading
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

import pytest

from solidlsp.language_servers.kotlin_language_server import KotlinLanguageServer
from solidlsp.ls_config import LanguageServerConfig, LanguageServerId
from solidlsp.settings import SolidLSPSettings
from test.solidlsp.util.fake_server import FakeLanguageServerInterface

pytestmark = pytest.mark.kotlin

_REQUIRED_CAPABILITIES = {
    "textDocumentSync": 1,
    "hoverProvider": True,
    "completionProvider": {},
    "signatureHelpProvider": {},
    "definitionProvider": True,
    "referencesProvider": True,
    "documentSymbolProvider": True,
    "workspaceSymbolProvider": True,
    "semanticTokensProvider": {},
}


def _make_server(
    tmp_path: Path, server_name: str | None = None, on_initialized: Callable[[FakeLanguageServerInterface], None] = lambda server: None
) -> KotlinLanguageServer:
    """
    :param tmp_path: the directory to use for the project and all other data
    :param server_name: the name under which the server identifies itself, if any
    :param on_initialized: the server's behaviour upon being initialized
    :return: a Kotlin language server without a process
    """
    settings = SolidLSPSettings(
        solidlsp_dir=str(tmp_path / "global"),
        project_data_path=str(tmp_path / "project"),
        ls_specific_settings={LanguageServerId.KOTLIN: {}},
    )
    initialize_result: dict = {"capabilities": _REQUIRED_CAPABILITIES}
    if server_name is not None:
        initialize_result["serverInfo"] = {"name": server_name}
    interface = FakeLanguageServerInterface(initialize_result, on_initialized)
    with patch.object(KotlinLanguageServer, "_create_language_server_interface", return_value=interface):
        return KotlinLanguageServer(LanguageServerConfig(ls_id=LanguageServerId.KOTLIN), str(tmp_path), settings)


_INTELLIJ_SERVER_NAME = "IntelliJ Language Server by JetBrains"


def test_start_of_intellij_based_server_ends_with_ready_notification(tmp_path: Path) -> None:
    is_ready = threading.Event()

    def import_workspace(server: FakeLanguageServerInterface) -> None:
        def become_ready() -> None:
            is_ready.set()
            server.emit("intellij/ready-for-test", None)

        threading.Timer(0.2, become_ready).start()

    _make_server(tmp_path, _INTELLIJ_SERVER_NAME, import_workspace).start()

    assert is_ready.is_set()


def test_start_of_legacy_server_ends_with_reported_indexing(tmp_path: Path) -> None:
    is_indexed = threading.Event()

    def index(server: FakeLanguageServerInterface) -> None:
        server.create_token("indexing")

        def end_indexing() -> None:
            is_indexed.set()
            server.end_work("indexing")

        threading.Timer(0.1, lambda: server.begin_work("indexing", "Indexing")).start()
        threading.Timer(0.3, end_indexing).start()

    _make_server(tmp_path, on_initialized=index).start()

    assert is_indexed.is_set()


def test_missing_ready_notification_warns_and_continues(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    server = _make_server(tmp_path, _INTELLIJ_SERVER_NAME, on_initialized=lambda interface: interface.stop())

    with caplog.at_level(logging.WARNING):
        server.start()

    assert "Kotlin LSP did not signal indexing completion" in caplog.text


def test_storage_path_is_no_longer_hardcoded_none(tmp_path: Path) -> None:
    """A hardcoded None here means every instance shares the LSP's own default index
    location; two concurrent instances on the same project then contend for it and the
    second fails to index (oraios/serena#1966).
    """
    server = _make_server(tmp_path)

    storage_path = server._create_base_initialize_params()["initializationOptions"]["storagePath"]

    assert storage_path == str(tmp_path / "project" / "cache" / "kotlin")
