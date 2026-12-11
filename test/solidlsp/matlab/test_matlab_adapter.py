import os
import threading
from contextlib import contextmanager
from unittest.mock import Mock

import pytest

from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.lsp_protocol_handler.lsp_types import ErrorCodes
from solidlsp.lsp_protocol_handler.server import LSPError
from solidlsp.settings import SolidLSPSettings


def test_vscode_extension_discovery_selects_newest_valid_version(monkeypatch, tmp_path) -> None:
    home = tmp_path / "home"
    extensions_dir = home / ".vscode" / "extensions"
    extension_names = [
        "mathworks.language-matlab-1.3.9",
        "mathworks.language-matlab-1.3.16",
        "mathworks.language-matlab-1.3.10",
        "mathworks.language-matlab-1.10.0-alpha",
    ]
    for name in extension_names:
        (extensions_dir / name).mkdir(parents=True)
    (extensions_dir / "mathworks.language-matlab-2.0.0").write_text("not an extension directory")

    monkeypatch.delenv("MATLAB_EXTENSION_PATH", raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(
        "solidlsp.language_servers.matlab_language_server.os.listdir",
        lambda path: [
            "mathworks.language-matlab-2.0.0",
            "mathworks.language-matlab-1.3.9",
            "mathworks.language-matlab-1.10.0-alpha",
            "mathworks.language-matlab-1.3.16",
            "mathworks.language-matlab-1.3.10",
        ],
    )
    provider = MatlabLanguageServer.DependencyProvider(SolidLSPSettings.CustomLSSettings({}), str(tmp_path / "ls-resources"))

    assert os.path.normpath(provider._find_matlab_extension()) == os.path.normpath(str(extensions_dir / "mathworks.language-matlab-1.3.16"))


def test_workspace_folders_request_returns_indexed_and_additional_roots(tmp_path) -> None:
    root = tmp_path / "repo"
    src = root / "matlab" / "src"
    config = root / "matlab" / "config"
    config.mkdir(parents=True)
    src.mkdir(parents=True)

    server = Mock()
    server.send.initialize.return_value = {"capabilities": {"textDocumentSync": 2}}
    request_handlers = {}
    server.on_request.side_effect = lambda method, handler: request_handlers.__setitem__(method, handler)

    language_server = object.__new__(MatlabLanguageServer)
    language_server.repository_root_path = str(root)
    language_server._abs_workspace_folders_all = [str(root), str(src), str(config)]
    language_server._matlab_path = "matlab"
    language_server.server = server
    language_server.server_ready = threading.Event()
    language_server.server_ready.set()
    language_server.initialize_searcher_command_available = threading.Event()
    language_server._create_initialize_params = Mock(return_value={})

    language_server._start_server()

    assert request_handlers["workspace/workspaceFolders"]({}) == [
        {"uri": root.as_uri(), "name": root.name},
        {"uri": src.as_uri(), "name": src.name},
        {"uri": config.as_uri(), "name": config.name},
    ]


def test_matlab_uses_published_diagnostics_without_pull_request() -> None:
    language_server = object.__new__(MatlabLanguageServer)

    assert not language_server._supports_pull_diagnostics()
    assert not language_server._is_pull_diagnostics_authoritative()
    assert not language_server.supports_reference_diagnostics()


def test_matlab_client_capabilities_declare_pull_diagnostics() -> None:
    language_server = object.__new__(MatlabLanguageServer)

    initialize_params = language_server._create_base_initialize_params()
    diagnostic_cap = initialize_params["capabilities"]["textDocument"]["diagnostic"]

    assert diagnostic_cap == {"dynamicRegistration": False, "relatedDocumentSupport": False}


@pytest.mark.parametrize(
    ("server_capabilities", "expected_pull"),
    [
        ({"textDocumentSync": 2, "diagnosticProvider": {"interFileDependencies": False, "workspaceDiagnostics": False}}, True),
        ({"textDocumentSync": 2}, False),
    ],
)
def test_matlab_negotiates_pull_diagnostics_capability(tmp_path, server_capabilities: dict, expected_pull: bool) -> None:
    root = tmp_path / "repo"
    root.mkdir()

    server = Mock()
    server.send.initialize.return_value = {"capabilities": server_capabilities}

    language_server = object.__new__(MatlabLanguageServer)
    language_server.repository_root_path = str(root)
    language_server._abs_workspace_folders_all = [str(root)]
    language_server._matlab_path = "matlab"
    language_server.server = server
    language_server.server_ready = threading.Event()
    language_server.server_ready.set()
    language_server.initialize_searcher_command_available = threading.Event()
    language_server._server_supports_pull_diagnostics = False
    language_server._create_initialize_params = Mock(return_value={})

    language_server._start_server()

    assert language_server._supports_pull_diagnostics() is expected_pull
    assert language_server._is_pull_diagnostics_authoritative() is expected_pull


def _make_diagnostics_test_server(authoritative: bool, *, mock_filter: bool = True) -> tuple[MatlabLanguageServer, Mock, Mock]:
    language_server = object.__new__(MatlabLanguageServer)
    language_server._server_supports_pull_diagnostics = True
    wait_mock = Mock(return_value=[])
    server_mock = Mock()
    language_server._is_pull_diagnostics_authoritative = Mock(return_value=authoritative)
    language_server._validate_text_document_diagnostics_request = Mock(return_value="file:///repo/clean.m")
    language_server._get_published_diagnostics_uri = Mock(return_value="file:///repo/clean.m")
    language_server._get_published_diagnostics_generation = Mock(return_value=0)
    language_server._wait_for_relevant_published_diagnostics = wait_mock
    language_server._get_published_diagnostics_wait_timeout = Mock(return_value=2.5)
    if mock_filter:
        language_server._filter_diagnostics = Mock(side_effect=lambda diags, *_args: diags)

    @contextmanager
    def open_file(_relative_path: str):
        yield Mock()

    language_server.open_file = open_file
    language_server.server = server_mock
    return language_server, server_mock, wait_mock


def test_authoritative_empty_pull_diagnostics_skips_published_wait() -> None:
    language_server, server_mock, wait_mock = _make_diagnostics_test_server(authoritative=True)
    server_mock.send.text_document_diagnostic.return_value = {"kind": "full", "items": []}

    result = language_server.request_text_document_diagnostics("clean.m")

    assert result == []
    wait_mock.assert_not_called()


def test_non_authoritative_empty_pull_diagnostics_still_falls_back_to_published() -> None:
    language_server, server_mock, wait_mock = _make_diagnostics_test_server(authoritative=False)
    server_mock.send.text_document_diagnostic.return_value = {"kind": "full", "items": []}

    result = language_server.request_text_document_diagnostics("clean.m")

    assert result == []
    wait_mock.assert_called_once()


def test_authoritative_pull_diagnostics_propagates_analysis_errors() -> None:
    language_server, server_mock, wait_mock = _make_diagnostics_test_server(authoritative=True)
    failure = SolidLSPException("lint failed", cause=LSPError(ErrorCodes.InternalError, "checkcode error"))
    server_mock.send.text_document_diagnostic.side_effect = failure

    with pytest.raises(SolidLSPException) as exc_info:
        language_server.request_text_document_diagnostics("clean.m")

    assert exc_info.value is failure
    wait_mock.assert_not_called()


def test_authoritative_pull_diagnostics_propagates_method_not_found() -> None:
    language_server, server_mock, wait_mock = _make_diagnostics_test_server(authoritative=True)
    failure = SolidLSPException("unsupported", cause=LSPError(ErrorCodes.MethodNotFound, "method not found"))
    server_mock.send.text_document_diagnostic.side_effect = failure

    with pytest.raises(SolidLSPException) as exc_info:
        language_server.request_text_document_diagnostics("clean.m")

    assert exc_info.value is failure
    wait_mock.assert_not_called()


def test_non_authoritative_pull_diagnostics_method_not_found_falls_back_to_published() -> None:
    language_server, server_mock, wait_mock = _make_diagnostics_test_server(authoritative=False)
    published = [
        {
            "uri": "file:///repo/clean.m",
            "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}},
            "severity": 1,
            "message": "Published error",
        }
    ]
    wait_mock.return_value = published
    server_mock.send.text_document_diagnostic.side_effect = SolidLSPException(
        "unsupported", cause=LSPError(ErrorCodes.MethodNotFound, "method not found")
    )

    result = language_server.request_text_document_diagnostics("clean.m")

    assert result == published
    wait_mock.assert_called_once()


def test_upstream_no_diagnostic_provider_skips_pull_and_uses_published(tmp_path) -> None:
    root = tmp_path / "repo"
    root.mkdir()

    server = Mock()
    server.send.initialize.return_value = {"capabilities": {"textDocumentSync": 2}}

    language_server = object.__new__(MatlabLanguageServer)
    language_server.repository_root_path = str(root)
    language_server._abs_workspace_folders_all = [str(root)]
    language_server._matlab_path = "matlab"
    language_server.server = server
    language_server.server_started = True
    language_server.server_ready = threading.Event()
    language_server.server_ready.set()
    language_server.initialize_searcher_command_available = threading.Event()
    language_server._server_supports_pull_diagnostics = False
    language_server._published_diagnostics = {}
    language_server._published_diagnostics_generation_by_uri = {}
    language_server._published_diagnostics_generation = 0
    language_server._published_diagnostics_condition = threading.Condition()
    language_server._create_initialize_params = Mock(return_value={})

    @contextmanager
    def open_file(_relative_path: str):
        yield Mock()

    language_server.open_file = open_file

    published = [
        {
            "uri": (root / "sample.m").as_uri(),
            "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}},
            "severity": 1,
            "message": "Published error",
        }
    ]
    wait_mock = Mock(return_value=published)
    language_server._wait_for_relevant_published_diagnostics = wait_mock

    language_server._start_server()

    assert language_server._supports_pull_diagnostics() is False
    assert language_server._is_pull_diagnostics_authoritative() is False

    result = language_server.request_text_document_diagnostics("sample.m")

    assert result == published
    server.send.text_document_diagnostic.assert_not_called()
    wait_mock.assert_called_once()


@pytest.mark.parametrize("authoritative", [True, False])
@pytest.mark.parametrize("invalid_code", [None, True, False, {"value": "X"}])
def test_pull_diagnostics_with_omitted_optional_fields_and_invalid_code(authoritative: bool, invalid_code: object) -> None:
    language_server, server_mock, wait_mock = _make_diagnostics_test_server(authoritative=authoritative, mock_filter=False)

    item: dict = {
        "range": {"start": {"line": 1, "character": 0}, "end": {"line": 1, "character": 5}},
        "message": "Diagnostic without severity",
    }
    if invalid_code is not None:
        item["code"] = invalid_code

    server_mock.send.text_document_diagnostic.return_value = {"kind": "full", "items": [item]}

    result = language_server.request_text_document_diagnostics("clean.m", min_severity=1)

    assert len(result) == 1
    diag = result[0]
    assert diag["uri"] == "file:///repo/clean.m"
    assert diag["message"] == "Diagnostic without severity"
    assert diag["range"] == item["range"]
    assert "severity" not in diag
    assert "code" not in diag
    assert "source" not in diag
    assert MatlabLanguageServer._filter_diagnostics(result, 0, -1, 1) == result
    wait_mock.assert_not_called()


def test_pull_diagnostics_without_items_raises() -> None:
    language_server, server_mock, _wait_mock = _make_diagnostics_test_server(authoritative=True)
    server_mock.send.text_document_diagnostic.return_value = {"kind": "unchanged", "resultId": "v1"}

    with pytest.raises(SolidLSPException, match="did not include diagnostic items"):
        language_server.request_text_document_diagnostics("clean.m")


@pytest.mark.skipif(os.name != "nt", reason="Windows path separator behavior")
def test_windows_symbol_caches_share_forward_and_backslash_paths() -> None:
    language_server = object.__new__(MatlabLanguageServer)
    language_server._raw_document_symbols_cache = {}
    language_server._raw_document_symbols_cache_is_modified = False
    language_server._document_symbols_cache = {}
    language_server._document_symbols_cache_is_modified = False
    file_data = Mock(content_hash="content-hash")

    @contextmanager
    def open_file_context(relative_file_path, file_buffer=None, open_in_ls=False):
        yield file_data

    language_server._open_file_context = open_file_context
    raw_symbols = [{"name": "f"}]
    document_symbols = Mock(root_symbols=[{"name": "f"}])
    language_server._request_raw_document_symbols = Mock(return_value=raw_symbols)
    language_server._build_document_symbols_from_raw_symbols = Mock(return_value=document_symbols)

    assert language_server._get_raw_document_symbols("matlab/src/f.m", None) == raw_symbols
    assert language_server._get_raw_document_symbols(r"matlab\src\f.m", None) == raw_symbols
    assert language_server.request_document_symbols("matlab/src/f.m") is document_symbols
    assert language_server.request_document_symbols(r"matlab\src\f.m") is document_symbols

    language_server._request_raw_document_symbols.assert_called_once_with("matlab/src/f.m", file_data=file_data)
    language_server._build_document_symbols_from_raw_symbols.assert_called_once_with("matlab/src/f.m", file_buffer=file_data)
    assert set(language_server._raw_document_symbols_cache) == {"matlab/src/f.m"}
    assert set(language_server._document_symbols_cache) == {"matlab/src/f.m"}
