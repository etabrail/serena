import os
import pathlib
import threading
from contextlib import contextmanager
from typing import Any, cast
from unittest.mock import Mock

import pytest

from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer
from solidlsp.ls import (
    DroppedReferenceLocation,
    HierarchyCycleInfo,
    ImplementationLocationsResult,
    UnresolvedReferenceCandidate,
    UnresolvedSuperclassInfo,
)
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
    text_doc_caps = initialize_params["capabilities"]["textDocument"]
    workspace_caps = initialize_params["capabilities"]["workspace"]
    general_caps = initialize_params["capabilities"]["general"]

    assert text_doc_caps["implementation"] == {"dynamicRegistration": True}
    assert workspace_caps["configuration"] is True
    assert workspace_caps["didChangeWatchedFiles"] == {"dynamicRegistration": True}
    assert workspace_caps["workspaceEdit"] == {
        "documentChanges": True,
        "resourceOperations": ["delete", "rename"],
        "failureHandling": "transactional",
    }
    assert general_caps == {
        "staleRequestSupport": {
            "cancel": False,
            "retryOnContentModified": [
                "textDocument/references",
                "matlab/referencesWithStatus",
                "textDocument/implementation",
                "matlab/implementationsWithStatus",
                "textDocument/prepareRename",
                "textDocument/rename",
                "matlab/renameWithStatus",
                "matlab/safeDelete",
                "matlab/validatePlanFreshness",
                "matlab/syncAfterWorkspaceMutation",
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


def _setup_impl_with_status_server(
    tmp_path: pathlib.Path,
    *,
    impl_supported: bool = True,
    index_workspace: bool = True,
    ignored_paths: list[str] | None = None,
) -> tuple[MatlabLanguageServer, Mock, pathlib.Path]:
    server_caps: dict = {"textDocumentSync": 2}
    if impl_supported:
        server_caps["implementationProvider"] = True
        server_caps["experimental"] = {
            "matlabCrossFileReferences": {"version": 1, "supportsReferenceStatus": True},
            "matlabImplementations": {"version": 1, "supportsImplementationStatus": True},
        }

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


@pytest.mark.parametrize(
    ("server_caps", "index_workspace", "expected_supported"),
    [
        (
            {
                "textDocumentSync": 2,
                "implementationProvider": True,
                "experimental": {
                    "matlabImplementations": {"version": 1, "supportsImplementationStatus": True},
                },
            },
            True,
            True,
        ),
        (
            {
                "textDocumentSync": 2,
                "implementationProvider": True,
                "experimental": {
                    "matlabImplementations": {"version": 1, "supportsImplementationStatus": True},
                },
            },
            False,
            False,
        ),
        (
            {
                "textDocumentSync": 2,
                "experimental": {
                    "matlabImplementations": {"version": 1, "supportsImplementationStatus": True},
                },
            },
            True,
            False,
        ),
        (
            {
                "textDocumentSync": 2,
                "implementationProvider": True,
                "experimental": {
                    "matlabImplementations": {"version": 2, "supportsImplementationStatus": True},
                },
            },
            True,
            False,
        ),
        (
            {
                "textDocumentSync": 2,
                "implementationProvider": {},
                "experimental": {
                    "matlabImplementations": {"version": 1, "supportsImplementationStatus": True},
                },
            },
            True,
            True,
        ),
        (
            {
                "textDocumentSync": 2,
                "implementationProvider": "false",
                "experimental": {
                    "matlabImplementations": {"version": 1, "supportsImplementationStatus": True},
                },
            },
            True,
            False,
        ),
        ({"textDocumentSync": 2}, True, False),
    ],
)
def test_matlab_negotiates_implementation_capability_instance_level(
    tmp_path: pathlib.Path, server_caps: dict, index_workspace: bool, expected_supported: bool
) -> None:
    # Class-level capability stays False for static callers (stock extension lacks implementation support)
    assert MatlabLanguageServer.supports_implementation_request() is False

    language_server, _server, _handlers = _start_mock_matlab_server(
        tmp_path,
        server_caps,
        custom_settings={"index_workspace": index_workspace},
    )
    assert language_server.supports_implementation_request_for_server() is expected_supported


def test_matlab_implementations_with_status_complete_partial_unsupported_and_dropped(tmp_path: pathlib.Path) -> None:
    language_server, server, root = _setup_impl_with_status_server(tmp_path)
    base_file = root / "Base.m"
    sub_file = root / "Sub.m"
    ignored_file = root / "ignored" / "IgnoredSub.m"
    ignored_file.parent.mkdir(parents=True)
    base_file.write_text("classdef Base\nend\n", encoding="utf-8")
    sub_file.write_text("classdef Sub < Base\nend\n", encoding="utf-8")
    ignored_file.write_text("classdef IgnoredSub < Base\nend\n", encoding="utf-8")

    # 1. Complete response
    server.send_request.return_value = {
        "locations": [{"uri": sub_file.as_uri(), "range": {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 12}}}],
        "status": "complete",
    }
    res = language_server.request_implementation_with_status("Base.m", 0, 9)
    assert res.status == "complete"
    assert len(res.locations) == 1
    assert res.locations[0]["relativePath"] == "Sub.m"
    assert res.dropped_locations == []
    server.send_request.assert_called_once_with(
        "matlab/implementationsWithStatus",
        {"textDocument": {"uri": base_file.as_uri()}, "position": {"line": 0, "character": 9}},
    )

    # 2. Partial response with unresolvedSuperclasses, cycles, failedFiles, skippedFiles
    server.send_request.return_value = {
        "locations": [],
        "status": "partial",
        "reason": "1 inheritance cycle detected",
        "failedFiles": ["file:///repo/broken.m"],
        "skippedFiles": ["file:///repo/huge.m"],
        "unresolvedSuperclasses": [
            {
                "subclassUri": sub_file.as_uri(),
                "subclassName": "Sub",
                "superclassName": "MissingBase",
                "reason": "not found",
            }
        ],
        "cycles": [{"classes": ["A", "B", "A"], "uris": [base_file.as_uri(), sub_file.as_uri()]}],
    }
    partial_res = language_server.request_implementation_with_status("Base.m", 0, 9)
    assert partial_res.status == "partial"
    assert partial_res.failed_files == ["file:///repo/broken.m"]
    assert partial_res.skipped_files == ["file:///repo/huge.m"]
    assert partial_res.unresolved_superclasses == [
        UnresolvedSuperclassInfo(
            subclass_uri=sub_file.as_uri(),
            subclass_name="Sub",
            superclass_name="MissingBase",
            reason="not found",
        )
    ]
    assert partial_res.cycles == [HierarchyCycleInfo(classes=("A", "B", "A"), uris=(base_file.as_uri(), sub_file.as_uri()))]

    # 3. Dropped location during normalization downgrades complete -> partial
    server.send_request.return_value = {
        "locations": [
            {"uri": sub_file.as_uri(), "range": {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 12}}},
            {"uri": ignored_file.as_uri(), "range": {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 19}}},
        ],
        "status": "complete",
    }
    dropped_res = language_server.request_implementation_with_status("Base.m", 0, 9)
    assert dropped_res.status == "partial"
    assert len(dropped_res.locations) == 1
    assert len(dropped_res.dropped_locations) == 1
    assert dropped_res.dropped_locations[0].reason == "ignored_path"
    assert "Dropped 1 implementation location(s)" in (dropped_res.reason or "")


@pytest.mark.parametrize(
    "bad_payload",
    [
        None,
        [],
        {"status": "complete"},
        {"locations": [], "status": "bogus"},
        {"locations": [], "status": "partial", "failedFiles": [123]},
        {"locations": [], "status": "partial", "unresolvedSuperclasses": [{"subclassUri": "a"}]},
        {"locations": [], "status": "partial", "cycles": [{"classes": [], "uris": []}]},
        {"locations": [{"uri": "file:///a.m"}], "status": "complete"},
        # Reversed range (start > end)
        {
            "locations": [
                {
                    "uri": "file:///a.m",
                    "range": {"start": {"line": 2, "character": 0}, "end": {"line": 1, "character": 5}},
                }
            ],
            "status": "complete",
        },
        # Contradictory complete status with diagnostics
        {"locations": [], "status": "complete", "failedFiles": ["file:///repo/broken.m"]},
        {"locations": [], "status": "complete", "skippedFiles": ["file:///repo/huge.m"]},
        {"locations": [], "status": "complete", "cycles": [{"classes": ["A", "A"], "uris": []}]},
        {
            "locations": [],
            "status": "complete",
            "unresolvedSuperclasses": [{"subclassUri": "file:///a.m", "subclassName": "A", "superclassName": "B", "reason": "missing"}],
        },
        # Contradictory unsupported status with locations
        {
            "locations": [
                {
                    "uri": "file:///a.m",
                    "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 3}},
                }
            ],
            "status": "unsupported",
            "reason": "unsupported target",
        },
        # Explicit null diagnostics must be rejected rather than silently defaulted
        {"locations": [], "status": "partial", "failedFiles": None},
        {"locations": [], "status": "partial", "reason": None},
    ],
)
def test_matlab_implementations_with_status_malformed_payload_raises(tmp_path: pathlib.Path, bad_payload: object) -> None:
    language_server, server, root = _setup_impl_with_status_server(tmp_path)
    (root / "Base.m").write_text("classdef Base\nend\n", encoding="utf-8")
    server.send_request.return_value = bad_payload

    with pytest.raises(SolidLSPException, match="Invalid matlab/implementationsWithStatus response"):
        language_server.request_implementation_with_status("Base.m", 0, 9)


@pytest.mark.parametrize(("impl_supported", "index_workspace"), [(False, True), (True, False)])
def test_matlab_implementations_with_status_fails_closed_when_unsupported_or_disabled(
    tmp_path: pathlib.Path, impl_supported: bool, index_workspace: bool
) -> None:
    language_server, server, root = _setup_impl_with_status_server(tmp_path, impl_supported=impl_supported, index_workspace=index_workspace)
    (root / "Base.m").write_text("classdef Base\nend\n", encoding="utf-8")

    res = language_server.request_implementation_with_status("Base.m", 0, 9)
    assert res.status == "unsupported"
    assert res.locations == []
    assert res.reason
    server.send_request.assert_not_called()
    server.send.implementation.assert_not_called()


def test_request_implementing_symbols_downgrades_on_dropped_symbol_but_not_on_dedup(tmp_path: pathlib.Path) -> None:
    language_server, _server, root = _setup_impl_with_status_server(tmp_path)
    sub_a = root / "SubA.m"
    sub_b = root / "SubB.m"
    sub_a.write_text("classdef SubA < Base\nend\n", encoding="utf-8")
    sub_b.write_text("classdef SubB < Base\nend\n", encoding="utf-8")

    rng = {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 13}}
    loc_a = {"uri": sub_a.as_uri(), "range": rng, "absolutePath": str(sub_a), "relativePath": "SubA.m"}
    loc_b = {"uri": sub_b.as_uri(), "range": rng, "absolutePath": str(sub_b), "relativePath": "SubB.m"}

    sym_a = {
        "name": "SubA",
        "kind": 5,
        "range": rng,
        "selectionRange": rng,
        "location": loc_a,
    }
    sym_missing_loc = {
        "name": "SubB",
        "kind": 5,
        "range": rng,
        "selectionRange": rng,
    }

    ls_any = cast(Any, language_server)
    # 1. Duplicate locations resolving to same symbol -> intentional dedup stays complete
    ls_any.request_implementation_with_status = Mock(
        return_value=ImplementationLocationsResult(locations=[loc_a, loc_a], status="complete")
    )
    ls_any._request_symbol_at_location = Mock(side_effect=lambda path, *_args, **_kwargs: sym_a if path == "SubA.m" else None)

    dedup_res = language_server.request_implementing_symbols_with_status("Base.m", 0, 9)
    assert dedup_res.status == "complete"
    assert len(dedup_res.symbols) == 1
    assert dedup_res.dropped_symbol_locations == []

    # 2. Location -> None downgrades complete -> partial
    ls_any.request_implementation_with_status = Mock(
        return_value=ImplementationLocationsResult(locations=[loc_a, loc_b], status="complete")
    )
    dropped_none_res = language_server.request_implementing_symbols_with_status("Base.m", 0, 9)
    assert dropped_none_res.status == "partial"
    assert len(dropped_none_res.symbols) == 1
    assert dropped_none_res.dropped_symbol_locations == ["SubB.m:1"]
    assert "Failed to resolve implementing symbol" in (dropped_none_res.reason or "")

    # 3. Location -> symbol missing 'location' downgrades complete -> partial
    ls_any._request_symbol_at_location = Mock(side_effect=lambda path, *_args, **_kwargs: sym_a if path == "SubA.m" else sym_missing_loc)
    dropped_noloc_res = language_server.request_implementing_symbols_with_status("Base.m", 0, 9)
    assert dropped_noloc_res.status == "partial"
    assert len(dropped_noloc_res.symbols) == 1
    assert dropped_noloc_res.dropped_symbol_locations == ["SubB.m:1"]


def test_cross_drive_additional_workspace_implementation_is_preserved(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    language_server, server, root = _setup_impl_with_status_server(tmp_path)
    base_file = root / "Base.m"
    base_file.write_text("classdef Base\nend\n", encoding="utf-8")

    ext_root = tmp_path / "other_drive_ws"
    ext_root.mkdir()
    ext_sub = ext_root / "ExtSub.m"
    ext_sub.write_text("classdef ExtSub < Base\nend\n", encoding="utf-8")

    language_server._abs_workspace_folders_all = [str(root.resolve()), str(ext_root.resolve())]
    language_server.is_ignored_dirname = Mock(return_value=False)  # type: ignore[method-assign]

    from solidlsp.ls_utils import PathUtils

    orig_rel = PathUtils.get_relative_path

    def fake_rel(path: str, base_path: str) -> str | None:
        if pathlib.Path(path).resolve() == ext_sub.resolve():
            return None
        return orig_rel(path, base_path)

    monkeypatch.setattr(PathUtils, "get_relative_path", staticmethod(fake_rel))
    server.send_request.return_value = {
        "locations": [{"uri": ext_sub.as_uri(), "range": {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 15}}}],
        "status": "complete",
    }

    res = language_server.request_implementation_with_status("Base.m", 0, 9)
    assert res.status == "complete"
    assert len(res.locations) == 1
    assert res.dropped_locations == []
    assert pathlib.Path(res.locations[0]["absolutePath"]).resolve() == ext_sub.resolve()

    # Cross-drive path matching configured ignored_paths (e.g., generated/**) MUST be dropped as ignored_path
    import pathspec

    gen_dir = ext_root / "generated"
    gen_dir.mkdir()
    gen_sub = gen_dir / "GenSub.m"
    gen_sub.write_text("classdef GenSub < Base\nend\n", encoding="utf-8")

    # Remove the instance-level mock so real SolidLanguageServer.is_ignored_path runs with configured ignore spec
    del language_server.__dict__["is_ignored_path"]
    language_server._ignore_spec = pathspec.PathSpec.from_lines(pathspec.patterns.GitWildMatchPattern, ["generated/**"])
    language_server.get_ignore_spec = Mock(return_value=language_server._ignore_spec)  # type: ignore[method-assign]
    fn_matcher = Mock()
    fn_matcher.is_relevant_filename.return_value = True
    language_server.get_source_fn_matcher = Mock(return_value=fn_matcher)  # type: ignore[method-assign]

    def fake_rel_both(path: str, base_path: str) -> str | None:
        resolved = pathlib.Path(path).resolve()
        if resolved in (ext_sub.resolve(), gen_sub.resolve()):
            return None
        return orig_rel(path, base_path)

    monkeypatch.setattr(PathUtils, "get_relative_path", staticmethod(fake_rel_both))
    server.send_request.return_value = {
        "locations": [
            {"uri": ext_sub.as_uri(), "range": {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 15}}},
            {"uri": gen_sub.as_uri(), "range": {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 15}}},
        ],
        "status": "complete",
    }
    res_ignored = language_server.request_implementation_with_status("Base.m", 0, 9)
    assert res_ignored.status == "partial"
    assert len(res_ignored.locations) == 1
    assert len(res_ignored.dropped_locations) == 1
    assert res_ignored.dropped_locations[0].reason == "ignored_path"


def test_angular_request_implementation_with_status_reports_unsupported_for_non_ts() -> None:
    from solidlsp.language_servers.angular_language_server import AngularLanguageServer

    angular_ls = object.__new__(AngularLanguageServer)
    angular_ls._ts_server = None
    res = angular_ls.request_implementation_with_status("app/template.html", 0, 0)
    assert res.status == "unsupported"
    assert res.locations == []
    assert res.reason


def _setup_rename_with_status_server(
    tmp_path: pathlib.Path,
    *,
    rename_supported: bool = True,
    safe_delete_supported: bool = False,
    index_workspace: bool = True,
) -> tuple[MatlabLanguageServer, Mock, pathlib.Path]:
    root = tmp_path / "repo"
    root.mkdir(exist_ok=True)
    server = Mock()
    server.is_running.return_value = True

    ls = object.__new__(MatlabLanguageServer)
    ls.repository_root_path = str(root)
    ls._abs_workspace_folders_all = [str(root.resolve())]
    ls.server = server
    ls.server_started = True
    ls.open_file_buffers = {}
    ls._encoding = "utf-8"
    ls.language_id = "matlab"
    ls._server_supports_cross_file_references = False
    ls._server_supports_implementations = False
    ls._server_supports_safe_delete = safe_delete_supported
    ls._server_supports_cross_file_rename = rename_supported
    ls._index_workspace_enabled = index_workspace
    ls._ensure_reservation_state()
    return ls, server, root


def test_matlab_cross_file_rename_capability_negotiation(tmp_path: pathlib.Path) -> None:
    full_caps = {
        "textDocumentSync": 2,
        "renameProvider": {"prepareProvider": True},
        "experimental": {
            "matlabCrossFileRename": {
                "version": 1,
                "supportsFileAndClassFolderRename": True,
                "supportsRenameStatus": True,
                "supportsFreshnessValidation": True,
                "supportsMutationBarrier": True,
            }
        },
    }
    ok_dir = tmp_path / "ok"
    ok_dir.mkdir()
    ls_ok, _srv, _handlers = _start_mock_matlab_server(ok_dir, full_caps)
    assert ls_ok._supports_cross_file_rename() is True
    assert ls_ok._supports_safe_delete() is False
    assert ls_ok._supports_mutation_protocol() is True
    assert ls_ok._is_index_workspace_enabled() is True
    assert ls_ok._get_wait_time_for_cross_file_referencing() == 0.0

    # Missing renameProvider or any required flag or wrong version MUST fail closed
    for idx, bad_caps in enumerate(
        [
            {"textDocumentSync": 2, "experimental": full_caps["experimental"]},
            {
                "textDocumentSync": 2,
                "renameProvider": True,
                "experimental": {
                    "matlabCrossFileRename": {
                        "version": 2,
                        "supportsFileAndClassFolderRename": True,
                        "supportsRenameStatus": True,
                        "supportsFreshnessValidation": True,
                        "supportsMutationBarrier": True,
                    }
                },
            },
            {
                "textDocumentSync": 2,
                "renameProvider": True,
                "experimental": {
                    "matlabCrossFileRename": {
                        "version": 1,
                        "supportsFileAndClassFolderRename": True,
                        "supportsRenameStatus": True,
                        "supportsFreshnessValidation": False,
                        "supportsMutationBarrier": True,
                    }
                },
            },
            {"textDocumentSync": 2, "renameProvider": True},
        ]
    ):
        bad_dir = tmp_path / f"bad_{idx}"
        bad_dir.mkdir()
        ls_bad, _srv_bad, _h = _start_mock_matlab_server(bad_dir, bad_caps)
        assert ls_bad._supports_cross_file_rename() is False


@pytest.mark.parametrize(("rename_supported", "index_workspace"), [(False, True), (True, False)])
def test_matlab_rename_fails_closed_when_unsupported_or_index_workspace_disabled(
    tmp_path: pathlib.Path, rename_supported: bool, index_workspace: bool
) -> None:
    ls, server, root = _setup_rename_with_status_server(tmp_path, rename_supported=rename_supported, index_workspace=index_workspace)
    (root / "foo.m").write_text("function foo()\nend\n", encoding="utf-8")

    with pytest.raises(SolidLSPException):
        ls.request_rename_symbol_plan("foo.m", 0, 10, "bar")
    with pytest.raises(SolidLSPException, match="request_rename_symbol_plan"):
        ls.request_rename_symbol_edit("foo.m", 0, 10, "bar")

    server.send_request.assert_not_called()
    server.send.rename.assert_not_called()


def test_matlab_request_rename_symbol_edit_refuses_even_when_supported(tmp_path: pathlib.Path) -> None:
    """High #1: legacy tokenless request_rename_symbol_edit MUST refuse on MATLAB so freshness checks cannot be bypassed."""
    ls, server, root = _setup_rename_with_status_server(tmp_path, rename_supported=True, index_workspace=True)
    (root / "foo.m").write_text("function foo()\nend\n", encoding="utf-8")

    with pytest.raises(SolidLSPException, match="freshness-sealed WorkspaceEditPlan"):
        ls.request_rename_symbol_edit("foo.m", 0, 10, "bar")

    server.send_request.assert_not_called()
    server.send.rename.assert_not_called()


def test_matlab_stock_server_mcp_and_repl_rename_fail_closed(tmp_path: pathlib.Path) -> None:
    """Low #5: mocked stock MathWorks LS fails closed across BOTH MCP (RenameSymbolTool) and REPL (LspApi.rename_symbol)."""
    from serena.agent import SerenaAgent
    from serena.config.serena_config import ProjectConfig, RegisteredProject, SerenaConfig
    from serena.project import Project
    from serena.repl.api.lsp_api import LspApi
    from serena.tools.symbol_tools import RenameSymbolTool
    from solidlsp.ls_config import LanguageServerId

    ls, server, root = _setup_rename_with_status_server(tmp_path, rename_supported=False, index_workspace=False)
    target_file = root / "stockFn.m"
    target_file.write_text("function stockFn()\nend\n", encoding="utf-8")

    serena_config = SerenaConfig(gui_log_window=False, web_dashboard=False)
    project = Project(
        project_root=str(root),
        project_config=ProjectConfig(project_name="stock_matlab_rename", language_servers=[LanguageServerId.MATLAB]),
        serena_config=serena_config,
    )
    serena_config.projects = [RegisteredProject.from_project_instance(project)]
    agent = SerenaAgent(project="stock_matlab_rename", serena_config=serena_config)

    # Wire mocked stock MatlabLanguageServer returning a valid document symbol for `stockFn`
    ls._raw_document_symbols_cache = {}
    ls._document_symbols_cache = {}
    sym_range = {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 16}}
    ls._request_raw_document_symbols = Mock(  # type: ignore[method-assign]
        return_value=[{"name": "stockFn", "kind": 12, "range": sym_range, "selectionRange": sym_range}]
    )
    ls.is_ignored_path = Mock(return_value=False)  # type: ignore[method-assign]
    mock_ls_mgr = Mock()
    mock_ls_mgr.get_language_server.return_value = ls
    mock_ls_mgr.sync_file_system_changes.return_value = 0
    project.language_server_manager = mock_ls_mgr

    api = LspApi(agent)
    tool = agent.get_tool(RenameSymbolTool)

    with pytest.raises(SolidLSPException, match="experimental.matlabCrossFileRename"):
        api.rename_symbol("stockFn", "stockFn.m", "stockFnV2")
    with pytest.raises(SolidLSPException, match="experimental.matlabCrossFileRename"):
        tool.apply("stockFn", "stockFn.m", "stockFnV2")

    server.send_request.assert_not_called()
    server.send.rename.assert_not_called()
    assert target_file.read_text(encoding="utf-8") == "function stockFn()\nend\n"


def test_matlab_rename_with_status_valid_plan_and_freshness_without_safe_delete_flag(tmp_path: pathlib.Path) -> None:
    ls, server, root = _setup_rename_with_status_server(tmp_path, rename_supported=True, safe_delete_supported=False)
    old_file = root / "oldFn.m"
    new_file = root / "newFn.m"
    old_file.write_text("function oldFn()\nend\n", encoding="utf-8")
    digest = "a" * 64
    file_sha = "b" * 64

    server.send_request.return_value = {
        "status": "complete",
        "workspaceEdit": {
            "documentChanges": [
                {
                    "textDocument": {"uri": old_file.as_uri(), "version": None},
                    "edits": [
                        {
                            "range": {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 14}},
                            "newText": "newFn",
                        }
                    ],
                },
                {
                    "kind": "rename",
                    "oldUri": old_file.as_uri(),
                    "newUri": new_file.as_uri(),
                    "options": {"overwrite": False, "ignoreIfExists": False},
                },
            ]
        },
        "planToken": {
            "planId": "rename-plan-1",
            "editDigest": digest,
            "touchedFileHashes": {old_file.as_uri(): file_sha},
            "openedForPlanningUris": [old_file.as_uri()],
        },
        "summary": "Rename oldFn to newFn",
    }

    plan = ls.request_rename_symbol_plan("oldFn.m", 0, 10, "newFn")
    assert plan.plan_token is not None
    assert plan.plan_token.plan_id == "rename-plan-1"
    assert plan.summary == "Rename oldFn to newFn"
    assert plan.opened_for_planning_uris == (old_file.as_uri(),)

    # Freshness and mutation barrier MUST work when ONLY matlabCrossFileRename (not safeDelete) is advertised!
    server.send_request.return_value = {"fresh": True, "sealedPlanId": "rename-plan-1"}
    fresh = ls.validate_plan_freshness(plan, [old_file.as_uri()])
    assert fresh.fresh is True
    assert fresh.sealed_plan_id == "rename-plan-1"

    server.send_request.return_value = {"synced": True, "workspaceEpoch": 2, "pathEpoch": 3}
    sync = ls.sync_after_workspace_mutation([old_file.as_uri(), new_file.as_uri()])
    assert sync.synced is True


def test_matlab_rename_with_status_surfaces_collisions_and_rejects_malformed_payloads(tmp_path: pathlib.Path) -> None:
    ls, server, root = _setup_rename_with_status_server(tmp_path)
    old_file = root / "oldFn.m"
    old_file.write_text("function oldFn()\nend\n", encoding="utf-8")

    # 1. Valid rejection surfaces status, reason, and formatted collision details
    server.send_request.return_value = {
        "status": "rejected",
        "reason": 'Target name "disp" shadows a MATLAB built-in function.',
        "collisions": [
            {
                "uri": old_file.as_uri(),
                "range": {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 14}},
                "kind": "builtin_shadowing",
                "message": "MATLAB built-in disp shadows rename destination.",
            }
        ],
    }
    with pytest.raises(SolidLSPException, match=r"rejected.*builtin_shadowing.*oldFn\.m:1"):
        ls.request_rename_symbol_plan("oldFn.m", 0, 10, "disp")

    # 2. Strict schema validation rejects contradictory / malformed payloads
    valid_token = {"planId": "p1", "editDigest": "a" * 64, "touchedFileHashes": {}}
    valid_edit = {
        "documentChanges": [
            {
                "kind": "rename",
                "oldUri": old_file.as_uri(),
                "newUri": (root / "newFn.m").as_uri(),
            }
        ]
    }
    valid_text_edit = {
        "range": {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 14}},
        "newText": "newFn",
    }
    bad_payloads: list[object] = [
        None,
        {"status": "bogus"},
        # complete with forbidden diagnostic fields
        {"status": "complete", "reason": "nope", "workspaceEdit": valid_edit, "planToken": valid_token},
        {
            "status": "complete",
            "collisions": [{"uri": old_file.as_uri(), "kind": "x", "message": "y"}],
            "workspaceEdit": valid_edit,
            "planToken": valid_token,
        },
        # complete with legacy changes map (including explicit None!), unsupported DeleteFile op, or missing planToken
        {
            "status": "complete",
            "workspaceEdit": {"changes": {}, "documentChanges": valid_edit["documentChanges"]},
            "planToken": valid_token,
        },
        {
            "status": "complete",
            "workspaceEdit": {"changes": None, "documentChanges": valid_edit["documentChanges"]},
            "planToken": valid_token,
        },
        {
            "status": "complete",
            "workspaceEdit": {"documentChanges": [{"kind": "delete", "uri": old_file.as_uri()}]},
            "planToken": valid_token,
        },
        {"status": "complete", "workspaceEdit": valid_edit},
        # Medium #2: mixed RenameFile + TextDocumentEdit entry MUST be rejected
        {
            "status": "complete",
            "workspaceEdit": {
                "documentChanges": [
                    {
                        "kind": "rename",
                        "oldUri": old_file.as_uri(),
                        "newUri": (root / "newFn.m").as_uri(),
                        "textDocument": {"uri": old_file.as_uri(), "version": None},
                        "edits": [valid_text_edit],
                    }
                ]
            },
            "planToken": valid_token,
        },
        # Medium #3: omitted/mistyped textDocument.version, explicit kind: None, RenameFile options: None
        {
            "status": "complete",
            "workspaceEdit": {"documentChanges": [{"textDocument": {"uri": old_file.as_uri()}, "edits": [valid_text_edit]}]},
            "planToken": valid_token,
        },
        {
            "status": "complete",
            "workspaceEdit": {
                "documentChanges": [{"textDocument": {"uri": old_file.as_uri(), "version": "1"}, "edits": [valid_text_edit]}]
            },
            "planToken": valid_token,
        },
        {
            "status": "complete",
            "workspaceEdit": {
                "documentChanges": [{"textDocument": {"uri": old_file.as_uri(), "version": True}, "edits": [valid_text_edit]}]
            },
            "planToken": valid_token,
        },
        {
            "status": "complete",
            "workspaceEdit": {
                "documentChanges": [{"kind": None, "textDocument": {"uri": old_file.as_uri(), "version": None}, "edits": [valid_text_edit]}]
            },
            "planToken": valid_token,
        },
        {
            "status": "complete",
            "workspaceEdit": {
                "documentChanges": [{"kind": "rename", "oldUri": old_file.as_uri(), "newUri": (root / "newFn.m").as_uri(), "options": None}]
            },
            "planToken": valid_token,
        },
        # non-complete carrying workspaceEdit/planToken/summary or omitting reason
        {"status": "rejected", "reason": "bad", "workspaceEdit": valid_edit},
        {"status": "rejected", "reason": "bad", "planToken": valid_token},
        {"status": "rejected", "reason": "bad", "summary": None},
        {"status": "rejected", "reason": "bad", "summary": "unexpected"},
        {"status": "rejected"},
        # Low #4: null/malformed diagnostics MUST raise with exact `matlab/renameWithStatus` RPC name
        {"status": "partial", "reason": "x", "failedFiles": None},
        {"status": "partial", "reason": "x", "skippedFiles": None},
        {"status": "partial", "reason": "x", "unresolvedCandidates": None},
        {"status": "partial", "reason": "x", "unresolvedCandidates": [{}]},
        {"status": "rejected", "reason": "x", "collisions": None},
    ]
    for bad_payload in bad_payloads:
        server.send_request.return_value = bad_payload
        with pytest.raises(SolidLSPException, match="Invalid matlab/renameWithStatus response"):
            ls.request_rename_symbol_plan("oldFn.m", 0, 10, "newFn")
