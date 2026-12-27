"""Behavioral tests for source-bound navigation capture, verification, and stale-source rejection."""

from __future__ import annotations

import hashlib
import os
import pathlib
import pickle
import threading
from typing import Any, cast
from unittest.mock import Mock

import pytest

from serena.repl.api.lsp_api import LspApi
from serena.symbol import (
    LanguageServerSymbol,
    LanguageServerSymbolLocation,
    LanguageServerSymbolRetriever,
    ReferenceInLanguageServerSymbol,
    ReferencingLanguageServerSymbolsResult,
)
from solidlsp.field_analysis import FieldCoverageCause, FieldPathUnresolvedCandidate
from solidlsp.language_servers.matlab_language_server import MATLAB_ANALYSIS_PROTOCOL_VERSION, MatlabLanguageServer
from solidlsp.ls import LSPFileBuffer
from solidlsp.ls_config import LanguageServerConfig, LanguageServerId
from solidlsp.ls_exceptions import SolidLSPException, StaleSymbolSourceError
from solidlsp.lsp_protocol_handler.lsp_types import LSPErrorCodes, SymbolKind
from solidlsp.lsp_protocol_handler.server import LSPError
from solidlsp.navigation import (
    AuthoritativeImplementationsResult,
    AuthoritativeReferenceOccurrence,
    AuthoritativeReferencesResult,
    BoundPositionTarget,
    NavigationEntity,
    NavigationHierarchyCycle,
    NavigationPosition,
    NavigationRange,
    NavigationUnresolvedCandidate,
    NavigationUnresolvedSuperclass,
    ReferenceCoverage,
)
from solidlsp.settings import SolidLSPSettings
from solidlsp.symbol_source import DiskSourceEvidence, OpenSourceEvidence, SymbolSourceSnapshot, SymbolSourceVerifier, VerifiedSourceView
from solidlsp.test_impact import (
    AuthoritativeTestImpactGap,
    AuthoritativeTestImpactResult,
    AuthoritativeTestImpactSelection,
)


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
        version=MATLAB_ANALYSIS_PROTOCOL_VERSION,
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
    ls.language_id = "matlab"
    ls.repository_root_path = str(root)
    ls._abs_workspace_folders_all = [str(root.resolve())]
    ls.config = LanguageServerConfig(ls_id=LanguageServerId.MATLAB, ignored_paths=[])
    ls._custom_settings = SolidLSPSettings.CustomLSSettings({})
    ls._protocol_session = MatlabLanguageServer._MatlabAnalysisProtocolSession(
        version=MATLAB_ANALYSIS_PROTOCOL_VERSION,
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


def test_local_buffer_uses_disk_evidence_for_field_analysis_until_did_open(tmp_path: pathlib.Path) -> None:
    """Only a document open in the language server can supply an open source record."""
    path = tmp_path / "cfg.m"
    raw = b"cfg.a = 1;\r\n"
    path.write_bytes(raw)
    ls = _make_stub_matlab_ls(tmp_path)
    transport = Mock()
    ls.server = transport
    nav = ls.get_authoritative_navigation()
    transport.send_request.return_value = {
        "outcome": "unsupported",
        "reason": "No tracked field.",
        "failedFiles": [],
        "skippedFiles": [],
    }

    with ls.open_file(path.name, open_in_ls=False) as buffer:
        snapshot, _ = nav.capture_source_view(path.name)
        target = BoundPositionTarget(source=snapshot, position=NavigationPosition(line=0, character=4))
        ls.request_field_path_usages_with_status(target)
        transport.send_request.assert_called_once_with(
            "matlab/fieldPathUsagesWithStatus",
            {
                "target": {
                    "kind": "position",
                    "source": {"uri": path.as_uri(), "lifecycleState": "closed", "rawByteSha256": hashlib.sha256(raw).hexdigest()},
                    "position": {"line": 0, "character": 4},
                }
            },
        )
        transport.notify.did_open_text_document.assert_not_called()
        assert ls.find_open_buffer_for_path(str(path)) is buffer
        assert SymbolSourceVerifier.verify_edit_buffer(snapshot, buffer).analysis_text == "cfg.a = 1;\n"

        buffer.ensure_open_in_ls()
        active_snapshot, _ = nav.capture_source_view(path.name)
        assert isinstance(active_snapshot.evidence, OpenSourceEvidence)
        assert active_snapshot.evidence.open_version == 0
        assert active_snapshot.evidence.text_utf8_sha256 == hashlib.sha256(b"cfg.a = 1;\n").hexdigest()
        transport.notify.did_open_text_document.assert_called_once()


def test_local_only_buffer_cannot_verify_a_previous_open_source(tmp_path: pathlib.Path) -> None:
    """A local read after didClose cannot restore a previously open document."""
    path = tmp_path / "cfg.m"
    path.write_bytes(b"cfg.a = 1;\n")
    ls = _make_stub_matlab_ls(tmp_path)
    ls.server = Mock()
    with ls.open_file(path.name):
        snapshot, _ = ls.get_authoritative_navigation().capture_source_view(path.name)
    with ls.open_file(path.name, open_in_ls=False) as local_buffer, pytest.raises(StaleSymbolSourceError):
        SymbolSourceVerifier.read_verified_source(snapshot, open_buffer=local_buffer)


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


def test_n19_stale_reference_snippet_fails_closed_instead_of_displaying_newer_text(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """N19: Use the verified text for all snippets in a result and reject stale text on the next request."""
    root = tmp_path / "repo"
    root.mkdir()
    caller_path = root / "caller.m"
    caller_v1 = "function y = caller()\n    a = old_call(1);\n    b = a + 1;\n    y = old_call(b);\nend\n"
    caller_v2 = "function y = caller()\n    y = NEW_TEXT_MUST_NOT_APPEAR();\nend\n"
    caller_path.write_bytes(caller_v1.encode("utf-8"))
    snap_v1 = _disk_snapshot(root, "caller.m")

    ls = _make_stub_matlab_ls(root)
    mock_ls_manager = Mock()
    mock_ls_manager.get_language_server.return_value = ls
    mock_project = Mock()
    mock_project.project_root = str(root)
    mock_project.get_language_server_manager_or_raise.return_value = mock_ls_manager

    owner_sym = LanguageServerSymbol(
        {
            "name": "caller",
            "kind": SymbolKind.Function,
            "range": {"start": {"line": 0, "character": 0}, "end": {"line": 4, "character": 3}},
            "selectionRange": {"start": {"line": 0, "character": 13}, "end": {"line": 0, "character": 19}},
            "location": {
                "uri": caller_path.as_uri(),
                "range": {"start": {"line": 0, "character": 0}, "end": {"line": 4, "character": 3}},
                "absolutePath": str(caller_path),
                "relativePath": "caller.m",
            },
            "source_snapshot": snap_v1,
            "children": [],
        }
    )
    references = [ReferenceInLanguageServerSymbol(symbol=owner_sym, line=line, character=8, source_snapshot=snap_v1) for line in (1, 3)]
    agent = Mock()
    agent.get_active_project_or_raise.return_value = mock_project
    agent.serena_config.default_max_tool_answer_chars = 10_000
    api = LspApi(agent)
    monkeypatch.setattr(
        LanguageServerSymbolRetriever,
        "find_referencing_symbols_with_status",
        Mock(return_value=ReferencingLanguageServerSymbolsResult(references=references)),
    )

    # simulate a disk edit immediately after successful verification
    verify = SymbolSourceVerifier.read_verified_source

    def edit_after_verification(snapshot: SymbolSourceSnapshot, open_buffer: LSPFileBuffer | None) -> VerifiedSourceView:
        view = verify(snapshot, open_buffer=open_buffer)
        caller_path.write_bytes(caller_v2.encode("utf-8"))
        return view

    monkeypatch.setattr(SymbolSourceVerifier, "read_verified_source", staticmethod(edit_after_verification))
    result = api.find_referencing_symbols("old_call", "old_call.m")
    first, second = result.contents_around_references_
    assert "a = old_call(1);" in first
    assert "y = old_call(b);" in second

    # repeat the request with the previous snapshot
    with pytest.raises(StaleSymbolSourceError):
        api.find_referencing_symbols("old_call", "old_call.m")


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
        target=target_entity,
        occurrences=(
            AuthoritativeReferenceOccurrence(
                uri=script_path.as_uri(),
                relative_path="run_demo.m",
                absolute_path=str(script_path),
                range=NavigationRange(start=NavigationPosition(line=1, character=4), end=NavigationPosition(line=1, character=10)),
                role="identifier",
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
    mock_find_unique = Mock(return_value=LanguageServerSymbol(target_entity.to_unified_symbol()))
    retriever.find_unique = mock_find_unique  # type: ignore[method-assign]

    fake_diag: Any = {
        "range": {"start": {"line": 1, "character": 4}, "end": {"line": 1, "character": 10}},
        "severity": 2,
        "message": "Section diagnostic",
    }

    def _fake_file_diags(relative_file_path: str, **_kwargs: Any) -> list[Any]:
        return [fake_diag] if relative_file_path == "run_demo.m" else []

    ls.request_text_document_diagnostic_report = Mock(side_effect=_fake_file_diags)  # type: ignore[method-assign]

    diags = retriever.get_symbol_diagnostics("callee", reference_file="callee.m", check_symbol_references=True)
    owner_names = {sym.name for sym in diags.keys()}
    assert owner_names == {"Demo Section"}
    mock_find_owner.assert_not_called()
    # Named diagnostics with reference_file + check_symbol_references=True must not run a find_unique preflight
    mock_find_unique.assert_not_called()

    # Now mutate run_demo.m during its report pull; post-retrieval verification must fail closed.
    def _mutating_file_diags(relative_file_path: str, **_kwargs: Any) -> list[Any]:
        if relative_file_path == "run_demo.m":
            script_path.write_bytes(b"%% Mutated Section\ny = other();\n")
            return [fake_diag]
        return []

    ls.request_text_document_diagnostic_report = Mock(side_effect=_mutating_file_diags)  # type: ignore[method-assign]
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
    res = ReferencingLanguageServerSymbolsResult(
        references=[ref], coverage=ReferenceCoverage(reason="1 failed file", failed_files=("bad.m",))
    )

    unpickled_res: ReferencingLanguageServerSymbolsResult = pickle.loads(pickle.dumps(res))
    assert unpickled_res.coverage.status == "partial"
    assert unpickled_res.coverage.failed_files == ("bad.m",)
    assert len(unpickled_res.references) == 1
    assert unpickled_res.references[0].source_snapshot == snap
    assert unpickled_res.references[0].symbol.source_snapshot == snap

    # Verify later source verification works on unpickled snapshot, and fails closed after disk mutation
    SymbolSourceVerifier.read_verified_source(unpickled_res.references[0].source_snapshot, open_buffer=None)
    f.write_bytes(b"function y = foo()\n    y = 999;\nend\n")
    with pytest.raises(StaleSymbolSourceError):
        SymbolSourceVerifier.read_verified_source(unpickled_res.references[0].source_snapshot, open_buffer=None)


def test_symbol_diagnostics_by_location_fails_closed_without_duplicate_reference_call(tmp_path: pathlib.Path) -> None:
    """get_symbol_diagnostics_by_location checks supports_reference_diagnostics first and never retries targetless unsupported."""
    root = tmp_path / "repo"
    root.mkdir()
    src_path = root / "demo.m"
    src_path.write_bytes(b"function y = demo(x)\n    y = x + 1;\nend\n")

    loc = LanguageServerSymbolLocation(
        relative_path="demo.m",
        line=0,
        column=13,
    )

    # 1. When supports_reference_diagnostics() is False -> raises before sending resolve_references
    ls_disabled = _make_stub_matlab_ls(root)
    ls_disabled.supports_reference_diagnostics = Mock(return_value=False)  # type: ignore[method-assign]
    nav_disabled = ls_disabled.get_authoritative_navigation()
    mock_refs_disabled = Mock(side_effect=AssertionError("Must not call resolve_references when unsupported"))
    nav_disabled.resolve_references = mock_refs_disabled  # type: ignore[method-assign]

    mock_mgr_disabled = Mock()
    mock_mgr_disabled.get_language_server.return_value = ls_disabled
    mock_proj_disabled = Mock()
    mock_proj_disabled.project_root = str(root)
    mock_proj_disabled.get_language_server_manager_or_raise.return_value = mock_mgr_disabled
    retriever_disabled = LanguageServerSymbolRetriever(mock_proj_disabled)

    with pytest.raises(ValueError, match="does not support complete cross-file references"):
        retriever_disabled.get_symbol_diagnostics_by_location(loc, check_symbol_references=True)
    mock_refs_disabled.assert_not_called()

    # 2. When resolve_references returns targetless unsupported -> fails closed with exactly 1 call (no fallthrough)
    ls = _make_stub_matlab_ls(root)
    nav = ls.get_authoritative_navigation()
    mock_refs = Mock(
        return_value=AuthoritativeReferencesResult(
            target=None,
            coverage=ReferenceCoverage(status="unsupported", symbol_scope=None, reason="Unsupported construct"),
        )
    )
    nav.resolve_references = mock_refs  # type: ignore[method-assign]

    mock_mgr = Mock()
    mock_mgr.get_language_server.return_value = ls
    mock_proj = Mock()
    mock_proj.project_root = str(root)
    mock_proj.get_language_server_manager_or_raise.return_value = mock_mgr
    retriever = LanguageServerSymbolRetriever(mock_proj)
    retriever.find_by_location = Mock(side_effect=AssertionError("Must not fall through to find_by_location"))  # type: ignore[method-assign]

    with pytest.raises(ValueError, match="Unsupported construct"):
        retriever.get_symbol_diagnostics_by_location(loc, check_symbol_references=True)
    assert mock_refs.call_count == 1


def test_matlab_navigation_rejects_unc_smb_without_probing_and_redacts_outside_repo_uri(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """UNC/SMB URIs must be rejected before os.path.exists is called and outside-repo URIs must be redacted."""
    root = tmp_path / "repo"
    root.mkdir()
    (root / "local.m").write_bytes(b"function y = local()\n    y = 1;\nend\n")
    ls = _make_stub_matlab_ls(root)
    nav = ls.get_authoritative_navigation()

    import os as _os

    real_exists = _os.path.exists

    def _guarded_exists(p: Any) -> bool:
        if "attacker.example" in str(p).lower():
            raise AssertionError(f"os.path.exists must never probe non-local UNC host: {p!r}")
        return real_exists(p)

    monkeypatch.setattr(_os.path, "exists", _guarded_exists)

    evil_uri = "file://attacker.example/share/secret.m"
    raw_def = {
        "status": "resolved",
        "declarationIds": ["e0"],
        "files": [
            {
                "revision": {
                    "uri": evil_uri,
                    "lifecycleState": "closed",
                    "rawByteSha256": "a" * 64,
                },
                "entities": [
                    {
                        "id": "e0",
                        "entityKind": "symbol",
                        "name": "secret",
                        "namePath": "secret",
                        "containerName": "",
                        "symbolKind": int(SymbolKind.Function),
                        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 10}},
                        "selectionRange": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 6}},
                    }
                ],
            }
        ],
    }
    ls.server = Mock(send_request=Mock(return_value=raw_def))
    target = BoundPositionTarget(source=_disk_snapshot(root, "local.m"), position=NavigationPosition(line=0, character=13))
    with pytest.raises(ValueError) as exc_info:
        nav.resolve_definition(target)
    assert "outside_repository" in str(exc_info.value)
    assert "attacker.example" not in str(exc_info.value)


def test_matlab_navigation_rejects_selection_range_outside_entity_range(tmp_path: pathlib.Path) -> None:
    """Entity selectionRange outside range must fail closed as a protocol error."""
    root = tmp_path / "repo"
    root.mkdir()
    f = root / "foo.m"
    f.write_bytes(b"function y = foo()\n    y = 1;\nend\n")
    ls = _make_stub_matlab_ls(root)
    nav = ls.get_authoritative_navigation()
    snap = _disk_snapshot(root, "foo.m")
    assert isinstance(snap.evidence, DiskSourceEvidence)

    bad_def = {
        "status": "resolved",
        "declarationIds": ["e0"],
        "files": [
            {
                "revision": {
                    "uri": f.as_uri(),
                    "lifecycleState": "closed",
                    "rawByteSha256": snap.evidence.raw_byte_sha256,
                },
                "entities": [
                    {
                        "id": "e0",
                        "entityKind": "symbol",
                        "name": "foo",
                        "namePath": "foo",
                        "containerName": "",
                        "symbolKind": int(SymbolKind.Function),
                        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 1, "character": 5}},
                        "selectionRange": {"start": {"line": 0, "character": 0}, "end": {"line": 2, "character": 3}},
                    }
                ],
            }
        ],
    }
    ls.server = Mock(send_request=Mock(return_value=bad_def))
    target = BoundPositionTarget(source=snap, position=NavigationPosition(line=0, character=13))
    with pytest.raises(SolidLSPException, match="selectionRange must lie within range"):
        nav.resolve_definition(target)


def test_matlab_navigation_preserves_unresolved_owner_reason_when_other_items_dropped(tmp_path: pathlib.Path) -> None:
    """Keep the admitted owner explanation when a different reference is outside the project."""
    root = tmp_path / "repo"
    root.mkdir()
    target_f = root / "target.m"
    caller_f = root / "caller.m"
    target_f.write_bytes(b"function y = target()\n    y = 1;\nend\n")
    caller_f.write_bytes(b"x = target();\n")
    target_snap = _disk_snapshot(root, "target.m")
    caller_snap = _disk_snapshot(root, "caller.m")
    assert isinstance(target_snap.evidence, DiskSourceEvidence)
    assert isinstance(caller_snap.evidence, DiskSourceEvidence)

    ls = _make_stub_matlab_ls(root)
    nav = ls.get_authoritative_navigation()

    outside_uri = (tmp_path / "outside.m").as_uri()
    raw_refs = {
        "outcome": "analyzed",
        "targetEntityId": "e0",
        "symbolScope": "workspace",
        "limitations": [],
        "files": [
            {
                "revision": {"uri": target_f.as_uri(), "lifecycleState": "closed", "rawByteSha256": target_snap.evidence.raw_byte_sha256},
                "entities": [
                    {
                        "id": "e0",
                        "entityKind": "symbol",
                        "name": "target",
                        "namePath": "target",
                        "containerName": "",
                        "symbolKind": int(SymbolKind.Function),
                        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 2, "character": 3}},
                        "selectionRange": {"start": {"line": 0, "character": 13}, "end": {"line": 0, "character": 19}},
                    }
                ],
                "sites": [],
            },
            {
                "revision": {"uri": caller_f.as_uri(), "lifecycleState": "closed", "rawByteSha256": caller_snap.evidence.raw_byte_sha256},
                "entities": [],
                "sites": [
                    {
                        "span": {"start": {"line": 0, "character": 4}, "end": {"line": 0, "character": 10}},
                        "role": "identifier",
                        "ownerIssue": "ambiguous_section",
                    }
                ],
            },
            {
                "revision": {"uri": outside_uri, "lifecycleState": "closed", "rawByteSha256": "b" * 64},
                "entities": [],
                "sites": [
                    {
                        "span": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 6}},
                        "role": "identifier",
                        "ownerIssue": "source_unavailable",
                    }
                ],
            },
        ],
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedCandidates": [],
    }

    ls.server = Mock(send_request=Mock(return_value=raw_refs))
    res = nav.resolve_references(nav.bind_name_target("target.m", "/target"))
    assert res.coverage.status == "partial"
    assert len(res.coverage.dropped_locations) == 1
    assert res.coverage.coverage_causes == ("unresolved_owners",)
    assert res.coverage.unresolved_owners == res.occurrences
    assert [(occ.relative_path, occ.unresolved_owner_issue, occ.unresolved_owner_reason) for occ in res.occurrences] == [
        ("caller.m", "ambiguous_section", "Multiple enclosing script section ranges conflict for this reference.")
    ]

    # dataclass invariants reject contradictory resolved/unresolved states and invalid closed codes
    resolved_entity = res.target
    assert resolved_entity is not None
    with pytest.raises(ValueError, match="resolved owner cannot carry unresolved"):
        AuthoritativeReferenceOccurrence(
            uri=caller_snap.uri,
            relative_path=caller_snap.relative_path,
            absolute_path=caller_snap.absolute_path,
            range=NavigationRange(start=NavigationPosition(line=0, character=0), end=NavigationPosition(line=0, character=1)),
            role="identifier",
            source_snapshot=caller_snap,
            owner=resolved_entity,
            unresolved_owner_issue="ambiguous_section",
        )
    with pytest.raises(ValueError, match="Invalid NavigationUnresolvedSuperclass.cause"):
        NavigationUnresolvedSuperclass(
            subclass_uri=caller_snap.uri,
            subclass_name="Sub",
            superclass_name="Base",
            reason="Missing base.",
            cause=cast(Any, "bogus_cause"),
        )
    with pytest.raises(ValueError, match="Invalid FieldPathUnresolvedCandidate.kind"):
        FieldPathUnresolvedCandidate(
            uri=caller_snap.uri,
            relative_path=caller_snap.relative_path,
            range={"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}},
            expression="s.(k)",
            category="reader",
            kind=cast(Any, "bogus_kind"),
            reason="Dynamic field access.",
        )
    with pytest.raises(ValueError, match="Invalid FieldCoverageCause.affects"):
        FieldCoverageCause(kind="unresolved_candidates", affects=("reader", "reader"))
    with pytest.raises(ValueError, match="Invalid NavigationUnresolvedCandidate.cause_code"):
        NavigationUnresolvedCandidate(
            uri=caller_snap.uri,
            range=NavigationRange(start=NavigationPosition(line=0, character=0), end=NavigationPosition(line=0, character=1)),
            expression="foo()",
            cause_code=cast(Any, "bogus_cause"),
            reason="Dynamic call.",
        )
    with pytest.raises(ValueError, match="NavigationHierarchyCycle.classes"):
        NavigationHierarchyCycle(classes=())
    with pytest.raises(ValueError, match="Invalid AuthoritativeTestImpactGap.code"):
        AuthoritativeTestImpactGap(stage="references", code=cast(Any, "bogus_code"), reason="Unresolved.")
    with pytest.raises(ValueError, match="both seed_index and entity"):
        AuthoritativeTestImpactGap(stage="seed", code="seed_failed", reason="Failed.", seed_index=0, entity=resolved_entity)
    with pytest.raises(ValueError, match="stage='seed' requires seed_index"):
        AuthoritativeTestImpactGap(stage="seed", code="seed_failed", reason="Failed.")
    with pytest.raises(ValueError, match="Invalid AuthoritativeTestImpactSelection.kind"):
        AuthoritativeTestImpactSelection(suite=resolved_entity, kind=cast(Any, "bogus_kind"), runnable=True, chain=(resolved_entity,))
    with pytest.raises(ValueError, match="valid unsupported_code"):
        AuthoritativeTestImpactResult(outcome="unsupported", unsupported_code=cast(Any, "bogus"), unsupported_reason="Disabled.")


def test_implementation_symbol_snapshots_survive_filtering_pickling_and_verify_bodies(tmp_path: pathlib.Path) -> None:
    """Authoritative implementing symbols preserve source_snapshot across kind filtering and pickling and reject stale reads."""
    root = tmp_path / "repo"
    root.mkdir()
    child_f = root / "Child.m"
    child_v1 = "classdef Child < Base\n    methods\n        function y = run(obj)\n            y = 1;\n        end\n    end\nend\n"
    child_v2 = "classdef Child < Base\n    methods\n        function y = log(obj)\n            y = 2;\n        end\n    end\nend\n"
    child_f.write_bytes(child_v1.encode("utf-8"))
    child_snap = _disk_snapshot(root, "Child.m")

    impl_entity = NavigationEntity(
        id="e1",
        entity_kind="symbol",
        uri=child_f.as_uri(),
        relative_path="Child.m",
        absolute_path=str(child_f),
        name="run",
        name_path="Child/run",
        container_name="Child",
        symbol_kind=SymbolKind.Method,
        range=NavigationRange(start=NavigationPosition(line=2, character=8), end=NavigationPosition(line=4, character=11)),
        selection_range=NavigationRange(start=NavigationPosition(line=2, character=21), end=NavigationPosition(line=2, character=24)),
        source_snapshot=child_snap,
        qualified_name="Child.run",
        declaration_role="definition",
    )
    auth_impl = AuthoritativeImplementationsResult(
        target=impl_entity,
        implementations=(impl_entity,),
    )
    ls = _make_stub_matlab_ls(root)
    projected = ls._project_authoritative_implementations_result(auth_impl)
    filtered = LanguageServerSymbolRetriever._filter_implementing_symbols_result(
        projected,
        include_kinds=[SymbolKind.Method],
    )
    assert len(filtered.symbols) == 1
    sym = filtered.symbols[0]
    assert sym.source_snapshot == child_snap

    restored = pickle.loads(pickle.dumps(sym))
    assert restored.source_snapshot == child_snap

    # Matching source verifies cleanly; disk drift raises StaleSymbolSourceError
    view = SymbolSourceVerifier.read_verified_source(restored.source_snapshot, open_buffer=None)
    assert "function y = run" in view.analysis_text
    child_f.write_bytes(child_v2.encode("utf-8"))
    with pytest.raises(StaleSymbolSourceError):
        SymbolSourceVerifier.read_verified_source(restored.source_snapshot, open_buffer=None)


def test_revision_checked_hover_open_disk_drift_cache_isolation_and_cross_drive(tmp_path: pathlib.Path) -> None:
    """
    Revision-checked optional hover using real ``LSPFileBuffer`` + ``SolidLanguageServer``:
    - OpenSourceEvidence never calls open_file/didOpen when closed or when local buffer has open_in_ls=False
    - OpenSourceEvidence hovers unsaved in-memory buffers without refreshing from disk or sending didChange
    - OpenSourceEvidence handles Windows case-variant open buffer URIs without AssertionError
    - OpenSourceEvidence omits hover (None) when buffer mutates during hover
    - DiskSourceEvidence rejects unsaved version-0 open buffers without clobbering or sending didChange
    - DiskSourceEvidence verifies disk bytes before opening, verifies before/after hover, and omits on drift
    - Cache key isolates different SourceSnapshots at identical (line, column)
    - Cross-drive absolute relative_path works cleanly with DiskSourceEvidence
    """
    from solidlsp.ls import LSPFileBuffer

    root = tmp_path / "repo"
    root.mkdir()
    sub_dir = root / "Sub"
    sub_dir.mkdir()
    extra_dir = tmp_path / "other_drive"
    extra_dir.mkdir()

    open_file_path = root / "OpenTarget.m"
    case_file_path = sub_dir / "CaseTarget.m"
    disk_file_path = root / "DiskTarget.m"
    cross_file_path = extra_dir / "CrossTarget.m"

    open_v1 = "function y = alpha()\n    y = 1;\nend\n"
    open_v2 = "function y = beta()\n    y = 2;\nend\n"
    open_disk_changed = "function y = unrelated_disk_change()\n    y = 999;\nend\n"
    case_v1 = "function y = gamma()\n    y = 3;\nend\n"
    disk_v1 = "function y = run()\n    y = 10;\nend\n"
    disk_v2 = "function y = log()\n    y = 20;\nend\n"
    disk_unsaved_v0 = "function y = unsaved_v0()\n    y = 777;\nend\n"
    cross_v1 = "function y = extra()\n    y = 30;\nend\n"

    open_file_path.write_bytes(open_v1.encode("utf-8"))
    case_file_path.write_bytes(case_v1.encode("utf-8"))
    disk_file_path.write_bytes(disk_v1.encode("utf-8"))
    cross_file_path.write_bytes(cross_v1.encode("utf-8"))

    ls = _make_stub_matlab_ls(root)
    ls._abs_workspace_folders_all.append(str(extra_dir.resolve()))
    ls.server_started = True
    ls._encoding = "utf-8"

    did_open_uris: list[str] = []
    did_change_uris: list[str] = []
    did_close_uris: list[str] = []
    hover_calls: list[tuple[str, int, int]] = []
    hover_side_effect: Any = None

    class _FakeNotify:
        @staticmethod
        def did_open_text_document(params: dict[str, Any]) -> None:
            did_open_uris.append(params["textDocument"]["uri"])

        @staticmethod
        def did_change_text_document(params: dict[str, Any]) -> None:
            did_change_uris.append(params["textDocument"]["uri"])

        @staticmethod
        def did_close_text_document(params: dict[str, Any]) -> None:
            did_close_uris.append(params["textDocument"]["uri"])

    class _FakeSend:
        @staticmethod
        def hover(params: dict[str, Any]) -> dict[str, Any]:
            uri = params["textDocument"]["uri"]
            line = params["position"]["line"]
            col = params["position"]["character"]
            hover_calls.append((uri, line, col))
            if callable(hover_side_effect):
                hover_side_effect(uri, line, col)
            return {"contents": {"kind": "markdown", "value": f"hover:{pathlib.Path(uri).name}:{line}:{col}"}}

    fake_server = Mock()
    fake_server.notify = _FakeNotify()
    fake_server.send = _FakeSend()
    ls.server = fake_server

    mock_ls_manager = Mock()
    mock_ls_manager.get_language_server.return_value = ls
    mock_project = Mock()
    mock_project.project_root = str(root)
    mock_project.serena_config.symbol_info_budget = 5.0
    mock_project.project_config.symbol_info_budget = None
    mock_project.get_language_server_manager_or_raise.return_value = mock_ls_manager
    retriever = LanguageServerSymbolRetriever(mock_project)

    def _make_sym(name: str, rel_path: str, abs_path: pathlib.Path, snap: SymbolSourceSnapshot | None) -> LanguageServerSymbol:
        node: dict[str, Any] = {
            "name": name,
            "kind": SymbolKind.Function,
            "range": {"start": {"line": 0, "character": 0}, "end": {"line": 2, "character": 3}},
            "selectionRange": {"start": {"line": 0, "character": 13}, "end": {"line": 0, "character": 13 + len(name)}},
            "location": {
                "uri": abs_path.as_uri(),
                "range": {"start": {"line": 0, "character": 0}, "end": {"line": 2, "character": 3}},
                "absolutePath": str(abs_path),
                "relativePath": rel_path,
            },
            "children": [],
        }
        if snap is not None:
            node["source_snapshot"] = snap
        return LanguageServerSymbol(cast(Any, node))

    open_snap_v1 = SymbolSourceSnapshot(
        uri=open_file_path.as_uri(),
        absolute_path=str(open_file_path),
        relative_path="OpenTarget.m",
        evidence=OpenSourceEvidence(open_version=1, text_utf8_sha256=hashlib.sha256(open_v1.encode("utf-8")).hexdigest()),
    )
    open_snap_v2 = SymbolSourceSnapshot(
        uri=open_file_path.as_uri(),
        absolute_path=str(open_file_path),
        relative_path="OpenTarget.m",
        evidence=OpenSourceEvidence(open_version=2, text_utf8_sha256=hashlib.sha256(open_v2.encode("utf-8")).hexdigest()),
    )
    sym_open_v1 = _make_sym("alpha", "OpenTarget.m", open_file_path, open_snap_v1)
    sym_open_v2 = _make_sym("beta", "OpenTarget.m", open_file_path, open_snap_v2)

    # 1. OpenSourceEvidence when buffer is closed -> omitted WITHOUT didOpen or hover
    assert retriever.request_info_for_symbol(sym_open_v1) is None
    assert retriever.request_info_for_symbol_batch([sym_open_v1]) == {sym_open_v1: None}
    assert did_open_uris == []
    assert did_change_uris == []
    assert hover_calls == []

    # 2. OpenSourceEvidence when local buffer has open_in_ls=False -> omitted WITHOUT didOpen or hover
    fb_local_only = LSPFileBuffer(
        uri=open_file_path.as_uri(),
        encoding="utf-8",
        version=1,
        language_id="matlab",
        ref_count=1,
        language_server=ls,
        open_in_ls=False,
        abs_path=open_file_path,
    )
    fb_local_only.contents = open_v1
    ls.open_file_buffers[open_file_path.as_uri()] = fb_local_only
    assert retriever.request_info_for_symbol(sym_open_v1) is None
    assert retriever.request_info_for_symbol_batch([sym_open_v1]) == {sym_open_v1: None}
    assert did_open_uris == []
    assert hover_calls == []
    ls.open_file_buffers.clear()

    # 3. OpenSourceEvidence with real open LSPFileBuffer + concurrent disk change:
    #    hover MUST succeed against the unsaved open buffer WITHOUT refreshing from disk or sending didChange!
    fb_open = LSPFileBuffer(
        uri=open_file_path.as_uri(),
        encoding="utf-8",
        version=1,
        language_id="matlab",
        ref_count=1,
        language_server=ls,
        open_in_ls=True,
        abs_path=open_file_path,
    )
    assert len(did_open_uris) == 1
    did_open_uris.clear()
    # Mutate disk with different size/bytes while open buffer holds unsaved v1 text
    open_file_path.write_bytes(open_disk_changed.encode("utf-8"))
    ls.open_file_buffers[open_file_path.as_uri()] = fb_open

    assert retriever.request_info_for_symbol(sym_open_v1) == "hover:OpenTarget.m:0:13"
    assert did_open_uris == []
    assert did_change_uris == [], "Hover on OpenSourceEvidence must never refresh from disk or send didChange"
    assert fb_open.version == 1
    assert fb_open.capture_state().contents == open_v1
    assert len(hover_calls) == 1

    # 4. Cache isolation: same (line, column) with two different snapshots must NOT share cache entry!
    batch_two_snaps = retriever.request_info_for_symbol_batch([sym_open_v1, sym_open_v2])
    assert batch_two_snaps[sym_open_v1] == "hover:OpenTarget.m:0:13"
    assert batch_two_snaps[sym_open_v2] is None
    assert did_open_uris == []
    assert did_change_uris == []

    # 5. OpenSourceEvidence mutating DURING hover -> post-hover check detects drift and omits (None)
    def _mutate_open_during_hover(_uri: str, _line: int, _col: int) -> None:
        fb_open.version = 2
        fb_open.contents = open_v2

    hover_side_effect = _mutate_open_during_hover
    assert retriever.request_info_for_symbol(sym_open_v1) is None
    hover_side_effect = None
    ls.open_file_buffers.clear()

    # 6. Windows case-variant open buffer URI ("sub/CaseTarget.m" vs "Sub/CaseTarget.m") works without AssertionError
    if os.name == "nt":
        alt_case_path = root / "sub" / "CaseTarget.m"
        fb_case = LSPFileBuffer(
            uri=alt_case_path.as_uri(),
            encoding="utf-8",
            version=1,
            language_id="matlab",
            ref_count=1,
            language_server=ls,
            open_in_ls=True,
            abs_path=alt_case_path,
        )
        did_open_uris.clear()
        ls.open_file_buffers[fb_case.uri] = fb_case
        case_snap = SymbolSourceSnapshot(
            uri=case_file_path.as_uri(),
            absolute_path=str(case_file_path),
            relative_path=os.path.join("Sub", "CaseTarget.m"),
            evidence=OpenSourceEvidence(open_version=1, text_utf8_sha256=hashlib.sha256(case_v1.encode("utf-8")).hexdigest()),
        )
        sym_case = _make_sym("gamma", os.path.join("Sub", "CaseTarget.m"), case_file_path, case_snap)
        assert retriever.request_info_for_symbol(sym_case) == "hover:CaseTarget.m:0:13"
        ls.open_file_buffers.clear()

    # 7. DiskSourceEvidence when file is ALREADY open at version=0 with unsaved in-memory edit:
    #    MUST return None WITHOUT clobbering the unsaved buffer or sending didChange/hover!
    disk_snap = _disk_snapshot(root, "DiskTarget.m")
    sym_disk = _make_sym("run", "DiskTarget.m", disk_file_path, disk_snap)
    fb_v0_unsaved = LSPFileBuffer(
        uri=disk_file_path.as_uri(),
        encoding="utf-8",
        version=0,
        language_id="matlab",
        ref_count=1,
        language_server=ls,
        open_in_ls=True,
        abs_path=disk_file_path,
    )
    did_open_uris.clear()
    fb_v0_unsaved.contents = disk_unsaved_v0
    ls.open_file_buffers[disk_file_path.as_uri()] = fb_v0_unsaved
    hover_before_v0 = len(hover_calls)
    assert retriever.request_info_for_symbol(sym_disk) is None
    assert retriever.request_info_for_symbol_batch([sym_disk]) == {sym_disk: None}
    assert fb_v0_unsaved.version == 0
    assert fb_v0_unsaved.capture_state().contents == disk_unsaved_v0
    assert did_change_uris == []
    assert len(hover_calls) == hover_before_v0
    ls.open_file_buffers.clear()

    # 8. DiskSourceEvidence when closed and valid -> verifies before opening and before/after hover
    assert retriever.request_info_for_symbol(sym_disk) == "hover:DiskTarget.m:0:13"
    assert len(did_open_uris) == 1
    assert len(did_close_uris) == 1
    assert not ls.open_file_buffers

    # 9. DiskSourceEvidence mutating DURING hover -> post-hover verify_edit_buffer omits (None)
    def _mutate_disk_during_hover(_uri: str, _line: int, _col: int) -> None:
        disk_file_path.write_bytes(disk_v2.encode("utf-8"))

    hover_side_effect = _mutate_disk_during_hover
    assert retriever.request_info_for_symbol(sym_disk) is None
    hover_side_effect = None

    # 10. DiskSourceEvidence already stale BEFORE opening -> omits WITHOUT sending didOpen or hover
    opens_before = len(did_open_uris)
    hovers_before = len(hover_calls)
    assert retriever.request_info_for_symbol(sym_disk) is None
    assert retriever.request_info_for_symbol_batch([sym_disk]) == {sym_disk: None}
    assert len(did_open_uris) == opens_before
    assert len(hover_calls) == hovers_before

    # 11. Cross-drive absolute relative_path with DiskSourceEvidence works cleanly
    cross_snap = SymbolSourceSnapshot(
        uri=cross_file_path.as_uri(),
        absolute_path=str(cross_file_path),
        relative_path=str(cross_file_path),
        evidence=DiskSourceEvidence(raw_byte_sha256=hashlib.sha256(cross_v1.encode("utf-8")).hexdigest()),
    )
    sym_cross = _make_sym("extra", str(cross_file_path), cross_file_path, cross_snap)
    cross_batch = retriever.request_info_for_symbol_batch([sym_cross])
    assert cross_batch[sym_cross] == "hover:CrossTarget.m:0:13"
