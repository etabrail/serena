"""Paired MATLAB outgoing-call tests for local calls mixed with other targets."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from solidlsp.ls_utils import PathUtils
from solidlsp.navigation import (
    ExternalNavigationTarget,
    FileExternalTarget,
    NavigationEntity,
    ResolvedCallSite,
    UnresolvedCallSite,
)
from test.solidlsp.matlab.test_matlab_navigation_contract import (
    _launch_paired_navigation_server,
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
    assert isinstance(local_edge.target, NavigationEntity)
    assert local_edge.target.name == "helper" and local_edge.target.relative_path == "helper.m"

    # distinguish missing or unverified calls from verified external calls
    if case in {"workspace_mex", "missing"}:
        assert result.status == "partial" and result.reason
        assert isinstance(other, UnresolvedCallSite)
        expected_issue = "unverified_target" if case == "workspace_mex" else "not_found"
        assert other.issue == expected_issue, (stats["outcomes"], other.issue, result.reason)
        assert other.reason.strip()
        assert stats["outcomes"] == [{"method": "matlab/resolveOutgoingCalls", "kind": "result", "status": "partial"}]
        return

    assert result.status == "complete"
    assert stats["outcomes"] == [{"method": "matlab/resolveOutgoingCalls", "kind": "result", "status": "complete"}]
    assert isinstance(other, ResolvedCallSite)
    (edge,) = other.edges
    assert isinstance(edge.target, ExternalNavigationTarget)
    assert edge.target.qualified_name == "MetaOnly"
    if case == "metadata":
        assert edge.target.origin == "metadata"
        assert (edge.target.kind, edge.target_kind, edge.edge_kind) == ("class", "class", "constructor")
    elif case == "builtin":
        assert edge.target.origin == "builtin"
        assert (edge.target.kind, edge.target_kind) == ("builtin", "builtin")
    else:
        assert isinstance(edge.target, FileExternalTarget)
        assert edge.target.origin == "file"
        assert edge.target.kind == edge.target_kind == "unknown"
        assert Path(PathUtils.uri_to_path(edge.target.uri)).resolve() == (tmp_path / "MetaOnly.mexw64").resolve()
