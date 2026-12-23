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

    def _prepare(params):
        if params["position"]["line"] == 3:
            return [callee_item]
        return [caller_item]

    ls = _make_dummy_ls(
        tmp_path,
        send_obj=SimpleNamespace(
            prepare_call_hierarchy=_prepare,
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
    assert root_in is not None and root_in["name"] == "callee"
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
    ls_mock.is_ignored_path.return_value = False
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

    # H2: VueLanguageServer delegates .vue files to _ts_server, and all 4 combine supports_* capabilities
    vue_ls = object.__new__(VueLanguageServer)
    vue_ready = threading.Event()
    vue_ready.set()
    vue_ls._ls_operational_ready_event = vue_ready
    vue_ts_mock = MagicMock()
    vue_ts_mock.request_call_hierarchy_outgoing_calls.return_value = sentinel_out
    vue_ts_mock.supports_call_hierarchy.return_value = True
    vue_ts_mock.supports_code_actions.return_value = True
    vue_ts_mock.supports_document_formatting.return_value = True
    vue_ts_mock.supports_document_range_formatting.return_value = False
    vue_ls._ts_server = vue_ts_mock
    vue_ls.server_started = True
    vue_ls.server = SimpleNamespace(
        get_server_capabilities=lambda: {"definitionProvider": True},
        has_dynamic_registration=lambda _m: False,
    )
    assert vue_ls.request_call_hierarchy_outgoing_calls("src/App.vue", 1, 2) == sentinel_out
    vue_ts_mock.request_call_hierarchy_outgoing_calls.assert_called_once_with("src/App.vue", 1, 2)
    assert vue_ls.supports_call_hierarchy() is True
    assert vue_ls.supports_code_actions() is True
    assert vue_ls.supports_document_formatting() is True
    assert vue_ls.supports_document_range_formatting() is False


def test_default_dynamic_capability_registration_and_omitted_capability_gate(tmp_path: Path) -> None:
    from solidlsp.ls_process import LanguageServerInterface

    class _FakeInterface(LanguageServerInterface):
        def __init__(self) -> None:
            super().__init__("julia", lambda _s: 20)
            self.sent: list[dict] = []

        def is_running(self) -> bool:
            return True

        def _start(self) -> None:
            pass

        def _stop(self, timeout: float) -> None:
            pass

        def _send_payload(self, payload: dict) -> None:
            self.sent.append(payload)

    # C10: client/registerCapability & client/unregisterCapability are handled by default without explicit handlers
    iface = _FakeInterface()
    iface.server_capabilities = {"definitionProvider": True}

    ls = object.__new__(_DummyCallHierarchyLS)
    ls.repository_root_path = str(tmp_path)
    ls.server_started = True
    ls.ls_id = "julia"
    ls.server = iface

    # H3: omitted capability in non-empty ServerCapabilities returns False (not None)
    assert ls.supports_call_hierarchy() is False
    assert ls.supports_code_actions() is False

    iface._request_handler(
        {
            "id": 10,
            "method": "client/registerCapability",
            "params": {"registrations": [{"id": "ch-1", "method": "textDocument/prepareCallHierarchy"}]},
        }
    )
    assert ls.supports_call_hierarchy() is True
    assert iface.sent[-1] == {"jsonrpc": "2.0", "id": 10, "result": None}

    iface._request_handler(
        {
            "id": 11,
            "method": "client/unregisterCapability",
            "params": {"unregisterations": [{"id": "ch-1", "method": "textDocument/prepareCallHierarchy"}]},
        }
    )
    assert ls.supports_call_hierarchy() is False
    assert iface.sent[-1] == {"jsonrpc": "2.0", "id": 11, "result": None}


def test_call_hierarchy_edge_cases_security_and_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    repo = tmp_path / "repo"
    outside = tmp_path / "outside"
    repo.mkdir()
    outside.mkdir()
    app_py = repo / "app.py"
    helper_py = repo / "helper.py"
    outside_py = outside / "secret.py"
    app_py.write_text("def run():\n    a()\n    b()\n", encoding="utf-8")
    helper_py.write_text("def helper():\n    pass\n", encoding="utf-8")
    outside_py.write_text("def secret():\n    pass\n", encoding="utf-8")

    # Symlink escape inside repo pointing outside repo (C8)
    symlink_py = repo / "escape.py"
    symlink_created = False
    try:
        os.symlink(outside_py, symlink_py)
        symlink_created = True
    except OSError:
        symlink_created = False

    project = Project(
        project_root=str(repo),
        project_config=ProjectConfig(
            project_name="ch_edge",
            language_servers=[LanguageServerId.PYTHON],
            ignored_paths=["ignored_missing.py", "ignored_dir/*"],
            read_only=False,
            ignore_all_files_in_gitignore=False,
        ),
        serena_config=SerenaConfig(gui_log_window=False, web_dashboard=False),
    )

    caller_item = {
        "name": "run",
        "kind": int(SymbolKind.Function),
        "uri": app_py.as_uri(),
        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 2, "character": 8}},
        "selectionRange": {"start": {"line": 0, "character": 4}, "end": {"line": 0, "character": 7}},
    }
    valid_a = {
        "name": "a",
        "kind": int(SymbolKind.Function),
        "uri": helper_py.as_uri(),
        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 1, "character": 8}},
        "selectionRange": {"start": {"line": 0, "character": 4}, "end": {"line": 0, "character": 10}},
    }
    valid_b = {
        "name": "b",
        "kind": int(SymbolKind.Function),
        "uri": helper_py.as_uri(),
        "range": {"start": {"line": 1, "character": 0}, "end": {"line": 1, "character": 8}},
        "selectionRange": {"start": {"line": 1, "character": 4}, "end": {"line": 1, "character": 8}},
    }
    malformed_item = {
        "name": "   ",
        "kind": "not_an_int",
        "uri": helper_py.as_uri(),
        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}},
        "selectionRange": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}},
    }
    ignored_missing_item = {
        "name": "ghost_ignored",
        "kind": int(SymbolKind.Function),
        "uri": (repo / "ignored_missing.py").as_uri(),
        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 5}},
        "selectionRange": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 5}},
    }
    nonexistent_item = {
        "name": "ghost_plain",
        "kind": int(SymbolKind.Function),
        "uri": (repo / "does_not_exist.py").as_uri(),
        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 5}},
        "selectionRange": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 5}},
    }
    virtual_item = {
        "name": "nb_fn",
        "kind": int(SymbolKind.Function),
        "uri": "vscode-notebook-cell://local/cell1",
        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 5}},
        "selectionRange": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 5}},
    }
    jdt_item = {
        "name": "toString",
        "detail": "java.lang.Object",
        "kind": int(SymbolKind.Method),
        "uri": "jdt://contents/java.base/java.lang/Object.class",
        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 8}},
        "selectionRange": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 8}},
    }

    edges: list[CallHierarchyEdge] = [
        # Two distinct callees with empty fromRanges must NOT collapse into one site (H4)
        CallHierarchyEdge(item=valid_a, from_ranges=()),
        CallHierarchyEdge(item=valid_b, from_ranges=()),
        # Duplicate edge must be deduplicated (H4)
        CallHierarchyEdge(item=valid_a, from_ranges=()),
        # Malformed item -> invalid_item drop (H1)
        CallHierarchyEdge(item=malformed_item, from_ranges=()),
        # Non-existent ignored in-repo path -> ignored_path drop, NEVER external URI leak (C8)
        CallHierarchyEdge(item=ignored_missing_item, from_ranges=()),
        # Non-existent normal in-repo path -> nonexistent_path drop (C8)
        CallHierarchyEdge(item=nonexistent_item, from_ranges=()),
        # Virtual URI -> dropped (M1)
        CallHierarchyEdge(item=virtual_item, from_ranges=()),
        # External non-file scheme (jdt://) -> preserves URI as FileExternalTarget (M1)
        CallHierarchyEdge(item=jdt_item, from_ranges=()),
    ]
    if symlink_created:
        edges.append(
            CallHierarchyEdge(
                item={
                    "name": "escaped",
                    "kind": int(SymbolKind.Function),
                    "uri": symlink_py.as_uri(),
                    "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 7}},
                    "selectionRange": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 7}},
                },
                from_ranges=(),
            )
        )

    ls_mock = MagicMock(spec=SolidLanguageServer)
    ls_mock.repository_root_path = str(repo)
    ls_mock._abs_workspace_folders_additional = []
    ls_mock.language_id = "python"
    ls_mock.get_authoritative_navigation.return_value = None
    ls_mock.is_ignored_path.side_effect = lambda rel: rel.replace("\\", "/") in {"ignored_missing.py", "ignored_dir/x.py"}
    ls_mock._request_symbol_at_location.return_value = None
    ls_mock.request_call_hierarchy_outgoing_calls.return_value = (caller_item, edges, True)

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

    # H6: directory target and ignored target rejected
    (repo / "sub").mkdir()
    with pytest.raises(ValueError, match="directory"):
        retriever.find_outgoing_calls("sub", caller_kind="name", name_path="run")
    (repo / "ignored_dir").mkdir()
    (repo / "ignored_dir" / "x.py").write_text("def x(): pass\n", encoding="utf-8")
    with pytest.raises(ValueError, match="ignored"):
        retriever.find_outgoing_calls("ignored_dir/x.py", caller_kind="name", name_path="run")

    res = retriever.find_outgoing_calls("app.py", caller_kind="name", name_path="run")
    assert res.status == "partial"

    from solidlsp.navigation import MetadataExternalTarget

    resolved_sites = [s for s in res.sites if isinstance(s, ResolvedCallSite)]
    # valid_a, valid_b, and jdt_item get separate sites (deduplicated valid_a)
    assert len(resolved_sites) == 3
    ws_names = [e.callee.entity.name for s in resolved_sites for e in s.edges if isinstance(e.callee, WorkspaceCallee)]
    assert ws_names == ["a", "b"]
    meta_targets = [e.callee for s in resolved_sites for e in s.edges if isinstance(e.callee, MetadataExternalTarget)]
    assert len(meta_targets) == 1
    assert "jdt://contents/java.base/java.lang/Object.class" in meta_targets[0].qualified_name

    drop_reasons = {d.reason for d in res.dropped_locations}
    assert {"invalid_item", "ignored_path", "nonexistent_path", "outside_repository"}.issubset(drop_reasons)
    if symlink_created:
        assert sum(1 for d in res.dropped_locations if d.reason == "outside_repository") >= 2

    # H4: empty prepareCallHierarchy (prepared_item=None, supported=True) reports unsupported
    ls_mock.request_call_hierarchy_outgoing_calls.return_value = (None, [], True)
    empty_prep = retriever.find_outgoing_calls("app.py", caller_kind="name", name_path="run")
    assert empty_prep.status == "unsupported"
    assert empty_prep.unsupported_reason is not None and "call-hierarchy item" in empty_prep.unsupported_reason

    # H1 / M3: single-dict prepareCallHierarchy + InvalidRequest/InvalidParams handling
    ls_single = _make_dummy_ls(
        repo,
        send_obj=SimpleNamespace(
            prepare_call_hierarchy=lambda _p: caller_item,
            outgoing_calls=lambda _p: [{"to": valid_a, "fromRanges": ["bad", {"start": {"line": 1, "character": 4}}]}],
        ),
        caps={"callHierarchyProvider": True},
    )
    root, out_edges, supported = ls_single.request_call_hierarchy_outgoing_calls("app.py", 0, 4)
    assert supported is True
    assert root is not None and root["name"] == "run"
    assert len(out_edges) == 1
    assert out_edges[0].from_ranges == ()

    ls_inv_req = _make_dummy_ls(
        repo,
        send_obj=SimpleNamespace(
            prepare_call_hierarchy=lambda _p: (_ for _ in ()).throw(
                SolidLSPException("bad", cause=LSPError(ErrorCodes.InvalidRequest, "Invalid request"))
            )
        ),
        caps={},
    )
    assert ls_inv_req.request_call_hierarchy_outgoing_calls("app.py", 0, 4) == (None, [], False)

    ls_inv_params = _make_dummy_ls(
        repo,
        send_obj=SimpleNamespace(
            prepare_call_hierarchy=lambda _p: (_ for _ in ()).throw(
                SolidLSPException("bad", cause=LSPError(ErrorCodes.InvalidParams, "Invalid params"))
            )
        ),
        caps={},
    )
    assert ls_inv_params.request_call_hierarchy_outgoing_calls("app.py", 0, 4) == (None, [], True)
