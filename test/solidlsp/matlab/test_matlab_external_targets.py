"""Paired MATLAB outgoing-call tests for local calls mixed with other targets."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from solidlsp.ls_utils import PathUtils
from solidlsp.navigation import (
    BoundPositionTarget,
    ExternalNavigationTarget,
    FileExternalTarget,
    NavigationPosition,
    ResolvedCallSite,
    UnresolvedCallSite,
    WorkspaceCallee,
)
from test.solidlsp.matlab.test_matlab_navigation_contract import (
    _launch_paired_navigation_server,
    _make_navigation_api,
    _make_retriever_for_ls,
    _resolve_server_repo_and_harness,
)


@pytest.mark.parametrize(
    ("case", "indexed"),
    [
        pytest.param(case, indexed, id=f"{case}-{mode}")
        for case in ("metadata", "workspace_mex", "builtin", "external_mex", "missing")
        for mode, indexed in (("on", True), ("off", False))
    ],
)
def test_runtime_matlab_external_target(tmp_path: Path, case: str, indexed: bool) -> None:
    """Preserve the local call and report the other call using the available evidence."""
    # prepare two closed MATLAB sources with distinct call sites
    _, harness, package_json = _resolve_server_repo_and_harness()
    repo = tmp_path / "repo"
    repo.mkdir()
    sources = {
        "main.m": "function y = main(x)\n    y = helper(x);\n    z = MetaOnly();\nend\n",
        "helper.m": "function y = helper(x)\n    y = x + 1;\nend\n",
    }
    for name, text in sources.items():
        (repo / name).write_bytes(text.encode("utf-8"))

    # vary only the evidence for the second call
    paths = {"helper": (repo / "helper.m").as_uri()}
    if case in {"workspace_mex", "external_mex"}:
        mex = (repo if case == "workspace_mex" else tmp_path) / "MetaOnly.mexw64"
        mex.touch()
        paths["MetaOnly"] = mex.as_uri()
    class_info = {
        "name": "MetaOnly",
        "isAbstract": False,
        "isSealed": False,
        "restrictsSubclassing": False,
        "directSuperclasses": [],
        "transitiveSuperclasses": [],
        "abstractMethods": [],
        "abstractProperties": [],
        "methods": [],
        "properties": [],
    }
    ls, stats_path = _launch_paired_navigation_server(
        tmp_path,
        repo_root=repo,
        index_workspace=indexed,
        fixture_payload={
            "workspaceRootUri": repo.as_uri(),
            "indexWorkspace": indexed,
            "files": [
                {"uri": (repo / name).as_uri(), "source": text, "lifecycleState": "closed", "lazyOnly": not indexed}
                for name, text in sources.items()
            ],
            "pathMap": paths,
            "builtins": ["MetaOnly"] if case == "builtin" else [],
            "externalMetadata": {"MetaOnly": {"status": "ok", "metadata": class_info}} if case == "metadata" else {},
        },
        stdio_harness=harness,
        server_package_json=package_json,
    )

    # exercise the public retriever over framed stdio
    try:
        ls.start()
        result = _make_retriever_for_ls(ls).find_outgoing_calls(relative_file_path="main.m", caller_kind="name", name_path="/main")
    finally:
        ls.stop()

    # check the transport budget and caller lifecycle
    stats = json.loads(stats_path.read_text(encoding="utf-8"))
    assert stats["rpcCounts"]["matlab/resolveOutgoingCalls"] == 1
    assert stats["totalCustomRpcCount"] == 1
    assert stats["outgoingAttempts"] == 1
    assert stats["outcomes"] == [{"method": "matlab/resolveOutgoingCalls", "kind": "result", "outcome": "analyzed"}]
    assert stats["didOpenUris"] == []

    # retain the independently verified local edge in every case
    assert result.caller is not None and result.caller.name == "main"
    assert [(site.expression, site.range.start.line, site.range.start.character) for site in result.sites] == [
        ("helper", 1, 8),
        ("MetaOnly", 2, 8),
    ]
    local, other = result.sites
    assert isinstance(local, ResolvedCallSite)
    (local_edge,) = local.edges
    assert isinstance(local_edge.callee, WorkspaceCallee)
    assert local_edge.callee.kind == "function"
    assert local_edge.callee.entity.name == "helper" and local_edge.callee.entity.relative_path == "helper.m"

    # distinguish missing or unverified calls from verified external calls
    if case in {"workspace_mex", "missing"}:
        assert result.status == "partial"
        assert isinstance(other, UnresolvedCallSite)
        expected_issue = "unverified_target" if case == "workspace_mex" else "not_found"
        assert other.issue == expected_issue
        assert other.reason.strip()
        return

    assert result.status == "complete"
    assert isinstance(other, ResolvedCallSite)
    (edge,) = other.edges
    assert isinstance(edge.callee, ExternalNavigationTarget)
    assert edge.callee.qualified_name == "MetaOnly"
    if case == "metadata":
        assert edge.callee.origin == "metadata"
        assert (edge.callee.kind, edge.edge_kind) == ("class", "constructor")
    elif case == "builtin":
        assert edge.callee.origin == "builtin"
        assert edge.callee.kind == "builtin"
    else:
        assert isinstance(edge.callee, FileExternalTarget)
        assert edge.callee.origin == "file"
        assert edge.callee.kind == "unknown"
        assert Path(PathUtils.uri_to_path(edge.callee.uri)).resolve() == (tmp_path / "MetaOnly.mexw64").resolve()


@pytest.mark.parametrize(
    ("case", "indexed"),
    [
        pytest.param(case, indexed, id=f"{case}-{mode}")
        for case in ("metadata", "workspace_mex", "builtin", "external_mex", "missing")
        for mode, indexed in (("on", True), ("off", False))
    ],
)
def test_runtime_matlab_external_definition_target(tmp_path: Path, case: str, indexed: bool) -> None:
    """Resolve external built-ins, metadata classes, and external binaries in definition lookups."""
    # prepare the workspace with one local call and one target varied by available evidence
    _, harness, package_json = _resolve_server_repo_and_harness()
    repo = tmp_path / "repo"
    repo.mkdir()
    sources = {
        "main.m": "function y = main(x)\n    y = helper(x);\n    z = MetaOnly();\nend\n",
        "helper.m": "function y = helper(x)\n    y = x + 1;\nend\n",
    }
    for name, text in sources.items():
        (repo / name).write_bytes(text.encode("utf-8"))

    paths = {"helper": (repo / "helper.m").as_uri()}
    if case in {"workspace_mex", "external_mex"}:
        mex = (repo if case == "workspace_mex" else tmp_path) / "MetaOnly.mexw64"
        mex.touch()
        paths["MetaOnly"] = mex.as_uri()
    class_info = {
        "name": "MetaOnly",
        "isAbstract": False,
        "isSealed": False,
        "restrictsSubclassing": False,
        "directSuperclasses": [],
        "transitiveSuperclasses": [],
        "abstractMethods": [],
        "abstractProperties": [],
        "methods": [],
        "properties": [],
    }
    ls, stats_path = _launch_paired_navigation_server(
        tmp_path,
        repo_root=repo,
        index_workspace=indexed,
        fixture_payload={
            "workspaceRootUri": repo.as_uri(),
            "indexWorkspace": indexed,
            "files": [
                {"uri": (repo / name).as_uri(), "source": text, "lifecycleState": "closed", "lazyOnly": not indexed}
                for name, text in sources.items()
            ],
            "pathMap": paths,
            "builtins": ["MetaOnly"] if case == "builtin" else [],
            "externalMetadata": {"MetaOnly": {"status": "ok", "metadata": class_info}} if case == "metadata" else {},
        },
        stdio_harness=harness,
        server_package_json=package_json,
    )

    try:
        ls.start()
        nav = ls.get_authoritative_navigation()
        snapshot, _ = nav.capture_source_view("main.m")
        def_result = nav.resolve_definition(
            BoundPositionTarget(source=snapshot, position=NavigationPosition(line=2, character=8)),
            include_body=False,
        )

        # verify closed-file discipline before exercising hover enrichment through LspApi
        pre_hover_stats = json.loads(stats_path.read_text(encoding="utf-8"))
        assert pre_hover_stats["rpcCounts"]["matlab/definitionWithStatus"] == 1
        assert pre_hover_stats["didOpenUris"] == []

        api = _make_navigation_api(ls)
        with pytest.raises(ValueError) as exc_info:
            api.find_declaration("main.m", r"z = (MetaOnly)\(\);", include_info=True)
    finally:
        ls.stop()

    error_message = str(exc_info.value)
    if case == "workspace_mex":
        assert def_result.status == "unsupported"
        assert def_result.external_target is None
        assert "Cannot resolve declaration at main.m:2:8 (unsupported):" in error_message
        assert "\n\nInfo:\n" not in error_message
        return

    if case == "missing":
        assert def_result.status == "not_found"
        assert def_result.external_target is None
        assert "No symbol declaration found at the location of the regex match." in error_message
        assert "\n\nInfo:\n" not in error_message
        return

    assert def_result.status == "external"
    assert isinstance(def_result.external_target, ExternalNavigationTarget)
    assert def_result.external_target.qualified_name == "MetaOnly"
    assert "\n\nInfo:\n" in error_message
    if case == "metadata":
        assert def_result.external_target.origin == "metadata"
        assert def_result.external_target.kind == "class"
        assert "external MATLAB metadata class" in error_message
    elif case == "builtin":
        assert def_result.external_target.origin == "builtin"
        assert def_result.external_target.kind == "builtin"
        assert "Symbol 'MetaOnly' is declared outside the repository (external MATLAB built-in)." in error_message
    else:
        assert isinstance(def_result.external_target, FileExternalTarget)
        assert def_result.external_target.origin == "file"
        assert def_result.external_target.kind == "unknown"
        assert Path(PathUtils.uri_to_path(def_result.external_target.uri)).resolve() == (tmp_path / "MetaOnly.mexw64").resolve()
        assert "external unknown," in error_message
