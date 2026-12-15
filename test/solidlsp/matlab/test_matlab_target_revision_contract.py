"""Verify MATLAB target lifecycle changes over framed stdio."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.lsp_protocol_handler.lsp_types import LSPErrorCodes
from solidlsp.lsp_protocol_handler.server import LSPError
from solidlsp.navigation import BoundPositionTarget, NavigationPosition, ScriptTarget
from solidlsp.symbol_source import OpenSourceEvidence
from test.solidlsp.matlab.test_matlab_navigation_contract import (
    _launch_paired_navigation_server,
    _resolve_server_repo_and_harness,
)


@pytest.mark.parametrize("operation", ["definition", "references", "implementations", "outgoing"])
def test_runtime_matlab_target_lifecycle(tmp_path: Path, operation: str) -> None:
    """Reject a close and reopen during path synchronization even when text and version match."""
    # select a valid target for each request
    _, harness, package_json = _resolve_server_repo_and_harness()
    repo = tmp_path / "repo"
    repo.mkdir()
    target = repo / "caller.m"
    source = "function y = caller(x)\n    y = callee(x);\nend\n"
    position = NavigationPosition(line=1, character=10)
    dependency = repo / "callee.m"
    dependency_source = "function y = callee(x)\n    y = x + 1;\nend\n"
    if operation == "implementations":
        target = repo / "Base.m"
        source = "classdef Base\n    methods\n        function y = run(obj)\n            y = 1;\n        end\n    end\nend\n"
        position = NavigationPosition(line=2, character=21)
        dependency = repo / "Child.m"
        dependency_source = source.replace("classdef Base", "classdef Child < Base")
    elif operation == "outgoing":
        source = "y = callee(2);\n"
    target.write_bytes(source.encode())
    dependency.write_bytes(dependency_source.encode())

    # reopen the input with the same contents and editor version
    transition = {"trigger": "ensurePathReady", "onCall": 1, "uri": target.as_uri(), "source": source}
    ls, stats_path = _launch_paired_navigation_server(
        tmp_path,
        repo_root=repo,
        fixture_payload={
            "workspaceRootUri": repo.as_uri(),
            "indexWorkspace": True,
            "files": [
                {"uri": target.as_uri(), "source": source, "lifecycleState": "closed"},
                {"uri": dependency.as_uri(), "source": dependency_source, "lifecycleState": "closed"},
            ],
            "pathMap": {target.stem: target.as_uri(), dependency.stem: dependency.as_uri()},
            "mutations": [
                {**transition, "kind": "lifecycle_close"},
                {**transition, "kind": "lifecycle_open", "version": 0},
            ],
        },
        stdio_harness=harness,
        server_package_json=package_json,
    )
    try:
        ls.start()
        navigation = ls.get_authoritative_navigation()
        with ls.open_file(target.name):
            snapshot, _ = navigation.capture_source_view(target.name)
            assert isinstance(snapshot.evidence, OpenSourceEvidence) and snapshot.evidence.open_version == 0
            bound = BoundPositionTarget(source=snapshot, position=position)
            with pytest.raises(SolidLSPException) as exc:
                if operation == "definition":
                    navigation.resolve_definition(bound)
                elif operation == "references":
                    navigation.resolve_references(bound)
                elif operation == "implementations":
                    navigation.resolve_implementations(bound)
                else:
                    navigation.resolve_outgoing_calls(ScriptTarget(source=snapshot))
            assert isinstance(exc.value.cause, LSPError)
            assert exc.value.cause.code == LSPErrorCodes.ContentModified
    finally:
        ls.stop()

    # verify the event occurred within a single request
    stats = json.loads(stats_path.read_text(encoding="utf-8"))
    assert stats["mutationsApplied"] == ["ensurePathReady#1:lifecycle_close", "ensurePathReady#1:lifecycle_open"]
    assert stats["totalCustomRpcCount"] == 1
    if operation == "implementations":
        assert stats["implementationAttempts"] == 1
    if operation == "outgoing":
        assert stats["outgoingAttempts"] == 1
