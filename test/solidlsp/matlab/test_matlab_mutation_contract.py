"""Paired mutation planning over framed MATLAB language-server stdio."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from solidlsp.ls import MutationPlan
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.lsp_protocol_handler.lsp_types import LSPErrorCodes
from solidlsp.lsp_protocol_handler.server import LSPError
from solidlsp.navigation import BoundNameTarget, BoundPositionTarget, NavigationPosition
from test.solidlsp.matlab.test_matlab_navigation_contract import (
    _launch_paired_navigation_server,
    _make_navigation_api,
    _make_raw_ident,
    _make_script_code_info,
    _resolve_server_repo_and_harness,
)


@pytest.mark.parametrize("operation", ["rename", "safeDelete"])
def test_runtime_matlab_mutation_planning(tmp_path: Path, operation: str) -> None:
    """Verify source identity, the attempt budget and the plan seal across both repositories."""
    # prepare the original revision on disk and in the server index
    _, harness, package_json = _resolve_server_repo_and_harness()
    repo = tmp_path / "repo"
    repo.mkdir()
    target = repo / "main.m"
    initial = b"function main()\nend\n\nfunction f0()\nend\n"
    current = initial.replace(b"f0", b"f2")
    target.write_bytes(initial)
    invalidations = [(4, 1), (5, 1), (5, 2), (6, 1)]
    transition = {"trigger": "planMutation", "onRequest": 6, "onCall": 1, "uri": target.as_uri()}
    ls, stats_path = _launch_paired_navigation_server(
        tmp_path,
        repo_root=repo,
        fixture_payload={
            "workspaceRootUri": repo.as_uri(),
            "indexWorkspace": True,
            "files": [{"uri": target.as_uri(), "source": initial.decode(), "lifecycleState": "closed"}],
            "mutations": [
                *(
                    {"trigger": "planMutation", "onRequest": request, "onCall": attempt, "kind": "resolver_cache_epoch"}
                    for request, attempt in invalidations
                ),
                {**transition, "kind": "lifecycle_open", "source": initial.decode(), "version": 1},
                {**transition, "kind": "lifecycle_close", "source": current.decode()},
            ],
        },
        stdio_harness=harness,
        server_package_json=package_json,
    )
    try:
        ls.start()
        nav = ls.get_authoritative_navigation()
        mutations = ls.get_authoritative_mutations()

        def plan(selection: BoundNameTarget | BoundPositionTarget) -> MutationPlan:
            result = mutations.plan_rename(selection, "freshName") if operation == "rename" else mutations.plan_safe_delete(selection)
            assert isinstance(result, MutationPlan), result
            return result

        # replace the selected local function at the same position after capture
        previous, _ = nav.capture_source_view(target.name)
        original_selector = nav.parse_named_selector("f0")
        target.write_bytes(current)
        for stale_target in (
            BoundPositionTarget(source=previous, position=NavigationPosition(line=3, character=9)),
            BoundNameTarget(source=previous, selector=original_selector),
        ):
            with pytest.raises(SolidLSPException) as stale:
                plan(stale_target)
            assert isinstance(stale.value.cause, LSPError)
            assert stale.value.cause.code == LSPErrorCodes.ContentModified

        # resolve the original name against an up-to-date revision
        snapshot, _ = nav.capture_source_view(target.name)
        with pytest.raises(ValueError) as missing:
            plan(BoundNameTarget(source=snapshot, selector=original_selector))
        assert isinstance(missing.value.__cause__, SolidLSPException)
        assert isinstance(missing.value.__cause__.cause, LSPError)
        assert missing.value.__cause__.cause.data["reason"] == "target_not_found"

        # recover from one dependency change and verify the actual edits
        selected = BoundNameTarget(source=snapshot, selector=nav.parse_named_selector("f2"))
        prepared = plan(selected)
        assert list(prepared.plan_token.touched_file_hashes.values()) == [hashlib.sha256(current).hexdigest()]
        changes = prepared.workspace_edit["documentChanges"]
        assert len(changes) == 1 and "edits" in changes[0]
        edits = changes[0]["edits"]
        assert len(edits) == 1
        assert edits[0]["newText"] == ("freshName" if operation == "rename" else "")
        assert edits[0]["range"]["start"] == {"line": 3, "character": 9 if operation == "rename" else 0}
        assert ls.validate_plan_freshness(prepared).fresh

        # exhaust both attempts in a single planning RPC
        with pytest.raises(SolidLSPException) as exhausted:
            plan(selected)
        assert isinstance(exhausted.value.cause, LSPError)
        assert exhausted.value.cause.code == LSPErrorCodes.ContentModified

        # a lifecycle transition takes precedence over simultaneous dependency invalidation
        # the restored bytes would permit a second attempt to succeed
        with pytest.raises(SolidLSPException) as transitioned:
            plan(selected)
        assert isinstance(transitioned.value.cause, LSPError)
        assert transitioned.value.cause.code == LSPErrorCodes.ContentModified
        assert target.read_bytes() == current

        # detect a file created after planning even without a watcher notification
        pending = plan(selected)
        (repo / "added.m").write_bytes(b"function added()\nend\n")
        assert not ls.validate_plan_freshness(pending).fresh
        assert target.read_bytes() == current
    finally:
        ls.stop()

    # check the observable transport budget, including both source mismatches
    stats = json.loads(stats_path.read_text(encoding="utf-8"))
    assert stats["rpcCounts"] == {"matlab/planMutation": 7, "matlab/validatePlanFreshness": 2}
    assert stats["planningAttempts"] == [0, 0, 0, 2, 2, 1, 1]
    assert stats["didOpenUris"] == []
    assert stats["mutationsApplied"] == [
        *(f"planMutation[{request}]#{attempt}:resolver_cache_epoch" for request, attempt in invalidations),
        "planMutation[6]#1:lifecycle_open",
        "planMutation[6]#1:lifecycle_close",
    ]


def _caller_code_info(name: str, end_line: int, references: list[dict[str, Any]], inputs: list[str]) -> dict[str, Any]:
    """Describe a caller with the identifiers that MATLAB reports outside string literals."""
    info = _make_script_code_info([])
    info["globalScope"]["functionScopes"].append(
        {
            "declarationNameId": {"name": name, "range": [0, 9, 0, 9 + len(name)]},
            "range": [0, 0, end_line, 3],
            "isPublic": True,
            "isPrototype": False,
            "isConstructor": False,
            "isStaticMethod": False,
            "variableDefinitions": [],
            "variableReferences": [],
            "functionOrUnboundReferences": references,
            "globals": [],
            "nestedScopes": [],
            "inputArgs": inputs,
            "outputArgs": [],
            "argumentsBlocks": [],
        }
    )
    return info


@pytest.mark.parametrize("coverage", ["complete", "partial"])
@pytest.mark.parametrize("operation", ["rename", "safeDelete"])
def test_runtime_matlab_mutation_evidence(tmp_path: Path, operation: str, coverage: str) -> None:
    """A conditional import must preserve confirmed conflicts in the same planning response."""
    _, harness, package = _resolve_server_repo_and_harness()
    root = tmp_path / "repo"
    target = root / "+pkgA" / "sharedFn.m"
    target.parent.mkdir(parents=True)
    files: list[dict[str, Any]] = []

    def add_file(path: Path, source: str, **details: Any) -> None:
        path.write_bytes(source.encode())
        files.append({"uri": path.as_uri(), "source": source, "lifecycleState": "closed", **details})

    # distinguish direct calls from literal dispatch
    add_file(target, "function sharedFn()\nend\n", pkg="pkgA")
    add_file(root / "caller.m", "function caller()\n    pkgA.sharedFn();\nend\n")
    add_file(
        root / "dynamicCaller.m",
        "function dynamicCaller()\n    feval('pkgA.sharedFn');\nend\n",
        codeInfo=_caller_code_info("dynamicCaller", 2, [_make_raw_ident(1, 4, "feval")], []),
    )
    if coverage == "partial":
        # the import and subsequent bare call both depend on the branch
        info = _caller_code_info("condCaller", 5, [_make_raw_ident(2, 8, "import"), _make_raw_ident(4, 4, "sharedFn")], ["flag"])
        info["conditionalBlocks"] = [
            {
                "range": [1, 4, 3, 7],
                "startKeywordRange": [1, 4, 1, 6],
                "endKeywordRange": [3, 4, 3, 7],
                "middleKeywordRanges": [],
            }
        ]
        add_file(
            root / "condCaller.m",
            "function condCaller(flag)\n    if flag\n        import pkgA.sharedFn\n    end\n    sharedFn();\nend\n",
            codeInfo=info,
        )

    # exercise the actual editor response over framed stdio
    ls, stats_path = _launch_paired_navigation_server(
        tmp_path,
        repo_root=root,
        fixture_payload={
            "workspaceRootUri": root.as_uri(),
            "indexWorkspace": True,
            "files": files,
            "pathMap": {"pkgA.sharedFn": target.as_uri()},
        },
        stdio_harness=harness,
        server_package_json=package,
    )
    try:
        ls.start()
        api = _make_navigation_api(ls)
        if operation == "rename":
            message = api.rename_symbol("sharedFn", "+pkgA/sharedFn.m", "movedFn")
            assert "Collisions (1)" in message and "string_dispatch_reference" in message, message
            assert message.count("Literal string-dispatch reference") == 1, message
            assert "zero-based" in message and "dynamicCaller.m:1" in message, message
        else:
            message = api.safe_delete_symbol("sharedFn", "+pkgA/sharedFn.m")
            assert "Blocking references (2)" in message and "caller.m" in message and "dynamicCaller.m" in message, message
        if coverage == "partial":
            assert "partial" in message and "Unresolved candidates (2)" in message, message
        else:
            assert "rejected" in message, message
        assert target.read_bytes() == b"function sharedFn()\nend\n"
    finally:
        ls.stop()
    stats = json.loads(stats_path.read_text(encoding="utf-8"))
    assert stats["rpcCounts"] == {"matlab/planMutation": 1}
    assert stats["planningAttempts"] == [1]
