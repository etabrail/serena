"""Paired mutation planning over framed MATLAB language-server stdio."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from solidlsp.ls import WorkspaceEditPlan
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.lsp_protocol_handler.lsp_types import LSPErrorCodes
from solidlsp.lsp_protocol_handler.server import LSPError
from solidlsp.navigation import BoundNameTarget, BoundPositionTarget, NavigationPosition
from test.solidlsp.matlab.test_matlab_navigation_contract import (
    _launch_paired_navigation_server,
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

        def plan(selection: BoundNameTarget | BoundPositionTarget) -> WorkspaceEditPlan:
            if operation == "rename":
                return mutations.plan_rename(selection, "freshName")
            result = mutations.plan_safe_delete(selection)
            assert result.can_delete and result.plan is not None, result
            return result.plan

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
        assert prepared.plan_token is not None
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
