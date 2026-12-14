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
                "textDocument/definition",
                "matlab/definitionWithStatus",
                "textDocument/references",
                "matlab/referencesWithStatus",
                "textDocument/implementation",
                "matlab/implementationsWithStatus",
                "matlab/fieldPathUsagesWithStatus",
                "workspace/symbol",
                "matlab/workspaceSymbolsWithStatus",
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


def _setup_definition_with_status_server(
    tmp_path: pathlib.Path,
    *,
    definition_supported: bool = True,
    index_workspace: bool = True,
) -> tuple[MatlabLanguageServer, Mock, pathlib.Path]:
    server_caps: dict[str, Any] = {"textDocumentSync": 2, "definitionProvider": True}
    if definition_supported:
        server_caps["experimental"] = {
            "matlabDefinition": {"version": 1, "supportsDefinitionStatus": True},
        }

    language_server, server, _handlers = _start_mock_matlab_server(
        tmp_path,
        server_caps,
        custom_settings={"index_workspace": index_workspace},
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
    ("server_caps", "expected_supported"),
    [
        (
            {
                "textDocumentSync": 2,
                "definitionProvider": True,
                "experimental": {"matlabDefinition": {"version": 1, "supportsDefinitionStatus": True}},
            },
            True,
        ),
        (
            {
                "textDocumentSync": 2,
                "experimental": {"matlabDefinition": {"version": 1, "supportsDefinitionStatus": True}},
            },
            False,
        ),
        (
            {
                "textDocumentSync": 2,
                "definitionProvider": True,
                "experimental": {"matlabDefinition": {"version": 2, "supportsDefinitionStatus": True}},
            },
            False,
        ),
        (
            {
                "textDocumentSync": 2,
                "definitionProvider": True,
                "experimental": {"matlabDefinition": {"version": 1, "supportsDefinitionStatus": False}},
            },
            False,
        ),
        ({"textDocumentSync": 2, "definitionProvider": True}, False),
    ],
)
def test_matlab_definition_capability_negotiation(tmp_path: pathlib.Path, server_caps: dict[str, Any], expected_supported: bool) -> None:
    ls, _server, _handlers = _start_mock_matlab_server(tmp_path, server_caps)
    assert ls._supports_definition_status() is expected_supported


def test_matlab_definition_with_status_parses_all_statuses_and_validates_invariants(tmp_path: pathlib.Path) -> None:
    ls, server, root = _setup_definition_with_status_server(tmp_path, definition_supported=True, index_workspace=False)
    target_file = root / "validate.m"
    target_file.write_text("classdef validate\nend\n", encoding="utf-8")
    caller_file = root / "caller.m"
    caller_file.write_text("validate.finiteRealScalar(1);\n", encoding="utf-8")

    # 1. Resolved in-repo location (works even when index_workspace=False!)
    server.send_request.return_value = {
        "status": "resolved",
        "locations": [
            {
                "uri": target_file.as_uri(),
                "range": {"start": {"line": 2, "character": 17}, "end": {"line": 2, "character": 33}},
            }
        ],
    }
    res = ls.request_definition_with_status("caller.m", 0, 12)
    assert res.status == "resolved"
    assert len(res.locations) == 1
    assert res.locations[0]["relativePath"] == "validate.m"
    assert res.locations[0]["range"]["start"]["line"] == 2

    # 2. External MATLAB/toolbox target
    server.send_request.return_value = {
        "status": "external",
        "locations": [
            {
                "uri": (tmp_path / "toolbox" / "TestCase.m").as_uri(),
                "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 0}},
            }
        ],
        "externalTarget": {
            "qualifiedName": "matlab.unittest.TestCase",
            "fsPath": str(tmp_path / "toolbox" / "TestCase.m"),
            "kind": "class",
        },
        "reason": "Superclass matlab.unittest.TestCase is declared outside the workspace.",
    }
    ext_res = ls.request_definition_with_status("caller.m", 0, 12)
    assert ext_res.status == "external"
    assert ext_res.locations == []
    assert ext_res.external_target is not None
    assert ext_res.external_target.qualified_name == "matlab.unittest.TestCase"
    assert ext_res.external_target.kind == "class"

    # 3. Unsupported dynamic receiver
    server.send_request.return_value = {
        "status": "unsupported",
        "locations": [],
        "reason": "Receiver 'u' has no statically known class type.",
    }
    unsup_res = ls.request_definition_with_status("caller.m", 0, 12)
    assert unsup_res.status == "unsupported"
    assert unsup_res.locations == []
    assert "statically known" in (unsup_res.reason or "")

    # 4. Ambiguous wildcard/superclass resolution
    server.send_request.return_value = {
        "status": "ambiguous",
        "locations": [],
        "reason": "Multiple wildcard imports match 'compute'.",
        "candidates": [
            {"label": "pkgA.compute", "uri": target_file.as_uri()},
            {"label": "pkgB.compute", "uri": caller_file.as_uri()},
        ],
    }
    amb_res = ls.request_definition_with_status("caller.m", 0, 12)
    assert amb_res.status == "ambiguous"
    assert [c.label for c in amb_res.candidates] == ["pkgA.compute", "pkgB.compute"]

    # 5. Resolved payload whose location is outside repository auto-downgrades to external
    outside_file = tmp_path / "outside_toolbox.m"
    outside_file.write_text("function outside_toolbox()\nend\n", encoding="utf-8")
    server.send_request.return_value = {
        "status": "resolved",
        "locations": [
            {
                "uri": outside_file.as_uri(),
                "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}},
            }
        ],
    }
    drop_ext = ls.request_definition_with_status("caller.m", 0, 12)
    assert drop_ext.status == "external"
    assert drop_ext.external_target is not None
    assert drop_ext.external_target.fs_path == str(outside_file)

    # 6. Malformed payloads MUST raise SolidLSPException
    bad_payloads: list[Any] = [
        None,
        [],
        {"status": "bogus", "locations": []},
        {"status": "resolved", "locations": []},
        {
            "status": "resolved",
            "locations": [
                {"uri": target_file.as_uri(), "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}}}
            ],
            "externalTarget": {"qualifiedName": "foo"},
        },
        {"status": "external", "locations": [], "reason": "missing externalTarget"},
        {"status": "external", "locations": [], "externalTarget": {"qualifiedName": "foo"}},
        {"status": "unsupported", "locations": []},
        {
            "status": "unsupported",
            "locations": [
                {"uri": target_file.as_uri(), "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}}}
            ],
            "reason": "cannot carry locations",
        },
        {"status": "ambiguous", "locations": []},
        {
            "status": "not_found",
            "locations": [
                {"uri": target_file.as_uri(), "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}}}
            ],
        },
        # Finding #17: malformed location items on `external` MUST be rejected before returning []
        {
            "status": "external",
            "locations": [None],
            "externalTarget": {"qualifiedName": "plot"},
            "reason": "External function",
        },
        {
            "status": "external",
            "locations": [
                {"uri": target_file.as_uri(), "range": {"start": {"line": 2, "character": 0}, "end": {"line": 1, "character": 0}}}
            ],
            "externalTarget": {"qualifiedName": "plot"},
            "reason": "Reversed range on external location",
        },
        # Finding #17: externalTarget exclusive to `external`, candidates exclusive to `ambiguous`
        {
            "status": "not_found",
            "locations": [],
            "externalTarget": {"qualifiedName": "plot"},
        },
        {
            "status": "unsupported",
            "locations": [],
            "reason": "Dynamic receiver",
            "externalTarget": {"qualifiedName": "plot"},
        },
        {
            "status": "external",
            "locations": [],
            "externalTarget": {"qualifiedName": "plot"},
            "reason": "External function",
            "candidates": [{"label": "pkgA.plot"}],
        },
        {
            "status": "unsupported",
            "locations": [],
            "reason": "Dynamic receiver",
            "candidates": [],
        },
    ]
    for bad in bad_payloads:
        server.send_request.return_value = bad
        with pytest.raises(SolidLSPException, match="Invalid matlab/definitionWithStatus response"):
            ls.request_definition_with_status("caller.m", 0, 12)

    # Candidate-free ambiguous remains valid
    server.send_request.return_value = {"status": "ambiguous", "locations": [], "reason": "Conflicting import"}
    amb_no_cands = ls.request_definition_with_status("caller.m", 0, 12)
    assert amb_no_cands.status == "ambiguous"
    assert amb_no_cands.candidates == []


def test_matlab_definition_stock_ls_fallback_and_preferred_definition(tmp_path: pathlib.Path) -> None:
    ls, server, root = _setup_definition_with_status_server(tmp_path, definition_supported=False)
    outside_file = tmp_path / "external_builtin.m"
    outside_file.write_text("function external_builtin()\nend\n", encoding="utf-8")
    in_repo_file = root / "helper.m"
    in_repo_file.write_text("function helper()\nend\n", encoding="utf-8")

    # Stock fallback: ordinary in-repo, external, and not_found (never sends custom RPC)
    server.send.definition.return_value = [
        {
            "uri": in_repo_file.as_uri(),
            "range": {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 15}},
        }
    ]
    in_repo_res = ls.request_definition_with_status("caller.m", 0, 0)
    assert in_repo_res.status == "resolved"
    assert len(in_repo_res.locations) == 1
    assert in_repo_res.locations[0]["relativePath"] == "helper.m"

    server.send.definition.return_value = []
    nf_res = ls.request_definition_with_status("caller.m", 0, 0)
    assert nf_res.status == "not_found"

    server.send.definition.return_value = [
        {
            "uri": outside_file.as_uri(),
            "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}},
        }
    ]
    fallback_res = ls.request_definition_with_status("caller.m", 0, 0)
    assert fallback_res.status == "external"
    assert fallback_res.external_target is not None
    assert fallback_res.external_target.fs_path == str(outside_file)
    server.send_request.assert_not_called()

    # _get_preferred_definition prefers concrete @Widget/helper.m over @Widget/Widget.m prototype
    proto_loc: Any = {
        "uri": (root / "@Widget" / "Widget.m").as_uri(),
        "relativePath": os.path.join("@Widget", "Widget.m"),
        "absolutePath": str(root / "@Widget" / "Widget.m"),
        "range": {"start": {"line": 5, "character": 8}, "end": {"line": 5, "character": 14}},
    }
    impl_loc: Any = {
        "uri": (root / "@Widget" / "helper.m").as_uri(),
        "relativePath": os.path.join("@Widget", "helper.m"),
        "absolutePath": str(root / "@Widget" / "helper.m"),
        "range": {"start": {"line": 0, "character": 13}, "end": {"line": 0, "character": 19}},
    }
    assert ls._get_preferred_definition([proto_loc, impl_loc]) == impl_loc


def test_matlab_definition_error_formatting_and_script_file_fallback(tmp_path: pathlib.Path) -> None:
    from serena.repl.api.lsp_api import LspApi
    from serena.symbol import DefiningLanguageServerSymbolResult
    from solidlsp.ls import DefinitionCandidate, ExternalDefinitionTarget, LSPFileBuffer
    from solidlsp.lsp_protocol_handler.lsp_types import SymbolKind

    ext_msg = LspApi._format_unresolved_declaration_error(
        DefiningLanguageServerSymbolResult(
            symbol=None,
            status="external",
            external_target=ExternalDefinitionTarget(
                qualified_name="matlab.unittest.TestCase",
                fs_path="C:/MATLAB/toolbox/TestCase.m",
                kind="class",
            ),
            reason="External class",
        ),
        "tests/TestA.m",
        0,
        22,
    )
    assert "matlab.unittest.TestCase" in ext_msg
    assert "outside the repository" in ext_msg
    assert "TestCase.m" in ext_msg

    unsup_msg = LspApi._format_unresolved_declaration_error(
        DefiningLanguageServerSymbolResult(symbol=None, status="unsupported", reason="Dynamic receiver u.step"),
        "caller.m",
        3,
        6,
    )
    assert "(unsupported)" in unsup_msg and "Dynamic receiver" in unsup_msg

    amb_msg = LspApi._format_unresolved_declaration_error(
        DefiningLanguageServerSymbolResult(
            symbol=None,
            status="ambiguous",
            reason="Multiple wildcard imports",
            candidates=[DefinitionCandidate(label="pkgA.f"), DefinitionCandidate(label="pkgB.f")],
        ),
        "caller.m",
        4,
        4,
    )
    assert "(ambiguous)" in amb_msg and "pkgA.f, pkgB.f" in amb_msg

    not_found_msg = LspApi._format_unresolved_declaration_error(
        DefiningLanguageServerSymbolResult(symbol=None, status="not_found"),
        "caller.m",
        1,
        2,
    )
    assert "No symbol declaration found at the location of the regex match." in not_found_msg

    # Verify raw-symbol cache version bumped for Wave 7 SymbolKind.Event invalidation (Finding #10)
    from unittest.mock import patch

    from solidlsp.ls_config import LanguageServerId

    ls, _server, root = _setup_definition_with_status_server(tmp_path, definition_supported=True)
    with (
        patch.object(MatlabLanguageServer.DependencyProvider, "create_launch_command", return_value=["node", "dummy.js"]),
        patch.object(MatlabLanguageServer.DependencyProvider, "create_launch_command_env", return_value={}),
        patch.object(MatlabLanguageServer.DependencyProvider, "get_matlab_path", return_value="C:/MATLAB"),
    ):
        real_init_ls = MatlabLanguageServer(
            LanguageServerConfig(ls_id=LanguageServerId.MATLAB),
            str(root),
            SolidLSPSettings(),
        )
    assert real_init_ls._ls_specific_raw_document_symbols_cache_version == 3
    assert real_init_ls._raw_document_symbols_cache_version() == (2, 3)
    assert real_init_ls._document_symbols_cache_version() == (6, (2, 3))

    # Verify _fallback_defining_symbol_for_location synthesizes SymbolKind.File ONLY for (0,0)-(0,0)
    # script targets (including scripts with non-BMP chars or local functions), NEVER for script variables!
    script_file = root / "startup.m"
    script_text = "addpath('src'); % 😀\n"
    script_file.write_text(script_text, encoding="utf-8")

    ls_any = cast(Any, ls)

    @contextmanager
    def real_open_file(_rel_path: str):
        yield LSPFileBuffer(
            abs_path=script_file,
            uri=script_file.as_uri(),
            encoding="utf-8",
            version=1,
            language_id="matlab",
            ref_count=1,
            language_server=ls,
            open_in_ls=False,
        )

    ls_any.open_file = real_open_file
    ls_any._open_file_context = lambda rel_path, file_buffer=None, open_in_ls=True: real_open_file(rel_path)

    # Non-zero-width range (e.g. script variable assignment `xInit = 42`) MUST NOT become a File symbol!
    var_sym = ls._fallback_defining_symbol_for_location(
        {
            "uri": script_file.as_uri(),
            "relativePath": "startup.m",
            "absolutePath": str(script_file),
            "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 5}},
        },
        include_body=True,
    )
    assert var_sym is None

    # Canonical file-level `(0,0)-(0,0)` target synthesizes File with UTF-16 end_char (emoji = 2 UTF-16 units)
    sym = ls._fallback_defining_symbol_for_location(
        {
            "uri": script_file.as_uri(),
            "relativePath": "startup.m",
            "absolutePath": str(script_file),
            "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 0}},
        },
        include_body=True,
    )
    assert sym is not None
    assert sym["name"] == "startup"
    assert sym["kind"] == SymbolKind.File
    assert sym["range"]["end"]["character"] == len("addpath('src'); % ") + 2
    assert sym["body"].get_text() == "addpath('src'); % 😀"


def test_pyrefly_request_defining_symbol_no_recursion_and_normalizes_init() -> None:
    """Regression test for Finding #1: PyreflyLanguageServer.request_defining_symbol must not recurse."""
    from solidlsp.language_servers.pyrefly_server import PyreflyLanguageServer
    from solidlsp.ls import DefinitionLocationsResult
    from solidlsp.lsp_protocol_handler.lsp_types import SymbolKind

    pyrefly = object.__new__(PyreflyLanguageServer)
    pyrefly_any = cast(Any, pyrefly)
    pyrefly_any.server_started = True

    cls_sym: dict[str, Any] = {
        "name": "User",
        "kind": SymbolKind.Class,
        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 3, "character": 0}},
        "selectionRange": {"start": {"line": 0, "character": 6}, "end": {"line": 0, "character": 10}},
        "location": {
            "uri": "file:///repo/models.py",
            "relativePath": "models.py",
            "absolutePath": "/repo/models.py",
            "range": {"start": {"line": 0, "character": 6}, "end": {"line": 0, "character": 10}},
        },
        "children": [],
        "parent": None,
    }
    init_sym: dict[str, Any] = {
        "name": "__init__",
        "kind": SymbolKind.Method,
        "range": {"start": {"line": 1, "character": 4}, "end": {"line": 2, "character": 12}},
        "selectionRange": {"start": {"line": 1, "character": 8}, "end": {"line": 1, "character": 16}},
        "location": {
            "uri": "file:///repo/models.py",
            "relativePath": "models.py",
            "absolutePath": "/repo/models.py",
            "range": {"start": {"line": 1, "character": 8}, "end": {"line": 1, "character": 16}},
        },
        "children": [],
        "parent": cls_sym,
    }
    cls_sym["children"] = [init_sym]

    pyrefly_any.request_definition_with_status = Mock(
        return_value=DefinitionLocationsResult(
            locations=[init_sym["location"]],
            status="resolved",
        )
    )
    pyrefly_any._request_symbol_at_location = Mock(return_value=init_sym)

    # Both legacy and status entry points MUST succeed without RecursionError and normalize __init__ -> User!
    sym = pyrefly.request_defining_symbol("caller.py", 5, 10)
    assert sym is not None and sym["name"] == "User"

    status_res = pyrefly.request_defining_symbol_with_status("caller.py", 5, 10)
    assert status_res.status == "resolved"
    assert status_res.symbol is not None and status_res.symbol["name"] == "User"


def test_matlab_definition_symlink_or_junction_escape_rejected_as_external(tmp_path: pathlib.Path) -> None:
    """Regression test for Finding #7: in-repo symlink/junction escaping workspace root is classified external."""
    import subprocess

    ls, server, root = _setup_definition_with_status_server(tmp_path, definition_supported=True)
    ext_dir = tmp_path / "outside_toolbox"
    ext_dir.mkdir()
    ext_file = ext_dir / "secret.m"
    ext_file.write_text("function secret()\nend\n", encoding="utf-8")

    link_dir = root / "linked_ext"
    created = False
    try:
        link_dir.symlink_to(ext_dir, target_is_directory=True)
        created = True
    except OSError:
        if os.name == "nt":
            proc = subprocess.run(["cmd", "/c", "mklink", "/J", str(link_dir), str(ext_dir)], capture_output=True, check=False)
            created = proc.returncode == 0
    if not created:
        pytest.skip("Neither symlinks nor Windows junctions can be created in this environment")

    escaped_path = link_dir / "secret.m"
    server.send_request.return_value = {
        "status": "resolved",
        "locations": [
            {
                "uri": escaped_path.as_uri(),
                "range": {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 15}},
            }
        ],
    }

    res = ls.request_definition_with_status("caller.m", 0, 4)
    assert res.status == "external"
    assert res.locations == []
    assert any(d.reason == "outside_repository" for d in res.dropped_locations)


def test_lsp_api_find_declaration_converts_non_bmp_column_to_utf16() -> None:
    """Regression test for Finding #16: LspApi.find_declaration converts code-point col -> UTF-16 col."""
    from serena.repl.api.lsp_api import LspApi
    from serena.symbol import DefiningLanguageServerSymbolResult

    api = object.__new__(LspApi)
    api_any = cast(Any, api)
    mock_project = Mock()
    api_any._get_project = Mock(return_value=mock_project)

    # Line has astral emoji `😀` (1 Python code point, 2 UTF-16 code units) before `foo()`
    file_text = 'x = "😀"; foo();\n'
    mock_editor = Mock()
    mock_editor.read_file = Mock(return_value=file_text)
    api_any._create_ls_code_editor = Mock(return_value=mock_editor)

    captured: dict[str, Any] = {}

    def fake_find_decl(*, relative_file_path: str, line: int, column: int, include_body: bool):
        captured["line"] = line
        captured["column"] = column
        return DefiningLanguageServerSymbolResult(symbol=None, status="not_found")

    mock_retriever = Mock()
    mock_retriever.find_declaration_with_status = fake_find_decl
    api_any._create_symbol_retriever = Mock(return_value=mock_retriever)

    with pytest.raises(ValueError, match="No symbol declaration found"):
        api.find_declaration("emoji.m", r"(foo)\(\)")

    # Python code-point index of `foo` is 9 (`x = "😀"; ` = 9 code points), UTF-16 offset is 10!
    assert captured == {"line": 0, "column": 10}


def test_matlab_script_fallback_supersedes_leading_section_and_handles_unicode_line_separators(tmp_path: pathlib.Path) -> None:
    r"""Regression tests for Round 2 Findings #5 and #6:
    - Canonical (0,0)-(0,0) script target supersedes a leading `%%` section (`SymbolKind.Module`).
    - Script fallback uses LSP/SymbolBody line semantics for U+2028, form-feed (\f), and CR-only files.
    """
    from solidlsp.ls import DefinitionLocationsResult, LSPFileBuffer
    from solidlsp.lsp_protocol_handler.lsp_types import SymbolKind

    ls, _server, root = _setup_definition_with_status_server(tmp_path, definition_supported=True)
    ls_any = cast(Any, ls)

    # 1. Leading `%%` section script: `_request_symbol_at_location` returns SymbolKind.Module,
    #    but `request_defining_symbol_with_status` MUST return synthesized SymbolKind.File!
    sec_script = root / "sectionScript.m"
    sec_text = "%% Leading Section\nx = 1;\n"
    sec_script.write_text(sec_text, encoding="utf-8")

    sec_loc: Any = {
        "uri": sec_script.as_uri(),
        "relativePath": "sectionScript.m",
        "absolutePath": str(sec_script),
        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 0}},
    }
    section_module_sym: Any = {
        "name": "Leading Section",
        "kind": SymbolKind.Module,
        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 1, "character": 6}},
        "selectionRange": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 18}},
        "location": sec_loc,
        "children": [],
        "parent": None,
    }

    @contextmanager
    def open_real_file(rel_path: str):
        p = root / rel_path
        yield LSPFileBuffer(
            abs_path=p,
            uri=p.as_uri(),
            encoding="utf-8",
            version=1,
            language_id="matlab",
            ref_count=1,
            language_server=ls,
            open_in_ls=False,
        )

    ls_any.open_file = open_real_file
    ls_any._open_file_context = lambda rel_path, file_buffer=None, open_in_ls=True: open_real_file(rel_path)
    ls_any.request_definition_with_status = Mock(return_value=DefinitionLocationsResult(locations=[sec_loc], status="resolved"))
    ls_any._request_symbol_at_location = Mock(return_value=section_module_sym)

    res = ls.request_defining_symbol_with_status("caller.m", 1, 4, include_body=True)
    assert res.status == "resolved"
    assert res.symbol is not None
    assert res.symbol["name"] == "sectionScript"
    assert res.symbol["kind"] == SymbolKind.File
    assert res.symbol["body"].get_text() == "%% Leading Section\nx = 1;"

    # 2. U+2028 line separator, form-feed (\f), and CR-only (\r) scripts MUST NOT raise InvalidTextLocationError!
    for fname, raw_bytes, expected_text in [
        ("u2028Script.m", "x = 1; % A\u2028B".encode(), "x = 1; % A\u2028B"),
        ("ffScript.m", b"x = 1;\fnext = 2;", "x = 1;\fnext = 2;"),
        ("crScript.m", b"a = 1;\rb = 2;", "a = 1;\nb = 2;"),
    ]:
        f = root / fname
        f.write_bytes(raw_bytes)
        sym = ls._fallback_defining_symbol_for_location(
            {
                "uri": f.as_uri(),
                "relativePath": fname,
                "absolutePath": str(f),
                "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 0}},
            },
            include_body=True,
        )
        assert sym is not None
        assert sym["kind"] == SymbolKind.File
        assert sym["body"].get_text() == expected_text


def test_matlab_stock_server_does_not_treat_zero_width_location_as_script_sentinel(tmp_path: pathlib.Path) -> None:
    """Regression test for Round 3 Finding #6: stock LS (definition_supported=False) zero-width (0,0)-(0,0)
    locations MUST NOT trigger synthesized SymbolKind.File fallback or override leading Module symbols.
    """
    from solidlsp.ls import DefinitionLocationsResult, LSPFileBuffer
    from solidlsp.lsp_protocol_handler.lsp_types import SymbolKind

    ls, _server, root = _setup_definition_with_status_server(tmp_path, definition_supported=False)
    ls_any = cast(Any, ls)

    sec_file = root / "stockTarget.m"
    sec_file.write_text("%% Section Header\nfunction helper()\nend\n", encoding="utf-8")
    plain_file = root / "stockPlain.m"
    plain_file.write_text("x = 1;\n", encoding="utf-8")

    sec_loc: Any = {
        "uri": sec_file.as_uri(),
        "relativePath": "stockTarget.m",
        "absolutePath": str(sec_file),
        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 0}},
    }
    plain_loc: Any = {
        "uri": plain_file.as_uri(),
        "relativePath": "stockPlain.m",
        "absolutePath": str(plain_file),
        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 0}},
    }
    section_module_sym: Any = {
        "name": "Section Header",
        "kind": SymbolKind.Module,
        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 2, "character": 3}},
        "selectionRange": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 17}},
        "location": sec_loc,
        "children": [],
        "parent": None,
    }

    @contextmanager
    def open_real_file(rel_path: str):
        p = root / rel_path
        yield LSPFileBuffer(
            abs_path=p,
            uri=p.as_uri(),
            encoding="utf-8",
            version=1,
            language_id="matlab",
            ref_count=1,
            language_server=ls,
            open_in_ls=False,
        )

    ls_any.open_file = open_real_file
    ls_any._open_file_context = lambda rel_path, file_buffer=None, open_in_ls=True: open_real_file(rel_path)

    # 1. Direct guard checks
    assert ls._should_override_defining_symbol_with_fallback(sec_loc, section_module_sym) is False
    assert ls._fallback_defining_symbol_for_location(plain_loc, include_body=True) is None

    # 2. End-to-end request_defining_symbol_with_status on stock server preserves Module (does NOT replace with File)
    ls_any.request_definition_with_status = Mock(return_value=DefinitionLocationsResult(locations=[sec_loc], status="resolved"))
    ls_any._request_symbol_at_location = Mock(return_value=section_module_sym)
    res_mod = ls.request_defining_symbol_with_status("caller.m", 0, 4, include_body=False)
    assert res_mod.status == "resolved"
    assert res_mod.symbol is section_module_sym
    assert res_mod.symbol["kind"] == SymbolKind.Module

    # 3. End-to-end on symbol-less target returns symbol=None instead of fabricating SymbolKind.File
    ls_any.request_definition_with_status = Mock(return_value=DefinitionLocationsResult(locations=[plain_loc], status="resolved"))
    ls_any._request_symbol_at_location = Mock(return_value=None)
    res_plain = ls.request_defining_symbol_with_status("caller.m", 0, 4, include_body=False)
    assert res_plain.symbol is None


@pytest.mark.parametrize(
    ("hover_cap", "expected_static"),
    [
        (True, True),
        ({}, True),
        ({"workDoneProgress": False}, True),
        (False, False),
        (None, False),
    ],
)
def test_matlab_hover_static_and_dynamic_capability_negotiation(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    hover_cap: object,
    expected_static: bool,
) -> None:
    """Wave 8b: Verify static (True and {} HoverOptions) vs dynamic (client/registerCapability
    and client/unregisterCapability 'unregisterations') hover tracking, preservation of
    workspace/executeCommand dynamic registration, and zero RPCs when unsupported.
    """
    from solidlsp import SolidLanguageServer, ls_types

    root = tmp_path / "repo"
    root.mkdir()

    caps: dict[str, Any] = {"textDocumentSync": 2}
    if hover_cap is not None:
        caps["hoverProvider"] = hover_cap

    server = Mock()
    server.send.initialize.return_value = {"capabilities": caps}
    request_handlers: dict[str, Any] = {}
    server.on_request.side_effect = lambda method, handler: request_handlers.__setitem__(method, handler)

    ls = object.__new__(MatlabLanguageServer)
    ls.repository_root_path = str(root)
    ls._abs_workspace_folders_all = [str(root)]
    ls._matlab_path = "matlab"
    ls.server = server
    ls.server_ready = threading.Event()
    ls.server_ready.set()
    ls.initialize_searcher_command_available = threading.Event()
    ls._static_hover_support = False
    ls._dynamic_hover_registration_ids = set()
    cast(Any, ls)._create_initialize_params = Mock(return_value={})

    ls._start_server()

    assert ls._static_hover_support is expected_static
    assert ls._supports_hover() is expected_static
    assert "client/registerCapability" in request_handlers
    assert "client/unregisterCapability" in request_handlers

    base_hover_calls: list[tuple[str, int, int]] = []
    mock_hover: ls_types.Hover = {"contents": {"kind": ls_types.MarkupKind.Markdown, "value": "```matlab\nfunction f()\n```"}}

    def fake_super_hover(
        _self: SolidLanguageServer,
        relative_file_path: str,
        line: int,
        column: int,
        file_buffer: Any = None,
    ) -> ls_types.Hover | None:
        base_hover_calls.append((relative_file_path, line, column))
        return mock_hover

    monkeypatch.setattr(SolidLanguageServer, "request_hover", fake_super_hover)

    if not expected_static:
        # Unsupported server (e.g., stock MathWorks LS) must short-circuit with zero RPCs
        assert ls.request_hover("foo.m", 1, 2) is None
        assert base_hover_calls == []
    else:
        assert ls.request_hover("foo.m", 1, 2) == mock_hover
        assert base_hover_calls == [("foo.m", 1, 2)]

    # Dynamic registration: verify workspace/executeCommand STILL sets event AND multiple hover IDs are tracked
    reg_handler = request_handlers["client/registerCapability"]
    unreg_handler = request_handlers["client/unregisterCapability"]

    assert not ls.initialize_searcher_command_available.is_set()
    reg_handler(
        {
            "registrations": [
                {"id": "cmd-reg-1", "method": "workspace/executeCommand"},
                {"id": "hover-reg-1", "method": "textDocument/hover"},
                {"id": "hover-reg-2", "method": "textDocument/hover"},
            ]
        }
    )
    assert ls.initialize_searcher_command_available.is_set()
    assert ls._supports_hover() is True
    assert ls.request_hover("bar.m", 3, 4) == mock_hover

    # Partial unregistration (using LSP's misspelled "unregisterations" key!) keeps hover active via hover-reg-2
    unreg_handler({"unregisterations": [{"id": "hover-reg-1", "method": "textDocument/hover"}]})
    assert ls._supports_hover() is True

    # Unregistering remaining dynamic ID disables hover ONLY when static support was absent,
    # while static support survives dynamic unregistration intact!
    unreg_handler({"unregisterations": [{"id": "hover-reg-2", "method": "textDocument/hover"}]})
    assert ls._supports_hover() is expected_static
    if not expected_static:
        prev_len = len(base_hover_calls)
        assert ls.request_hover("bar.m", 3, 4) is None
        assert len(base_hover_calls) == prev_len
    else:
        assert ls.request_hover("bar.m", 3, 4) == mock_hover

    # Restarting the same MatlabLanguageServer object clears any prior dynamic hover registration IDs
    # before the restarted process sends new registrations (Medium #6)
    reg_handler({"registrations": [{"id": "hover-before-restart", "method": "textDocument/hover"}]})
    assert ls._supports_hover() is True
    ls._start_server()
    assert ls._dynamic_hover_registration_ids == set()
    assert ls._supports_hover() is expected_static


def test_field_path_capability_negotiation_and_guards(tmp_path: pathlib.Path) -> None:
    # 1. Valid v1 negotiation enables field paths, workspace indexing, and 0s wait-time bypass
    ls, mock_server, _ = _start_mock_matlab_server(
        tmp_path,
        {
            "textDocumentSync": 1,
            "experimental": {
                "matlabFieldPaths": {"version": 1, "supportsFieldPathStatus": True},
            },
        },
    )
    assert ls._supports_field_paths() is True
    assert ls._is_index_workspace_enabled() is True
    assert ls.supports_field_path_usages_for_server() is True
    assert ls._get_wait_time_for_cross_file_referencing() == 0.0

    # 2. Restarting against stock server resets _server_supports_field_paths to False
    mock_server.send.initialize.return_value = {"capabilities": {"textDocumentSync": 1}}
    ls._start_server()
    assert ls._supports_field_paths() is False
    assert ls.supports_field_path_usages_for_server() is False
    unsupported = ls.request_field_path_usages_with_status("foo.m", 0, 0)
    assert unsupported.status == "unsupported"
    assert unsupported.producers.status == "unsupported"
    assert unsupported.readers.status == "unsupported"
    assert unsupported.existence_checks.status == "unsupported"
    assert "matlabFieldPaths" in (unsupported.reason or "")
    mock_server.send_request.assert_not_called()

    # Pre-start server_started=False must raise SolidLSPException BEFORE capability checks (#22)
    ls.server_started = False
    with pytest.raises(SolidLSPException, match="Language Server not started"):
        ls.request_field_path_usages_with_status("foo.m", 0, 0)
    ls.server_started = True

    # 3. Invalid capability versions / flags must not negotiate
    for bad_cap in (
        {"version": 2, "supportsFieldPathStatus": True},
        {"version": True, "supportsFieldPathStatus": True},
        {"version": 1, "supportsFieldPathStatus": False},
        {"version": 1},
    ):
        ls_bad, _, _ = _start_mock_matlab_server(
            tmp_path,
            {"textDocumentSync": 1, "experimental": {"matlabFieldPaths": bad_cap}},
        )
        assert ls_bad._supports_field_paths() is False, bad_cap

    # 4. index_workspace=False disables field-path requests with clear unsupported status (and checks server_started)
    ls_no_idx, mock_no_idx, _ = _start_mock_matlab_server(
        tmp_path,
        {
            "textDocumentSync": 1,
            "experimental": {"matlabFieldPaths": {"version": 1, "supportsFieldPathStatus": True}},
        },
        custom_settings={"index_workspace": False},
    )
    assert ls_no_idx._supports_field_paths() is True
    assert ls_no_idx._is_index_workspace_enabled() is False
    res_no_idx = ls_no_idx.request_field_path_usages_with_status("foo.m", 0, 0)
    assert res_no_idx.status == "unsupported"
    assert "index_workspace" in (res_no_idx.reason or "")
    mock_no_idx.send_request.assert_not_called()

    ls_no_idx.server_started = False
    with pytest.raises(SolidLSPException, match="Language Server not started"):
        ls_no_idx.request_field_path_usages_with_status("foo.m", 0, 0)


def test_field_path_response_validation_and_containment(tmp_path: pathlib.Path) -> None:
    ls, mock_server, _ = _start_mock_matlab_server(
        tmp_path,
        {
            "textDocumentSync": 1,
            "experimental": {"matlabFieldPaths": {"version": 1, "supportsFieldPathStatus": True}},
        },
        ignored_paths=["ignored/**"],
    )
    repo_root = pathlib.Path(ls.repository_root_path)
    src_file = repo_root / "cfg.m"
    src_file.write_text("function c = cfg()\nc.a = 1;\nend\n", encoding="utf-8")
    ignored_dir = repo_root / "ignored"
    ignored_dir.mkdir()
    ignored_file = ignored_dir / "hidden.m"
    ignored_file.write_text("function f(c)\nx = c.a;\nend\n", encoding="utf-8")
    outside_file = tmp_path / "outside.m"
    outside_file.write_text("function g(c)\ny = c.a;\nend\n", encoding="utf-8")

    src_uri = src_file.resolve().as_uri()
    ignored_uri = ignored_file.resolve().as_uri()
    outside_uri = outside_file.resolve().as_uri()

    # Stub open_file so _MatlabFieldPathUsagesRequest.execute() runs without spawning a real server
    from contextlib import nullcontext

    ls_any = cast(Any, ls)
    ls_any.open_file = Mock(return_value=nullcontext())
    ls_any.is_ignored_path = Mock(side_effect=lambda rel_path, **_kwargs: str(rel_path).replace("\\", "/").startswith("ignored/"))

    valid_range = {"start": {"line": 1, "character": 2}, "end": {"line": 1, "character": 3}}
    base_payload = {
        "status": "complete",
        "workspaceScope": "closed_world_indexed_workspace",
        "query": {
            "uri": src_uri,
            "range": valid_range,
            "rootVariable": "c",
            "fieldPath": ["a"],
            "canonicalPath": "c.a",
            "enclosingScope": "cfg",
            "origins": ["cfg:c"],
        },
        "producers": {
            "status": "complete",
            "reasons": [],
            "items": [
                {
                    "uri": src_uri,
                    "range": valid_range,
                    "expression": "c.a = 1",
                    "enclosingScope": "cfg",
                    "syntaxKind": "dotted_write",
                    "matchRole": "exact",
                    "conditional": False,
                }
            ],
        },
        "readers": {"status": "complete", "reasons": [], "items": []},
        "existenceChecks": {"status": "complete", "reasons": [], "items": []},
        "unresolvedCandidates": [],
        "failedFiles": [],
        "skippedFiles": [],
    }

    # 1. Valid complete payload converts URIs to relative paths
    mock_server.send_request.return_value = base_payload
    res = ls.request_field_path_usages_with_status("cfg.m", 1, 2)
    assert res.status == "complete"
    assert res.query is not None
    assert res.query.relative_path == "cfg.m"
    assert res.query.canonical_path == "c.a"
    assert len(res.producers.items) == 1
    assert res.producers.items[0].relative_path == "cfg.m"
    assert res.dropped_locations == []

    # 2. Dropped reader occurrence (outside repo / ignored) downgrades ONLY readers + overall to partial;
    #    producers and existence_checks remain complete!
    payload_with_drops = {
        **base_payload,
        "readers": {
            "status": "complete",
            "reasons": [],
            "items": [
                {
                    "uri": outside_uri,
                    "range": valid_range,
                    "expression": "c.a",
                    "enclosingScope": "g",
                    "syntaxKind": "dotted_read",
                    "matchRole": "exact",
                    "conditional": False,
                },
                {
                    "uri": ignored_uri,
                    "range": valid_range,
                    "expression": "c.a",
                    "enclosingScope": "f",
                    "syntaxKind": "dotted_read",
                    "matchRole": "exact",
                    "conditional": False,
                },
            ],
        },
    }
    mock_server.send_request.return_value = payload_with_drops
    res_dropped = ls.request_field_path_usages_with_status("cfg.m", 1, 2)
    assert res_dropped.status == "partial"
    assert res_dropped.producers.status == "complete"
    assert res_dropped.existence_checks.status == "complete"
    assert res_dropped.readers.status == "partial"
    assert res_dropped.readers.items == []
    assert len(res_dropped.dropped_locations) == 2

    # 3. Dropped query location -> unsupported with dropped_locations populated
    payload_outside_query = {
        **base_payload,
        "query": {**base_payload["query"], "uri": outside_uri},
    }
    mock_server.send_request.return_value = payload_outside_query
    res_q_drop = ls.request_field_path_usages_with_status("cfg.m", 1, 2)
    assert res_q_drop.status == "unsupported"
    assert len(res_q_drop.dropped_locations) == 1
    assert res_q_drop.dropped_locations[0].reason == "outside_repository"

    # 3b. Dropped unresolved candidate on an already-partial response appends containment loss to overall reason (#21)
    payload_partial_cand_drop = {
        **base_payload,
        "status": "partial",
        "reason": "Dynamic field read detected.",
        "readers": {"status": "partial", "reasons": ["Dynamic field read."], "items": []},
        "unresolvedCandidates": [
            {
                "uri": outside_uri,
                "range": valid_range,
                "expression": "c.(k)",
                "category": "reader",
                "kind": "dynamic_field_access",
                "reason": "Dynamic field read outside repo.",
            }
        ],
    }
    mock_server.send_request.return_value = payload_partial_cand_drop
    res_p_drop = ls.request_field_path_usages_with_status("cfg.m", 1, 2)
    assert res_p_drop.status == "partial"
    assert res_p_drop.producers.status == "complete"
    assert res_p_drop.existence_checks.status == "complete"
    assert res_p_drop.readers.status == "partial"
    assert res_p_drop.unresolved_candidates == []
    assert len(res_p_drop.dropped_locations) == 1
    assert "Filtered out 1 location(s)" in (res_p_drop.reason or "")

    # 4. Strict schema validation rejects contradictory / malformed payloads (#20)
    bad_payloads: list[object] = [
        "not-a-dict",
        {**base_payload, "status": "bogus"},
        {**base_payload, "workspaceScope": "open_world"},
        {**base_payload, "status": "complete", "reason": "should not have reason"},
        {**base_payload, "status": "complete", "failedFiles": ["a.m"]},
        {**base_payload, "failedFiles": None},
        {k: v for k, v in base_payload.items() if k != "skippedFiles"},
        {**base_payload, "status": "partial", "reason": "no concrete cause"},
        {**base_payload, "status": "partial", "reason": "missing cat reason", "readers": {"status": "partial", "reasons": [], "items": []}},
        {
            **base_payload,
            "status": "unsupported",
            "reason": "bad",
            "producers": base_payload["producers"],
        },
        {
            **base_payload,
            "status": "unsupported",
            "reason": "mixed unsupported and complete",
            "producers": {"status": "unsupported", "reasons": ["bad"], "items": []},
            "readers": {"status": "complete", "reasons": [], "items": []},
            "existenceChecks": {"status": "unsupported", "reasons": ["bad"], "items": []},
        },
        {
            **base_payload,
            "producers": {
                "status": "complete",
                "reasons": [],
                "items": [{**base_payload["producers"]["items"][0], "conditional": 1}],
            },
        },
        {
            **base_payload,
            "producers": {
                "status": "complete",
                "reasons": [],
                "items": [{**base_payload["producers"]["items"][0], "syntaxKind": "bogus_syntax"}],
            },
        },
        {
            **base_payload,
            "producers": {
                "status": "complete",
                "reasons": [],
                "items": [{**base_payload["producers"]["items"][0], "matchRole": "bogus_role"}],
            },
        },
        {
            **base_payload,
            "status": "partial",
            "reason": "bad cand kind",
            "readers": {"status": "partial", "reasons": ["bad"], "items": []},
            "unresolvedCandidates": [
                {
                    "uri": src_uri,
                    "range": valid_range,
                    "expression": "c.(k)",
                    "category": "reader",
                    "kind": "not_a_v1_kind",
                    "reason": "bad",
                }
            ],
        },
        {
            **base_payload,
            "status": ["unhashable_list"],
        },
        {
            **base_payload,
            "producers": {
                **base_payload["producers"],
                "status": {"unhashable": True},
            },
        },
        {
            **base_payload,
            "producers": {
                "status": "complete",
                "reasons": [],
                "items": [{**base_payload["producers"]["items"][0], "syntaxKind": ["bad"]}],
            },
        },
        {
            **base_payload,
            "producers": {
                "status": "complete",
                "reasons": [],
                "items": [{**base_payload["producers"]["items"][0], "matchRole": {"bad": 1}}],
            },
        },
        {
            **base_payload,
            "status": "partial",
            "reason": "bad unhashable cand category",
            "readers": {"status": "partial", "reasons": ["bad"], "items": []},
            "unresolvedCandidates": [
                {
                    "uri": src_uri,
                    "range": valid_range,
                    "expression": "c.(k)",
                    "category": ["reader"],
                    "kind": "dynamic_field",
                    "reason": "bad",
                }
            ],
        },
        {
            **base_payload,
            "status": "partial",
            "reason": "bad unhashable cand kind",
            "readers": {"status": "partial", "reasons": ["bad"], "items": []},
            "unresolvedCandidates": [
                {
                    "uri": src_uri,
                    "range": valid_range,
                    "expression": "c.(k)",
                    "category": "reader",
                    "kind": {"bad": 1},
                    "reason": "bad",
                }
            ],
        },
    ]
    for bad in bad_payloads:
        mock_server.send_request.return_value = bad
        with pytest.raises(SolidLSPException, match="Invalid matlab/fieldPathUsagesWithStatus response"):
            ls.request_field_path_usages_with_status("cfg.m", 1, 2)


def test_outgoing_calls_capability_negotiation_and_guards(tmp_path: pathlib.Path) -> None:
    # 1. Valid v1 negotiation enables outgoing calls
    ls, mock_server, _ = _start_mock_matlab_server(
        tmp_path,
        {
            "textDocumentSync": 1,
            "experimental": {
                "matlabCallHierarchy": {"version": 1, "supportsOutgoingCallsStatus": True},
            },
        },
    )
    assert ls._supports_outgoing_calls() is True
    assert ls.supports_outgoing_calls_for_server() is True

    # 2. Restarting against stock server resets _server_supports_outgoing_calls to False
    mock_server.send.initialize.return_value = {"capabilities": {"textDocumentSync": 1}}
    ls._start_server()
    assert ls._supports_outgoing_calls() is False
    assert ls.supports_outgoing_calls_for_server() is False
    unsupported = ls.request_outgoing_calls_with_status("foo.m", 0, 0)
    assert unsupported.status == "unsupported"
    assert "matlabCallHierarchy" in (unsupported.reason or "")
    mock_server.send_request.assert_not_called()

    # Pre-start server_started=False must raise SolidLSPException BEFORE capability checks
    ls.server_started = False
    with pytest.raises(SolidLSPException, match="Language Server not started"):
        ls.request_outgoing_calls_with_status("foo.m", 0, 0)
    ls.server_started = True

    # 3. Invalid capability versions / flags must not negotiate
    for bad_cap in (
        {"version": 2, "supportsOutgoingCallsStatus": True},
        {"version": True, "supportsOutgoingCallsStatus": True},
        {"version": 1, "supportsOutgoingCallsStatus": False},
        {"version": 1},
    ):
        ls_bad, _, _ = _start_mock_matlab_server(
            tmp_path,
            {"textDocumentSync": 1, "experimental": {"matlabCallHierarchy": bad_cap}},
        )
        assert ls_bad._supports_outgoing_calls() is False, bad_cap

    # 4. Outgoing calls still work with index_workspace=False (targeted on-demand resolution)
    ls_no_idx, mock_no_idx, _ = _start_mock_matlab_server(
        tmp_path,
        {
            "textDocumentSync": 1,
            "experimental": {"matlabCallHierarchy": {"version": 1, "supportsOutgoingCallsStatus": True}},
        },
        custom_settings={"index_workspace": False},
    )
    assert ls_no_idx._supports_outgoing_calls() is True
    assert ls_no_idx.supports_outgoing_calls_for_server() is True
    from contextlib import nullcontext

    repo_root = pathlib.Path(ls_no_idx.repository_root_path)
    caller_file = repo_root / "foo.m"
    caller_file.write_text("function foo()\nend\n", encoding="utf-8")
    cast(Any, ls_no_idx).open_file = Mock(return_value=nullcontext())
    cast(Any, ls_no_idx).is_ignored_path = Mock(return_value=False)
    valid_range = {"start": {"line": 0, "character": 0}, "end": {"line": 1, "character": 3}}
    mock_no_idx.send_request.return_value = {
        "status": "complete",
        "analysisScope": "targeted_depth_one",
        "caller": {
            "uri": caller_file.as_uri(),
            "name": "foo",
            "qualifiedName": "foo",
            "kind": "function",
            "range": valid_range,
            "selectionRange": {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 12}},
        },
        "workspaceCallees": [],
        "externalCallees": [],
        "unresolvedCalls": [],
    }
    res_no_idx = ls_no_idx.request_outgoing_calls_with_status("foo.m", 0, 9)
    assert res_no_idx.status == "complete"
    assert res_no_idx.caller is not None and res_no_idx.caller.qualified_name == "foo"


def test_outgoing_calls_response_validation_and_containment(tmp_path: pathlib.Path) -> None:
    ls, mock_server, _ = _start_mock_matlab_server(
        tmp_path,
        {
            "textDocumentSync": 1,
            "experimental": {"matlabCallHierarchy": {"version": 1, "supportsOutgoingCallsStatus": True}},
        },
        ignored_paths=["ignored/**"],
    )
    repo_root = pathlib.Path(ls.repository_root_path)
    caller_file = repo_root / "caller.m"
    helper_file = repo_root / "helper.m"
    ignored_dir = repo_root / "ignored"
    ignored_dir.mkdir(exist_ok=True)
    ignored_file = ignored_dir / "secret.m"
    outside_file = tmp_path / "outside.m"
    for f in (caller_file, helper_file, ignored_file, outside_file):
        f.write_text("function f()\nend\n", encoding="utf-8")

    from contextlib import nullcontext

    ls_any = cast(Any, ls)
    ls_any.open_file = Mock(return_value=nullcontext())
    ls_any.is_ignored_path = Mock(side_effect=lambda rel_path, **_kwargs: str(rel_path).replace("\\", "/").startswith("ignored/"))

    r0 = {"start": {"line": 0, "character": 0}, "end": {"line": 1, "character": 3}}
    r_sel = {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 15}}
    r_call = {"start": {"line": 1, "character": 4}, "end": {"line": 1, "character": 10}}

    base_payload: dict[str, Any] = {
        "status": "complete",
        "analysisScope": "targeted_depth_one",
        "caller": {
            "uri": caller_file.as_uri(),
            "name": "caller",
            "qualifiedName": "caller",
            "kind": "function",
            "range": r0,
            "selectionRange": r_sel,
        },
        "workspaceCallees": [
            {
                "uri": helper_file.as_uri(),
                "name": "helper",
                "qualifiedName": "helper",
                "kind": "function",
                "range": r0,
                "selectionRange": r_sel,
                "edgeKinds": ["direct_call"],
                "isVirtualDispatch": False,
                "fromRanges": [r_call],
                "expressions": ["helper"],
            }
        ],
        "externalCallees": [
            {
                "qualifiedName": "zeros",
                "kind": "builtin",
                "uri": outside_file.as_uri(),
                "fsPath": str(outside_file),
                "edgeKinds": ["direct_call"],
                "isVirtualDispatch": False,
                "fromRanges": [r_call],
                "expressions": ["zeros"],
            }
        ],
        "unresolvedCalls": [],
    }

    # 1. Valid complete response preserves workspace callee AND external callee (outside repo)
    mock_server.send_request.return_value = base_payload
    res = ls.request_outgoing_calls_with_status("caller.m", 0, 9)
    assert res.status == "complete"
    assert res.reason is None
    assert len(res.workspace_callees) == 1
    assert res.workspace_callees[0].relative_path == "helper.m"
    assert len(res.external_callees) == 1
    assert res.external_callees[0].qualified_name == "zeros"
    assert res.dropped_locations == []

    # 2. Workspace callee in ignored/ or outside repo is filtered and downgrades complete -> partial
    mock_server.send_request.return_value = {
        **base_payload,
        "workspaceCallees": [
            base_payload["workspaceCallees"][0],
            {**base_payload["workspaceCallees"][0], "uri": ignored_file.as_uri(), "name": "secret", "qualifiedName": "secret"},
        ],
    }
    res_drop = ls.request_outgoing_calls_with_status("caller.m", 0, 9)
    assert res_drop.status == "partial"
    assert len(res_drop.workspace_callees) == 1
    assert len(res_drop.dropped_locations) == 1
    assert "Filtered out 1 workspace callee" in (res_drop.reason or "")

    # 3. Dropped caller returns unsupported
    mock_server.send_request.return_value = {
        **base_payload,
        "caller": {**base_payload["caller"], "uri": outside_file.as_uri()},
    }
    res_caller_drop = ls.request_outgoing_calls_with_status("caller.m", 0, 9)
    assert res_caller_drop.status == "unsupported"
    assert "Caller location was filtered out" in (res_caller_drop.reason or "")

    # 4. Malformed payloads raise SolidLSPException
    bad_payloads: list[Any] = [
        None,
        "not_a_dict",
        {**base_payload, "status": "bogus"},
        {**base_payload, "analysisScope": "wrong"},
        {**base_payload, "status": "complete", "reason": "not allowed"},
        {**base_payload, "status": "partial"},
        {**base_payload, "status": "partial", "reason": "missing unresolved", "unresolvedCalls": []},
        {**base_payload, "status": "unsupported", "reason": "has callee"},
        {
            **base_payload,
            "workspaceCallees": [{**base_payload["workspaceCallees"][0], "edgeKinds": ["invalid_edge"]}],
        },
        {
            **base_payload,
            "workspaceCallees": [{**base_payload["workspaceCallees"][0], "isVirtualDispatch": 1}],
        },
        {
            **base_payload,
            "workspaceCallees": [{**base_payload["workspaceCallees"][0], "fromRanges": []}],
        },
    ]
    for bad in bad_payloads:
        mock_server.send_request.return_value = bad
        with pytest.raises(SolidLSPException, match="Invalid matlab/outgoingCallsWithStatus response"):
            ls.request_outgoing_calls_with_status("caller.m", 0, 9)


def test_wave11_workspace_symbols_capability_negotiation_and_fallbacks(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Wave 11: verify workspaceSymbolProvider + experimental.matlabWorkspaceSymbols v1 negotiation,
    ContentModified retry/fallback, multi-root additional-folder scoping, prefix collision, and symlink/junction checks.
    """
    from unittest.mock import MagicMock

    from solidlsp import ls_types
    from solidlsp.lsp_protocol_handler.lsp_types import LSPErrorCodes
    from solidlsp.lsp_protocol_handler.server import LSPError

    indexed_root = tmp_path / "src"
    overlapping_sibling = tmp_path / "src-old"
    additional_root = tmp_path / "extra"
    ignored_dir = indexed_root / "ignored"
    outside_dir = tmp_path.parent / "outside_wave11"
    for d in (indexed_root, overlapping_sibling, additional_root, ignored_dir, outside_dir):
        d.mkdir(parents=True, exist_ok=True)

    valid_file = indexed_root / "+aa" / "compile.m"
    valid_file.parent.mkdir(parents=True, exist_ok=True)
    valid_file.write_text("function compile()\nend\n", encoding="utf-8")
    sibling_file = overlapping_sibling / "shadow.m"
    sibling_file.write_text("function shadow()\nend\n", encoding="utf-8")
    additional_file = additional_root / "helper.m"
    additional_file.write_text("function helper()\nend\n", encoding="utf-8")
    ignored_file = ignored_dir / "skip.m"
    ignored_file.write_text("function skip()\nend\n", encoding="utf-8")
    symlink_file = indexed_root / "linked.m"
    symlink_file.write_text("function linked()\nend\n", encoding="utf-8")

    ls = MatlabLanguageServer.__new__(MatlabLanguageServer)
    ls.repository_root_path = str(tmp_path)
    ls.server_started = True
    ls.config = MagicMock()
    ls.config.is_project_trusted = False
    ls._abs_workspace_folders_indexed = [str(indexed_root)]
    ls._abs_workspace_folders_additional = [str(additional_root)]
    ls._abs_workspace_folders_all = [str(indexed_root), str(additional_root)]
    ls.is_ignored_path = lambda rel, **kwargs: "ignored" in rel.replace("\\", "/").split("/")
    mock_server = MagicMock()
    ls.server = mock_server

    # 1. Capability gating
    ls._server_supports_workspace_symbols = False
    ls._index_workspace_enabled = True
    assert ls.supports_workspace_symbols_narrowing() is False
    assert ls.request_workspace_symbols_with_status("compile").status == "unsupported"

    ls._server_supports_workspace_symbols = True
    ls._index_workspace_enabled = False
    assert ls.supports_workspace_symbols_narrowing() is False
    assert ls.request_workspace_symbols_with_status("compile").status == "unsupported"
    assert ls._get_wait_time_for_cross_file_referencing() == 0.0

    ls._index_workspace_enabled = True
    assert ls.supports_workspace_symbols_narrowing() is True

    r0 = {"start": {"line": 0, "character": 0}, "end": {"line": 1, "character": 3}}
    r_sel = {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 16}}

    def make_entry(p: pathlib.Path, name: str, qname: str | None = None) -> dict[str, Any]:
        e: dict[str, Any] = {
            "uri": p.as_uri(),
            "name": name,
            "namePath": name,
            "containerName": "",
            "kind": int(ls_types.SymbolKind.Function),
            "range": r0,
            "selectionRange": r_sel,
            "isPrototype": False,
            "hasConcreteSibling": False,
            "isPrivateFolder": False,
        }
        if qname is not None:
            e["qualifiedName"] = qname
        return e

    # 2. ContentModified retries once and succeeds; additional-root-only file is excluded WITHOUT partial/unexpected drops
    cm_err = SolidLSPException("stale", cause=LSPError(LSPErrorCodes.ContentModified, "changed"))
    mock_server.send_request.side_effect = [
        cm_err,
        {
            "status": "complete",
            "workspaceScope": "closed_world_indexed_workspace",
            "symbols": [
                make_entry(valid_file, "compile", "aa.compile"),
                make_entry(additional_file, "helper"),
            ],
            "failedFiles": [],
            "skippedFiles": [],
        },
    ]
    res_ok = ls.request_workspace_symbols_with_status("aa.compile")
    assert res_ok.status == "complete"
    assert res_ok.has_unexpected_drops is False
    assert len(res_ok.symbols) == 1
    assert res_ok.symbols[0].name == "compile"
    assert res_ok.symbols[0].qualified_name == "aa.compile"
    assert res_ok.symbols[0].relative_path is not None and res_ok.symbols[0].relative_path.replace("\\", "/") == "src/+aa/compile.m"

    # 3. Terminal ContentModified or timeout translates cleanly to partial fallback (never raises)
    mock_server.send_request.side_effect = [cm_err, cm_err]
    res_cm = ls.request_workspace_symbols_with_status("compile")
    assert res_cm.status == "partial"

    mock_server.send_request.side_effect = TimeoutError("timed out")
    res_timeout = ls.request_workspace_symbols_with_status("compile")
    assert res_timeout.status == "partial"

    # 4. Overlapping prefix folder (`src-old` vs `src`) MUST NOT pass `src` containment -> unexpected drop -> partial fallback
    mock_server.send_request.side_effect = None
    mock_server.send_request.return_value = {
        "status": "complete",
        "workspaceScope": "closed_world_indexed_workspace",
        "symbols": [make_entry(valid_file, "compile", "aa.compile"), make_entry(sibling_file, "shadow")],
        "failedFiles": [],
        "skippedFiles": [],
    }
    res_overlap = ls.request_workspace_symbols_with_status("compile")
    assert res_overlap.status == "partial"
    assert res_overlap.has_unexpected_drops is True
    assert len(res_overlap.dropped_locations) == 1

    # 5. Ignored path triggers unexpected drop -> partial fallback
    mock_server.send_request.return_value = {
        "status": "complete",
        "workspaceScope": "closed_world_indexed_workspace",
        "symbols": [make_entry(ignored_file, "skip")],
        "failedFiles": [],
        "skippedFiles": [],
    }
    res_ign = ls.request_workspace_symbols_with_status("skip")
    assert res_ign.status == "partial"
    assert res_ign.has_unexpected_drops is True

    # 6. Untrusted symlink / Windows junction triggers unexpected drop -> partial fallback
    import solidlsp.language_servers.matlab_language_server as mls_mod

    monkeypatch.setattr(mls_mod, "is_symlink_or_junction", lambda p: str(p).endswith("linked.m"))
    mock_server.send_request.return_value = {
        "status": "complete",
        "workspaceScope": "closed_world_indexed_workspace",
        "symbols": [make_entry(symlink_file, "linked")],
        "failedFiles": [],
        "skippedFiles": [],
    }
    res_link = ls.request_workspace_symbols_with_status("linked")
    assert res_link.status == "partial"
    assert res_link.has_unexpected_drops is True
