# SPDX-License-Identifier: GPL-3.0-or-later

import json
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from serena.config.serena_config import ProjectConfig, SerenaConfig
from serena.project import Project
from serena.repl.api.lsp_api import IncompleteCoverageError, LspOutgoingCalls, LspOutgoingCallsRenderer
from serena.symbol import LanguageServerSymbol, LanguageServerSymbolRetriever
from solidlsp.ls import CallHierarchyEdge, SolidLanguageServer
from solidlsp.ls_config import LanguageServerId
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.ls_types import SymbolKind
from solidlsp.lsp_protocol_handler.lsp_types import ErrorCodes
from solidlsp.lsp_protocol_handler.server import LSPError
from solidlsp.navigation import FileExternalTarget, ResolvedCallSite, WorkspaceCallee


class _DummyCallHierarchyLS(SolidLanguageServer):
    def _create_base_initialize_params(self) -> dict:
        return {}

    def _start_server(self) -> None:
        pass


def _make_dummy_ls(tmp_path: Path, *, send_obj: SimpleNamespace, caps: dict) -> _DummyCallHierarchyLS:
    ls = object.__new__(_DummyCallHierarchyLS)
    ls.repository_root_path = str(tmp_path)
    ls.server_started = True
    ls.ls_id = "python"

    @contextmanager
    def _open_file(rel: str):
        p = tmp_path / rel
        yield SimpleNamespace(contents=p.read_text(encoding="utf-8"), uri=p.as_uri())

    ls.open_file = _open_file
    ls.server = SimpleNamespace(
        send=send_obj,
        get_server_capabilities=lambda: dict(caps),
        has_dynamic_registration=lambda _m: False,
    )
    return ls


def test_solidlsp_call_hierarchy_outgoing_incoming_and_method_not_found(tmp_path: Path) -> None:
    src_file = tmp_path / "app.py"
    src_file.write_text("def caller():\n    callee()\n\ndef callee():\n    pass\n", encoding="utf-8")

    caller_item = {
        "name": "caller",
        "kind": int(SymbolKind.Function),
        "uri": src_file.as_uri(),
        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 2, "character": 0}},
        "selectionRange": {"start": {"line": 0, "character": 4}, "end": {"line": 0, "character": 10}},
    }
    callee_item = {
        "name": "callee",
        "kind": int(SymbolKind.Function),
        "uri": src_file.as_uri(),
        "range": {"start": {"line": 3, "character": 0}, "end": {"line": 4, "character": 8}},
        "selectionRange": {"start": {"line": 3, "character": 4}, "end": {"line": 3, "character": 10}},
    }
    call_range = {"start": {"line": 1, "character": 4}, "end": {"line": 1, "character": 10}}

    ls = _make_dummy_ls(
        tmp_path,
        send_obj=SimpleNamespace(
            prepare_call_hierarchy=lambda _p: [caller_item],
            outgoing_calls=lambda _p: [{"to": callee_item, "fromRanges": [call_range]}],
            incoming_calls=lambda _p: [{"from": caller_item, "fromRanges": [call_range]}],
        ),
        caps={"callHierarchyProvider": {}},
    )
    assert ls.supports_call_hierarchy() is True

    root_out, out_edges, out_supported = ls.request_call_hierarchy_outgoing_calls("app.py", 0, 4)
    assert out_supported is True
    assert root_out is not None and root_out["name"] == "caller"
    assert len(out_edges) == 1
    assert out_edges[0].item["name"] == "callee"
    assert out_edges[0].from_ranges == (call_range,)

    root_in, in_edges, in_supported = ls.request_call_hierarchy_incoming_calls("app.py", 3, 4)
    assert in_supported is True
    assert root_in is not None and root_in["name"] == "caller"
    assert len(in_edges) == 1
    assert in_edges[0].item["name"] == "caller"

    # MethodNotFound reports supported=False instead of raising
    def _raise_mnf(_params):
        raise SolidLSPException("unsupported", cause=LSPError(ErrorCodes.MethodNotFound, "Method not found"))

    ls_mnf = _make_dummy_ls(
        tmp_path,
        send_obj=SimpleNamespace(prepare_call_hierarchy=_raise_mnf),
        caps={},
    )
    assert ls_mnf.request_call_hierarchy_outgoing_calls("app.py", 0, 4) == (None, [], False)
    assert ls_mnf.request_call_hierarchy_incoming_calls("app.py", 3, 4) == (None, [], False)


def test_find_outgoing_calls_projects_lsp_call_hierarchy_as_best_effort_partial(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app_py = tmp_path / "app.py"
    helper_py = tmp_path / "helper.py"
    ignored_py = tmp_path / "ignored.py"
    app_py.write_text("def run():\n    work()\n    secret()\n    print(1)\n", encoding="utf-8")
    helper_py.write_text("def work():\n    return 1\n", encoding="utf-8")
    ignored_py.write_text("def secret():\n    return 2\n", encoding="utf-8")

    project = Project(
        project_root=str(tmp_path),
        project_config=ProjectConfig(
            project_name="ch_test",
            language_servers=[LanguageServerId.PYTHON],
            ignored_paths=["ignored.py"],
            read_only=False,
            ignore_all_files_in_gitignore=False,
        ),
        serena_config=SerenaConfig(gui_log_window=False, web_dashboard=False),
    )

    caller_item = {
        "name": "run",
        "kind": int(SymbolKind.Function),
        "uri": app_py.as_uri(),
        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 3, "character": 12}},
        "selectionRange": {"start": {"line": 0, "character": 4}, "end": {"line": 0, "character": 7}},
    }
    work_item = {
        "name": "work",
        "kind": int(SymbolKind.Function),
        "uri": helper_py.as_uri(),
        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 1, "character": 12}},
        "selectionRange": {"start": {"line": 0, "character": 4}, "end": {"line": 0, "character": 8}},
    }
    secret_item = {
        "name": "secret",
        "kind": int(SymbolKind.Function),
        "uri": ignored_py.as_uri(),
        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 1, "character": 12}},
        "selectionRange": {"start": {"line": 0, "character": 4}, "end": {"line": 0, "character": 10}},
    }
    ext_item = {
        "name": "print",
        "detail": "builtins",
        "kind": int(SymbolKind.Function),
        "uri": Path("/external/stdlib/builtins.pyi").resolve().as_uri(),
        "range": {"start": {"line": 10, "character": 0}, "end": {"line": 10, "character": 20}},
        "selectionRange": {"start": {"line": 10, "character": 4}, "end": {"line": 10, "character": 9}},
    }

    ls_mock = MagicMock(spec=SolidLanguageServer)
    ls_mock.repository_root_path = str(tmp_path)
    ls_mock.language_id = "python"
    ls_mock.get_authoritative_navigation.return_value = None
    ls_mock.is_ignored_path.side_effect = lambda rel: rel.replace("\\", "/") == "ignored.py"
    ls_mock._request_symbol_at_location.return_value = None
    ls_mock.request_call_hierarchy_outgoing_calls.return_value = (
        caller_item,
        [
            CallHierarchyEdge(
                item=work_item,
                from_ranges=({"start": {"line": 1, "character": 4}, "end": {"line": 1, "character": 8}},),
            ),
            CallHierarchyEdge(
                item=secret_item,
                from_ranges=({"start": {"line": 2, "character": 4}, "end": {"line": 2, "character": 10}},),
            ),
            CallHierarchyEdge(
                item=ext_item,
                from_ranges=({"start": {"line": 3, "character": 4}, "end": {"line": 3, "character": 9}},),
            ),
        ],
        True,
    )

    ls_manager = MagicMock()
    ls_manager.get_language_server.return_value = ls_mock
    monkeypatch.setattr(project, "language_server_manager", ls_manager)
    retriever = LanguageServerSymbolRetriever(project)
    caller_sym = LanguageServerSymbol(
        {
            "name": "run",
            "kind": SymbolKind.Function,
            "range": caller_item["range"],
            "selectionRange": caller_item["selectionRange"],
            "location": {
                "uri": app_py.as_uri(),
                "relativePath": "app.py",
                "absolutePath": str(app_py),
                "range": caller_item["selectionRange"],
            },
            "children": [],
        }
    )
    monkeypatch.setattr(retriever, "find_unique", MagicMock(return_value=caller_sym))

    # Script mode on non-authoritative server reports unsupported cleanly
    script_res = retriever.find_outgoing_calls("app.py", caller_kind="script")
    assert script_res.status == "unsupported"
    assert script_res.unsupported_reason is not None and "authoritative" in script_res.unsupported_reason

    # Named caller projects workspace callee, external callee, and path-free dropped location for ignored path
    res = retriever.find_outgoing_calls("app.py", caller_kind="name", name_path="run")
    assert res.status == "partial"
    assert res.best_effort_note is not None
    assert len(res.dropped_locations) == 1
    assert res.dropped_locations[0].reason == "ignored_path"
    assert res.dropped_locations[0].path is None

    workspace_callees = [
        edge.callee
        for site in res.sites
        if isinstance(site, ResolvedCallSite)
        for edge in site.edges
        if isinstance(edge.callee, WorkspaceCallee)
    ]
    external_callees = [
        edge.callee
        for site in res.sites
        if isinstance(site, ResolvedCallSite)
        for edge in site.edges
        if isinstance(edge.callee, FileExternalTarget)
    ]
    assert [c.entity.name for c in workspace_callees] == ["work"]
    assert [c.qualified_name for c in external_callees] == ["builtins.print"]

    # Option 2A: require_complete=True fails closed honestly on best-effort LSP Call Hierarchy
    with pytest.raises(IncompleteCoverageError):
        IncompleteCoverageError.check("find_outgoing_calls", res.status)

    # Renderer surfaces best_effort_note, warning, and omits ignored filesystem paths
    fake_agent = SimpleNamespace(serena_config=SimpleNamespace(default_max_tool_answer_chars=20000))
    rendered = LspOutgoingCalls(res, LspOutgoingCallsRenderer(fake_agent, -1), include_external=True).represent()
    assert "WARNING: Outgoing-calls results are partial" in rendered
    assert "best_effort_lsp_call_hierarchy" in rendered
    assert "ignored.py" not in rendered
    json_body = rendered.split("\n", 1)[1]
    parsed = json.loads(json_body)
    assert parsed["best_effort_note"] == res.best_effort_note
    assert parsed["workspace_callees"][0]["name"] == "work"
    assert parsed["external_callees"][0]["qualified_name"] == "builtins.print"


def test_find_outgoing_calls_method_not_found_reports_unsupported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app_py = tmp_path / "app.py"
    app_py.write_text("def run():\n    pass\n", encoding="utf-8")
    project = Project(
        project_root=str(tmp_path),
        project_config=ProjectConfig(
            project_name="ch_unsup",
            language_servers=[LanguageServerId.PYTHON],
            ignored_paths=[],
            read_only=False,
            ignore_all_files_in_gitignore=False,
        ),
        serena_config=SerenaConfig(gui_log_window=False, web_dashboard=False),
    )
    ls_mock = MagicMock(spec=SolidLanguageServer)
    ls_mock.repository_root_path = str(tmp_path)
    ls_mock.language_id = "python"
    ls_mock.get_authoritative_navigation.return_value = None
    ls_mock.request_call_hierarchy_outgoing_calls.return_value = (None, [], False)

    ls_manager = MagicMock()
    ls_manager.get_language_server.return_value = ls_mock
    monkeypatch.setattr(project, "language_server_manager", ls_manager)
    retriever = LanguageServerSymbolRetriever(project)
    caller_sym = LanguageServerSymbol(
        {
            "name": "run",
            "kind": SymbolKind.Function,
            "range": {"start": {"line": 0, "character": 0}, "end": {"line": 1, "character": 8}},
            "selectionRange": {"start": {"line": 0, "character": 4}, "end": {"line": 0, "character": 7}},
            "location": {
                "uri": app_py.as_uri(),
                "relativePath": "app.py",
                "absolutePath": str(app_py),
                "range": {"start": {"line": 0, "character": 4}, "end": {"line": 0, "character": 7}},
            },
            "children": [],
        }
    )
    monkeypatch.setattr(retriever, "find_unique", MagicMock(return_value=caller_sym))

    res = retriever.find_outgoing_calls("app.py", caller_kind="name", name_path="run")
    assert res.status == "unsupported"
    assert res.unsupported_reason is not None and "prepareCallHierarchy" in res.unsupported_reason


def test_companion_language_servers_delegate_call_hierarchy_to_ts_server() -> None:
    import threading

    from solidlsp.language_servers.angular_language_server import AngularLanguageServer
    from solidlsp.language_servers.astro_language_server import AstroLanguageServer
    from solidlsp.language_servers.svelte_language_server import SvelteLanguageServer
    from solidlsp.language_servers.vue_language_server import VueLanguageServer

    sentinel_out = (None, [], True)
    sentinel_in = (None, [], True)
    for cls in (AngularLanguageServer, AstroLanguageServer, SvelteLanguageServer, VueLanguageServer):
        ls = object.__new__(cls)
        if cls is VueLanguageServer:
            ready = threading.Event()
            ready.set()
            ls._ls_operational_ready_event = ready
        ts_mock = MagicMock()
        ts_mock.request_call_hierarchy_outgoing_calls.return_value = sentinel_out
        ts_mock.request_call_hierarchy_incoming_calls.return_value = sentinel_in
        ls._ts_server = ts_mock
        assert ls.request_call_hierarchy_outgoing_calls("src/app.ts", 2, 4) == sentinel_out
        assert ls.request_call_hierarchy_incoming_calls("src/app.ts", 2, 4) == sentinel_in
        ts_mock.request_call_hierarchy_outgoing_calls.assert_called_once_with("src/app.ts", 2, 4)
        ts_mock.request_call_hierarchy_incoming_calls.assert_called_once_with("src/app.ts", 2, 4)
