"""Behavioral tests for source-bound navigation capture, verification, and stale-source rejection."""

from __future__ import annotations

import hashlib
import pathlib
import pickle
import threading
from typing import Any, cast
from unittest.mock import Mock

import pytest

from serena.repl.api.lsp_api import LspApi
from serena.symbol import (
    LanguageServerSymbol,
    LanguageServerSymbolRetriever,
    ReferenceInLanguageServerSymbol,
    ReferencingLanguageServerSymbolsResult,
)
from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer
from solidlsp.ls_config import LanguageServerConfig, LanguageServerId
from solidlsp.ls_exceptions import SolidLSPException, StaleSymbolSourceError
from solidlsp.lsp_protocol_handler.lsp_types import LSPErrorCodes, SymbolKind
from solidlsp.lsp_protocol_handler.server import LSPError
from solidlsp.navigation import (
    AuthoritativeReferenceOccurrence,
    AuthoritativeReferencesResult,
    NavigationEntity,
    NavigationPosition,
    NavigationRange,
)
from solidlsp.settings import SolidLSPSettings
from solidlsp.symbol_source import DiskSourceEvidence, SymbolSourceSnapshot, SymbolSourceVerifier


def test_find_declaration_rejects_stale_source_when_replacement_identifier_occupies_same_coordinate(
    tmp_path: pathlib.Path,
) -> None:
    """N04: Editing the file after regex capture so another valid identifier sits at the same coordinate must fail stale."""
    root = tmp_path / "repo"
    root.mkdir()
    caller_path = root / "stale_caller.m"
    alpha_path = root / "alpha.m"
    beta_path = root / "beta_.m"

    caller_before = "function out = stale_caller()\n    out = alpha();\nend\n"
    caller_after = "function out = stale_caller()\n    out = beta_();\nend\n"
    alpha_src = "function y = alpha()\n    y = 1;\nend\n"
    beta_src = "function y = beta_()\n    y = 2;\nend\n"

    caller_path.write_text(caller_before, encoding="utf-8")
    alpha_path.write_text(alpha_src, encoding="utf-8")
    beta_path.write_text(beta_src, encoding="utf-8")

    # Stand up a real MatlabLanguageServer with a controlled transport seam that mutates stale_caller.m
    # right when the definition request is sent, simulating an intervening disk edit after regex capture.
    ls = object.__new__(MatlabLanguageServer)
    ls_any = cast(Any, ls)
    ls.repository_root_path = str(root)
    ls._abs_workspace_folders_all = [str(root.resolve())]
    ls.config = LanguageServerConfig(ls_id=LanguageServerId.MATLAB, ignored_paths=[])
    ls._custom_settings = SolidLSPSettings.CustomLSSettings({})
    ls._protocol_session = MatlabLanguageServer._MatlabAnalysisProtocolSession(
        version=MatlabLanguageServer._MatlabAnalysisProtocolSession.PROTOCOL_VERSION,
        index_workspace=True,
    )
    ls.server_started = True
    ls._has_waited_for_cross_file_references = True
    ls.open_file_buffers = {}
    ls._open_file_buffers_lock = __import__("threading").Lock()
    ls._is_path_ignored_fn = lambda _p: False
    ls.is_ignored_path = Mock(return_value=False)
    ls._encoding = "utf-8"

    sent_requests: list[tuple[str, dict[str, Any]]] = []

    def fake_send_request(method: str, params: dict[str, Any]) -> Any:
        sent_requests.append((method, params))
        # Simulate intervening disk edit placing `beta_` at the exact coordinate [1, 10] where `alpha` was matched
        caller_path.write_text(caller_after, encoding="utf-8")
        if method == "matlab/definitionWithStatus":
            # A v6 server receiving a bound target rejects stale source with ContentModified.
            # An unbound legacy request has no source proof, so the server blindly resolves `beta_` at (1, 10)!
            if "target" in params and isinstance(params["target"], dict) and "source" in params["target"]:
                raise SolidLSPException(
                    "Bound definition input source is stale",
                    cause=LSPError(LSPErrorCodes.ContentModified, "Bound input source digest mismatch"),
                )
            return {
                "status": "resolved",
                "locations": [
                    {
                        "uri": beta_path.as_uri(),
                        "range": {"start": {"line": 0, "character": 13}, "end": {"line": 0, "character": 18}},
                    }
                ],
            }
        raise AssertionError(f"Unexpected request: {method}")

    ls.server = Mock()
    ls.server.send_request.side_effect = fake_send_request
    ls_any.request_document_symbols = Mock(
        return_value=Mock(
            iter_symbols=lambda: iter(
                [
                    {
                        "name": "beta_",
                        "kind": SymbolKind.Function,
                        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 2, "character": 3}},
                        "selectionRange": {"start": {"line": 0, "character": 13}, "end": {"line": 0, "character": 18}},
                        "location": {
                            "uri": beta_path.as_uri(),
                            "range": {"start": {"line": 0, "character": 0}, "end": {"line": 2, "character": 3}},
                            "absolutePath": str(beta_path),
                            "relativePath": "beta_.m",
                        },
                        "children": [],
                    }
                ]
            )
        )
    )

    def _open_file(rel_path: str) -> Any:
        return __import__("contextlib").nullcontext(
            Mock(
                uri=(root / rel_path).as_uri(),
                contents=(root / rel_path).read_text(encoding="utf-8"),
                version=0,
            )
        )

    ls_any.open_file = _open_file

    mock_ls_manager = Mock()
    mock_ls_manager.get_language_server.return_value = ls
    mock_project = Mock()
    mock_project.project_root = str(root)
    mock_project.get_language_server_manager_or_raise.return_value = mock_ls_manager
    mock_project.validate_relative_path = Mock()
    mock_project.ls_sync_file_system_changes = Mock()

    retriever = LanguageServerSymbolRetriever(mock_project)
    api = object.__new__(LspApi)
    api_any = cast(Any, api)
    api_any._get_project = Mock(return_value=mock_project)
    api_any._create_symbol_retriever = Mock(return_value=retriever)
    api_any._agent = Mock()
    api_any._agent.serena_config.default_max_tool_answer_chars = 10_000

    with pytest.raises((StaleSymbolSourceError, SolidLSPException)) as exc_info:
        api.find_declaration("stale_caller.m", r"out = (alpha)\(\)")

    if isinstance(exc_info.value, SolidLSPException):
        assert isinstance(exc_info.value.cause, LSPError)
        assert exc_info.value.cause.code == LSPErrorCodes.ContentModified
    assert len(sent_requests) == 1
    assert sent_requests[0][0] == "matlab/definitionWithStatus"


def _make_stub_matlab_ls(root: pathlib.Path) -> MatlabLanguageServer:
    ls = object.__new__(MatlabLanguageServer)
    ls.repository_root_path = str(root)
    ls._abs_workspace_folders_all = [str(root.resolve())]
    ls.config = LanguageServerConfig(ls_id=LanguageServerId.MATLAB, ignored_paths=[])
    ls._custom_settings = SolidLSPSettings.CustomLSSettings({})
    ls._protocol_session = MatlabLanguageServer._MatlabAnalysisProtocolSession(
        version=MatlabLanguageServer._MatlabAnalysisProtocolSession.PROTOCOL_VERSION,
        index_workspace=True,
    )
    ls.server_started = True
    ls._has_waited_for_cross_file_references = True
    ls.open_file_buffers = {}
    ls._open_file_buffers_lock = threading.Lock()
    ls._is_path_ignored_fn = lambda _p: False
    ls.is_ignored_path = Mock(return_value=False)
    ls._encoding = "utf-8"
    return ls


def _disk_snapshot(root: pathlib.Path, rel_path: str) -> SymbolSourceSnapshot:
    abs_path = root / rel_path
    digest = hashlib.sha256(abs_path.read_bytes()).hexdigest()
    return SymbolSourceSnapshot(
        uri=abs_path.as_uri(),
        absolute_path=str(abs_path),
        relative_path=rel_path,
        evidence=DiskSourceEvidence(raw_byte_sha256=digest),
    )


def test_n06_stale_containing_symbol_bounds_rejected_before_regex_matching(tmp_path: pathlib.Path) -> None:
    """N06: Changing a container file after container selection must fail StaleSymbolSourceError rather than applying old bounds."""
    root = tmp_path / "repo"
    root.mkdir()
    src_path = root / "container.m"
    src_v1 = "function y = outer()\n    y = alpha();\nend\n"
    src_v2 = "% inserted line\n% inserted line 2\nfunction y = outer()\n    y = beta_();\nend\n"
    src_path.write_bytes(src_v1.encode("utf-8"))
    snap_v1 = _disk_snapshot(root, "container.m")

    ls = _make_stub_matlab_ls(root)
    ls.server = Mock()
    mock_ls_manager = Mock()
    mock_ls_manager.get_language_server.return_value = ls
    mock_project = Mock()
    mock_project.project_root = str(root)
    mock_project.get_language_server_manager_or_raise.return_value = mock_ls_manager
    mock_project.validate_relative_path = Mock()
    mock_project.ls_sync_file_system_changes = Mock()

    container_symbol = LanguageServerSymbol(
        {
            "name": "outer",
            "kind": SymbolKind.Function,
            "range": {"start": {"line": 0, "character": 0}, "end": {"line": 2, "character": 3}},
            "selectionRange": {"start": {"line": 0, "character": 13}, "end": {"line": 0, "character": 18}},
            "location": {
                "uri": src_path.as_uri(),
                "range": {"start": {"line": 0, "character": 0}, "end": {"line": 2, "character": 3}},
                "absolutePath": str(src_path),
                "relativePath": "container.m",
            },
            "source_snapshot": snap_v1,
            "children": [],
        }
    )

    retriever = LanguageServerSymbolRetriever(mock_project)

    def _find_unique_then_mutate(*_args: Any, **_kwargs: Any) -> LanguageServerSymbol:
        src_path.write_bytes(src_v2.encode("utf-8"))
        return container_symbol

    retriever.find_unique = Mock(side_effect=_find_unique_then_mutate)  # type: ignore[method-assign]

    api = object.__new__(LspApi)
    api_any = cast(Any, api)
    api_any._get_project = Mock(return_value=mock_project)
    api_any._create_symbol_retriever = Mock(return_value=retriever)
    api_any._agent = Mock()
    api_any._agent.serena_config.default_max_tool_answer_chars = 10_000

    with pytest.raises(StaleSymbolSourceError):
        api.find_declaration("container.m", r"y = (alpha)\(\)", containing_symbol_name_path="outer")

    ls.server.send_request.assert_not_called()


def test_n19_stale_reference_snippet_fails_closed_instead_of_displaying_newer_text(tmp_path: pathlib.Path) -> None:
    """N19: Modifying the file after a reference response must fail closed with StaleSymbolSourceError when building snippets."""
    root = tmp_path / "repo"
    root.mkdir()
    caller_path = root / "caller.m"
    caller_v1 = "function y = caller()\n    y = old_call();\nend\n"
    caller_v2 = "function y = caller()\n    y = NEW_TEXT_MUST_NOT_APPEAR();\nend\n"
    caller_path.write_bytes(caller_v1.encode("utf-8"))
    snap_v1 = _disk_snapshot(root, "caller.m")

    ls = _make_stub_matlab_ls(root)
    mock_ls_manager = Mock()
    mock_ls_manager.get_language_server.return_value = ls
    mock_project = Mock()
    mock_project.project_root = str(root)
    mock_project.get_language_server_manager_or_raise.return_value = mock_ls_manager
    mock_project.read_file = Mock(side_effect=lambda rel: (root / rel).read_text(encoding="utf-8"))

    owner_sym = LanguageServerSymbol(
        {
            "name": "caller",
            "kind": SymbolKind.Function,
            "range": {"start": {"line": 0, "character": 0}, "end": {"line": 2, "character": 3}},
            "selectionRange": {"start": {"line": 0, "character": 13}, "end": {"line": 0, "character": 19}},
            "location": {
                "uri": caller_path.as_uri(),
                "range": {"start": {"line": 0, "character": 0}, "end": {"line": 2, "character": 3}},
                "absolutePath": str(caller_path),
                "relativePath": "caller.m",
            },
            "source_snapshot": snap_v1,
            "children": [],
        }
    )
    ref = ReferenceInLanguageServerSymbol(symbol=owner_sym, line=1, character=8, source_snapshot=snap_v1)

    api = object.__new__(LspApi)
    api_any = cast(Any, api)
    api_any._get_project = Mock(return_value=mock_project)

    # Matching source succeeds and returns verified lines
    ok_snippet = api._retrieve_content_around_reference(ref)
    assert "old_call" in ok_snippet

    # Mutate file on disk -> snippet retrieval MUST raise StaleSymbolSourceError, never show NEW_TEXT_MUST_NOT_APPEAR
    caller_path.write_bytes(caller_v2.encode("utf-8"))
    with pytest.raises(StaleSymbolSourceError):
        api._retrieve_content_around_reference(ref)


def test_n20_symbol_diagnostics_uses_authoritative_owners_and_verifies_source_before_and_after(tmp_path: pathlib.Path) -> None:
    """N20: Symbol diagnostics preserve verified target proof, use authoritative script/section owners without remapping, and re-verify after diagnostic retrieval."""
    root = tmp_path / "repo"
    root.mkdir()
    callee_path = root / "callee.m"
    script_path = root / "run_demo.m"
    callee_src = "function y = callee(x)\n    y = x + 1;\nend\n"
    script_src = "%% Demo Section\ny = callee(1);\n"
    callee_path.write_bytes(callee_src.encode("utf-8"))
    script_path.write_bytes(script_src.encode("utf-8"))
    callee_snap = _disk_snapshot(root, "callee.m")
    script_snap = _disk_snapshot(root, "run_demo.m")

    target_entity = NavigationEntity(
        id="e0",
        entity_kind="symbol",
        uri=callee_path.as_uri(),
        relative_path="callee.m",
        absolute_path=str(callee_path),
        name="callee",
        name_path="callee",
        container_name="",
        symbol_kind=SymbolKind.Function,
        range=NavigationRange(start=NavigationPosition(line=0, character=0), end=NavigationPosition(line=2, character=3)),
        selection_range=NavigationRange(start=NavigationPosition(line=0, character=13), end=NavigationPosition(line=0, character=19)),
        source_snapshot=callee_snap,
    )
    section_owner = NavigationEntity(
        id="e1",
        entity_kind="section",
        uri=script_path.as_uri(),
        relative_path="run_demo.m",
        absolute_path=str(script_path),
        name="Demo Section",
        name_path="Demo Section",
        container_name="",
        symbol_kind=SymbolKind.Module,
        range=NavigationRange(start=NavigationPosition(line=0, character=0), end=NavigationPosition(line=1, character=14)),
        selection_range=NavigationRange(start=NavigationPosition(line=0, character=0), end=NavigationPosition(line=1, character=14)),
        source_snapshot=script_snap,
    )
    auth_refs = AuthoritativeReferencesResult(
        status="complete",
        target=target_entity,
        symbol_scope="workspace",
        occurrences=(
            AuthoritativeReferenceOccurrence(
                uri=script_path.as_uri(),
                relative_path="run_demo.m",
                absolute_path=str(script_path),
                range=NavigationRange(start=NavigationPosition(line=1, character=4), end=NavigationPosition(line=1, character=10)),
                source_kind="identifier",
                is_declaration=False,
                source_snapshot=script_snap,
                owner=section_owner,
            ),
        ),
    )

    ls = _make_stub_matlab_ls(root)
    nav = ls.get_authoritative_navigation()
    nav.resolve_references = Mock(return_value=auth_refs)  # type: ignore[method-assign]

    mock_ls_manager = Mock()
    mock_ls_manager.get_language_server.return_value = ls
    mock_project = Mock()
    mock_project.project_root = str(root)
    mock_project.get_language_server_manager_or_raise.return_value = mock_ls_manager

    retriever = LanguageServerSymbolRetriever(mock_project)
    # Must NOT remap authoritative owners via find_diagnostic_owner_symbol!
    mock_find_owner = Mock(side_effect=AssertionError("Must not remap authoritative reference owners"))
    retriever.find_diagnostic_owner_symbol = mock_find_owner  # type: ignore[method-assign]
    retriever.find_unique = Mock(return_value=LanguageServerSymbol(target_entity.to_unified_symbol()))  # type: ignore[method-assign]

    fake_diag: Any = {
        "range": {"start": {"line": 1, "character": 4}, "end": {"line": 1, "character": 10}},
        "severity": 2,
        "message": "Section diagnostic",
    }

    def _fake_file_diags(relative_file_path: str, **_kwargs: Any) -> list[Any]:
        return [fake_diag] if relative_file_path == "run_demo.m" else []

    retriever.get_file_diagnostics = Mock(side_effect=_fake_file_diags)  # type: ignore[method-assign]

    diags = retriever.get_symbol_diagnostics("callee", reference_file="callee.m", check_symbol_references=True)
    owner_names = {sym.name for sym in diags.keys()}
    assert owner_names == {"Demo Section"}
    mock_find_owner.assert_not_called()

    # Now mutate run_demo.m DURING get_file_diagnostics -> post-retrieval check MUST fail StaleSymbolSourceError!
    def _mutating_file_diags(relative_file_path: str, **_kwargs: Any) -> list[Any]:
        if relative_file_path == "run_demo.m":
            script_path.write_bytes(b"%% Mutated Section\ny = other();\n")
            return [fake_diag]
        return []

    retriever.get_file_diagnostics = Mock(side_effect=_mutating_file_diags)  # type: ignore[method-assign]
    with pytest.raises(StaleSymbolSourceError):
        retriever.get_symbol_diagnostics("callee", reference_file="callee.m", check_symbol_references=True)


def test_n23_pickled_facade_and_reference_results_preserve_source_evidence(tmp_path: pathlib.Path) -> None:
    """N23: Returned facade/symbol/reference results are eager, picklable, and retain source_snapshot for later verification."""
    root = tmp_path / "repo"
    root.mkdir()
    f = root / "foo.m"
    f.write_bytes(b"function y = foo()\n    y = 1;\nend\n")
    snap = _disk_snapshot(root, "foo.m")

    sym = LanguageServerSymbol(
        {
            "name": "foo",
            "kind": SymbolKind.Function,
            "range": {"start": {"line": 0, "character": 0}, "end": {"line": 2, "character": 3}},
            "selectionRange": {"start": {"line": 0, "character": 13}, "end": {"line": 0, "character": 16}},
            "location": {
                "uri": f.as_uri(),
                "range": {"start": {"line": 0, "character": 0}, "end": {"line": 2, "character": 3}},
                "absolutePath": str(f),
                "relativePath": "foo.m",
            },
            "source_snapshot": snap,
            "children": [],
        }
    )
    ref = ReferenceInLanguageServerSymbol(symbol=sym, line=1, character=4, source_snapshot=snap)
    res = ReferencingLanguageServerSymbolsResult(references=[ref], status="partial", reason="1 failed file", failed_files=["bad.m"])

    unpickled_res: ReferencingLanguageServerSymbolsResult = pickle.loads(pickle.dumps(res))
    assert unpickled_res.status == "partial"
    assert unpickled_res.failed_files == ["bad.m"]
    assert len(unpickled_res.references) == 1
    assert unpickled_res.references[0].source_snapshot == snap
    assert unpickled_res.references[0].symbol.source_snapshot == snap

    # Verify later source verification works on unpickled snapshot, and fails closed after disk mutation
    SymbolSourceVerifier.read_verified_source(unpickled_res.references[0].source_snapshot, open_buffer=None)
    f.write_bytes(b"function y = foo()\n    y = 999;\nend\n")
    with pytest.raises(StaleSymbolSourceError):
        SymbolSourceVerifier.read_verified_source(unpickled_res.references[0].source_snapshot, open_buffer=None)
