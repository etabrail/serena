import os
import pathlib
import threading
from contextlib import contextmanager
from typing import Any, cast
from unittest.mock import Mock

import pytest

from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer
from solidlsp.ls import DroppedReferenceLocation, UnresolvedReferenceCandidate
from solidlsp.ls_config import LanguageServerConfig, LanguageServerId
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


def test_matlab_client_capabilities_declare_configuration_watchers_and_stale_retry() -> None:
    language_server = object.__new__(MatlabLanguageServer)

    initialize_params = language_server._create_base_initialize_params()
    workspace_caps = initialize_params["capabilities"]["workspace"]
    general_caps = initialize_params["capabilities"]["general"]

    assert workspace_caps["configuration"] is True
    assert workspace_caps["didChangeWatchedFiles"] == {"dynamicRegistration": True}
    assert general_caps == {
        "staleRequestSupport": {
            "cancel": False,
            "retryOnContentModified": [
                "textDocument/references",
                "matlab/referencesWithStatus",
            ],
        }
    }


def _start_mock_matlab_server(
    tmp_path: pathlib.Path,
    server_capabilities: dict,
    *,
    custom_settings: dict | None = None,
    ignored_paths: list[str] | None = None,
) -> tuple[MatlabLanguageServer, Mock, dict]:
    root = tmp_path / "repo"
    root.mkdir(exist_ok=True)

    server = Mock()
    server.send.initialize.return_value = {"capabilities": server_capabilities}
    request_handlers: dict = {}
    server.on_request.side_effect = lambda method, handler: request_handlers.__setitem__(method, handler)

    language_server = object.__new__(MatlabLanguageServer)
    language_server.repository_root_path = str(root)
    language_server._abs_workspace_folders_all = [str(root.resolve())]
    language_server._matlab_path = "matlab"
    language_server.config = LanguageServerConfig(
        ls_id=LanguageServerId.MATLAB,
        ignored_paths=ignored_paths or [],
    )
    language_server._custom_settings = SolidLSPSettings.CustomLSSettings(custom_settings or {})
    language_server.server = server
    language_server.server_started = True
    language_server.server_ready = threading.Event()
    language_server.server_ready.set()
    language_server.initialize_searcher_command_available = threading.Event()
    language_server._server_supports_pull_diagnostics = False
    language_server._server_supports_cross_file_references = False
    language_server._index_workspace_enabled = False
    language_server._has_waited_for_cross_file_references = False
    language_server._create_initialize_params = Mock(return_value={})

    language_server._start_server()
    return language_server, server, request_handlers


@pytest.mark.parametrize(
    ("experimental", "custom_settings", "expected_cross_file", "expected_index_workspace"),
    [
        (
            {"matlabCrossFileReferences": {"version": 1, "supportsReferenceStatus": True}},
            {},
            True,
            True,
        ),
        (
            {"matlabCrossFileReferences": {"version": 1, "supportsReferenceStatus": True}},
            {"index_workspace": False},
            True,
            False,
        ),
        (
            {"matlabCrossFileReferences": {"version": 1, "supportsReferenceStatus": False}},
            {"index_workspace": True},
            False,
            False,
        ),
        (
            {"matlabCrossFileReferences": {"version": 2, "supportsReferenceStatus": True}},
            {"index_workspace": True},
            False,
            False,
        ),
        (
            {"matlabCrossFileReferences": {"version": True, "supportsReferenceStatus": True}},
            {"index_workspace": True},
            False,
            False,
        ),
        (
            None,
            {"index_workspace": True},
            False,
            False,
        ),
    ],
)
def test_matlab_cross_file_capability_negotiation_and_workspace_configuration(
    tmp_path: pathlib.Path,
    experimental: dict | None,
    custom_settings: dict,
    expected_cross_file: bool,
    expected_index_workspace: bool,
) -> None:
    server_caps: dict = {"textDocumentSync": 2}
    if experimental is not None:
        server_caps["experimental"] = experimental

    ignored_patterns = ["build/", "!build/keep.m", "benchmarks/**"]
    language_server, _server, request_handlers = _start_mock_matlab_server(
        tmp_path,
        server_caps,
        custom_settings=custom_settings,
        ignored_paths=ignored_patterns,
    )

    assert language_server._supports_cross_file_references() is expected_cross_file
    assert language_server._is_index_workspace_enabled() is expected_index_workspace
    assert language_server.supports_reference_diagnostics() is (expected_cross_file and expected_index_workspace)
    assert language_server.include_file_and_section_reference_diagnostics() is True
    assert language_server._get_wait_time_for_cross_file_referencing() == (0.0 if expected_cross_file else 2)

    config_response = request_handlers["workspace/configuration"]({"items": [{"section": "MATLAB"}, {"section": "other"}]})
    assert config_response == [
        {
            "installPath": "matlab",
            "matlabConnectionTiming": "onStart",
            "indexWorkspace": expected_index_workspace,
            "ignoredPaths": ignored_patterns,
            "ignoredPathsBaseUri": (tmp_path / "repo").resolve().as_uri(),
        },
        {},
    ]


def _setup_refs_with_status_server(
    tmp_path: pathlib.Path,
    *,
    cross_file_supported: bool = True,
    index_workspace: bool = True,
    ignored_paths: list[str] | None = None,
) -> tuple[MatlabLanguageServer, Mock, pathlib.Path]:
    server_caps: dict = {"textDocumentSync": 2}
    if cross_file_supported:
        server_caps["experimental"] = {"matlabCrossFileReferences": {"version": 1, "supportsReferenceStatus": True}}

    language_server, server, _handlers = _start_mock_matlab_server(
        tmp_path,
        server_caps,
        custom_settings={"index_workspace": index_workspace},
        ignored_paths=ignored_paths,
    )
    root = tmp_path / "repo"

    @contextmanager
    def open_file(_relative_path: str):
        yield Mock()

    ls_any = cast(Any, language_server)
    ls_any.open_file = open_file
    ls_any.is_ignored_path = Mock(side_effect=lambda rel_path, **_kwargs: str(rel_path).replace("\\", "/").startswith("ignored/"))
    return language_server, server, root


def test_matlab_references_with_status_complete_partial_and_unsupported(tmp_path: pathlib.Path) -> None:
    language_server, server, root = _setup_refs_with_status_server(tmp_path)
    target = root / "foo.m"
    caller = root / "caller.m"
    target.write_text("function foo()\nend\n", encoding="utf-8")
    caller.write_text("foo();\n", encoding="utf-8")

    # Complete response
    server.send_request.return_value = {
        "locations": [
            {
                "uri": caller.as_uri(),
                "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 3}},
            }
        ],
        "status": "complete",
        "symbolScope": "workspace",
    }
    res = language_server.request_references_with_status("foo.m", 0, 9)
    assert res.status == "complete"
    assert res.reason is None
    assert res.symbol_scope == "workspace"
    assert len(res.locations) == 1
    assert res.locations[0]["relativePath"] == "caller.m"
    assert res.dropped_locations == []
    server.send_request.assert_called_once_with(
        "matlab/referencesWithStatus",
        {
            "textDocument": {"uri": target.as_uri()},
            "position": {"line": 0, "character": 9},
            "context": {"includeDeclaration": False},
        },
    )

    # Partial response with structured diagnostics
    server.send_request.return_value = {
        "locations": [],
        "status": "partial",
        "reason": "1 workspace file failed to parse",
        "failedFiles": ["file:///repo/broken.m"],
        "skippedFiles": ["file:///repo/huge.m"],
        "unresolvedCandidates": [
            {
                "uri": caller.as_uri(),
                "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 3}},
                "expression": "foo",
                "reason": "unresolved",
            }
        ],
        "symbolScope": "workspace",
    }
    partial_res = language_server.request_references_with_status("foo.m", 0, 9)
    assert partial_res.status == "partial"
    assert partial_res.reason == "1 workspace file failed to parse"
    assert partial_res.failed_files == ["file:///repo/broken.m"]
    assert partial_res.skipped_files == ["file:///repo/huge.m"]
    assert partial_res.unresolved_candidates == [
        UnresolvedReferenceCandidate(
            uri=caller.as_uri(),
            range={"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 3}},
            expression="foo",
            reason="unresolved",
        )
    ]

    # Unsupported response
    server.send_request.return_value = {
        "locations": [],
        "status": "unsupported",
        "reason": "Untyped instance member reference resolution is unsupported.",
        "symbolScope": "class",
    }
    unsupported_res = language_server.request_references_with_status("foo.m", 0, 9)
    assert unsupported_res.status == "unsupported"
    assert unsupported_res.symbol_scope == "class"
    assert "Untyped instance member" in (unsupported_res.reason or "")


def test_matlab_references_with_status_dropped_locations_downgrade_complete_to_partial(tmp_path: pathlib.Path) -> None:
    language_server, server, root = _setup_refs_with_status_server(tmp_path)
    (root / "foo.m").write_text("function foo()\nend\n", encoding="utf-8")
    valid = root / "valid.m"
    valid.write_text("foo();\n", encoding="utf-8")
    ignored = root / "ignored" / "skip.m"
    ignored.parent.mkdir(parents=True)
    ignored.write_text("foo();\n", encoding="utf-8")
    outside = tmp_path / "external" / "outside.m"
    outside.parent.mkdir(parents=True)
    outside.write_text("foo();\n", encoding="utf-8")
    missing = root / "missing.m"

    zero_range = {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 3}}
    server.send_request.return_value = {
        "locations": [
            {"uri": valid.as_uri(), "range": zero_range},
            {"uri": ignored.as_uri(), "range": zero_range},
            {"uri": outside.as_uri(), "range": zero_range},
            {"uri": missing.as_uri(), "range": zero_range},
            {"uri": "untitled:Untitled-1.m", "range": zero_range},
        ],
        "status": "complete",
        "symbolScope": "workspace",
    }

    res = language_server.request_references_with_status("foo.m", 0, 9)

    assert res.status == "partial"
    assert len(res.locations) == 1
    assert res.locations[0]["relativePath"] == "valid.m"
    assert {d.reason for d in res.dropped_locations} == {
        "ignored_path",
        "outside_repository",
        "nonexistent_path",
        "invalid_item",
    }
    assert DroppedReferenceLocation(uri="untitled:Untitled-1.m", reason="invalid_item") in res.dropped_locations
    assert "Dropped 4 reference location(s)" in (res.reason or "")


@pytest.mark.parametrize(
    "bad_payload",
    [
        None,
        [],
        {"status": "complete"},
        {"locations": "not-a-list", "status": "complete"},
        {"locations": [], "status": "unknown"},
        {"locations": [], "status": "complete", "symbolScope": "invalid"},
        {"locations": [], "status": "complete", "reason": 123},
        {"locations": [], "status": "partial", "failedFiles": [123]},
        {"locations": [], "status": "partial", "unresolvedCandidates": [{"uri": "file:///a.m"}]},
        {
            "locations": [],
            "status": "partial",
            "unresolvedCandidates": [
                {
                    "uri": "file:///a.m",
                    "range": {"start": {"line": -1, "character": 0}, "end": {"line": 0, "character": 1}},
                    "expression": "foo",
                    "reason": "unresolved",
                }
            ],
        },
        {"locations": [{"uri": "file:///a.m"}], "status": "complete"},
        {
            "locations": [{"uri": 123, "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}}}],
            "status": "complete",
        },
        {
            "locations": [{"uri": "file:///a.m", "range": {"start": "bad", "end": {"line": 0, "character": 1}}}],
            "status": "complete",
        },
        {
            "locations": [{"uri": "file:///a.m", "range": {"start": {"line": True, "character": 0}, "end": {"line": 0, "character": 1}}}],
            "status": "complete",
        },
        {
            "locations": [{"uri": "file:///a.m", "range": {"start": {"line": 0, "character": -1}, "end": {"line": 0, "character": 1}}}],
            "status": "complete",
        },
        {
            "locations": [{"uri": "file:///a.m", "range": {"start": {"line": 0.5, "character": 0}, "end": {"line": 0, "character": 1}}}],
            "status": "complete",
        },
    ],
)
def test_matlab_references_with_status_malformed_payload_raises(tmp_path: pathlib.Path, bad_payload: object) -> None:
    language_server, server, root = _setup_refs_with_status_server(tmp_path)
    (root / "foo.m").write_text("function foo()\nend\n", encoding="utf-8")
    server.send_request.return_value = bad_payload

    with pytest.raises(SolidLSPException, match="Invalid matlab/referencesWithStatus response"):
        language_server.request_references_with_status("foo.m", 0, 9)


def test_matlab_references_with_status_upstream_fallback_returns_unsupported(tmp_path: pathlib.Path) -> None:
    language_server, server, root = _setup_refs_with_status_server(tmp_path, cross_file_supported=False)
    target = root / "foo.m"
    target.write_text("function foo()\nfoo();\nend\n", encoding="utf-8")
    server.send.references.return_value = [
        {"uri": target.as_uri(), "range": {"start": {"line": 1, "character": 0}, "end": {"line": 1, "character": 3}}}
    ]

    res = language_server.request_references_with_status("foo.m", 0, 9)

    assert res.status == "unsupported"
    assert res.symbol_scope == "file"
    assert len(res.locations) == 1
    assert res.locations[0]["relativePath"] == "foo.m"
    server.send_request.assert_not_called()
    server.send.references.assert_called_once()


def test_matlab_references_with_status_disabled_index_workspace_returns_unsupported(tmp_path: pathlib.Path) -> None:
    language_server, server, root = _setup_refs_with_status_server(tmp_path, cross_file_supported=True, index_workspace=False)
    (root / "foo.m").write_text("function foo()\nend\n", encoding="utf-8")

    res = language_server.request_references_with_status("foo.m", 0, 9)

    assert res.status == "unsupported"
    assert res.locations == []
    assert "index_workspace" in (res.reason or "")
    server.send_request.assert_not_called()
    server.send.references.assert_not_called()
