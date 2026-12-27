"""Paired mutation planning over framed MATLAB language-server stdio."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from serena.code_editor import LanguageServerCodeEditor
from solidlsp.language_servers.matlab_mutation import MatlabAuthoritativeMutations
from solidlsp.language_servers.matlab_refusal import MatlabMutationRefusal
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.ls_utils import PathUtils
from solidlsp.lsp_protocol_handler.lsp_types import FileChangeType, LSPErrorCodes
from solidlsp.lsp_protocol_handler.server import LSPError
from solidlsp.mutations import (
    CommittedSyncFailedError,
    DocumentTextEdit,
    MutationPlan,
    MutationRefusal,
    RenameBindingConflict,
    RenameDestinationConflict,
    RenameRefusal,
    RenameResourceConflict,
    RenameSiteConflict,
    SafeDeleteRefusal,
    SealedPlan,
    StalePlan,
)
from solidlsp.navigation import BoundNameTarget, BoundPositionTarget, NavigationPosition, NavigationRange
from test.solidlsp.matlab.contract_fixtures import MatlabContractFixture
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
        assert list(prepared.plan_token.resources.file_hashes.values()) == [hashlib.sha256(current).hexdigest()]
        changes = prepared.workspace_edit["documentChanges"]
        assert len(changes) == 1 and "edits" in changes[0]
        edits = changes[0]["edits"]
        assert len(edits) == 1
        assert edits[0]["newText"] == ("freshName" if operation == "rename" else "")
        assert edits[0]["range"]["start"] == {"line": 3, "character": 9 if operation == "rename" else 0}
        assert isinstance(ls.validate_plan_freshness(prepared), SealedPlan)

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
        assert isinstance(ls.validate_plan_freshness(pending), StalePlan)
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


def _caller_code_info(
    name: str,
    end_line: int,
    references: list[dict[str, Any]],
    inputs: list[str],
    *,
    decl_col: int = 9,
    var_defs: list[dict[str, Any]] | None = None,
    var_refs: list[dict[str, Any]] | None = None,
    outputs: list[str] | None = None,
) -> dict[str, Any]:
    """Describe a caller with the identifiers that MATLAB reports outside string literals."""
    info = _make_script_code_info([])
    info["globalScope"]["functionScopes"].append(
        {
            "declarationNameId": {"name": name, "range": [0, decl_col, 0, decl_col + len(name)]},
            "range": [0, 0, end_line, 3],
            "isPublic": True,
            "isPrototype": False,
            "isConstructor": False,
            "isStaticMethod": False,
            "variableDefinitions": var_defs or [],
            "variableReferences": var_refs or [],
            "functionOrUnboundReferences": references,
            "globals": [],
            "nestedScopes": [],
            "inputArgs": inputs,
            "outputArgs": outputs or [],
            "argumentsBlocks": [],
        }
    )
    return info


def _mutation_refusal(tmp_path: Path, operation: str, case: str) -> str:
    """Request one mutation and verify that the refusal leaves the selected file unchanged."""
    _, harness, package = _resolve_server_repo_and_harness()
    root = tmp_path / "repo"
    target = root / "+pkgA" / "sharedFn.m"
    target.parent.mkdir(parents=True)
    files: list[dict[str, Any]] = []

    def add_file(path: Path, source: str, **details: Any) -> None:
        path.write_bytes(source.encode())
        files.append({"uri": path.as_uri(), "source": source, "lifecycleState": "closed", **details})

    def add_literal(path: Path) -> None:
        add_file(
            path,
            f"function {path.stem}()\n    feval('pkgA.sharedFn');\nend\n",
            codeInfo=_caller_code_info(path.stem, 2, [_make_raw_ident(1, 4, "feval")], []),
        )

    # keep the additional workspace in the analysis even when Serena excludes its callers
    extra = tmp_path / "extra"
    callers = root
    folders = [root.as_uri()]
    if case not in ("complete", "partial"):
        callers = extra / "ignored"
        callers.mkdir(parents=True)
        folders.append(extra.as_uri())
    add_file(target, "function sharedFn()\nend\n", pkg="pkgA")
    if case == "limit":
        for index in range(5):
            add_literal(callers / f"dynamicCaller{index}.m")
        add_literal(root / "visibleCaller.m")
    else:
        if case != "hidden-only":
            add_file(root / "caller.m", "function caller()\n    pkgA.sharedFn();\nend\n")
        add_literal(callers / "dynamicCaller.m")
    if case == "skipped":
        add_file(callers / "hiddenLarge.m", "x = 1;\n" * 100, markSkipped="File exceeds maxFileSizeForAnalysis.")
    if case in ("partial", "conditional"):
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
            callers / "condCaller.m",
            "function condCaller(flag)\n    if flag\n        import pkgA.sharedFn\n    end\n    sharedFn();\nend\n",
            codeInfo=info,
        )

    # exercise the actual editor response over framed stdio
    ls, stats_path = _launch_paired_navigation_server(
        tmp_path,
        repo_root=root,
        fixture_payload={
            "workspaceRootUri": root.as_uri(),
            "workspaceFolderUris": folders,
            "indexWorkspace": True,
            "files": files,
            "pathMap": {"pkgA.sharedFn": target.as_uri()},
        },
        stdio_harness=harness,
        server_package_json=package,
        ignored_paths=["ignored/**"] if case not in ("complete", "partial", "admitted") else [],
    )
    try:
        ls.start()
        api = _make_navigation_api(ls)
        if operation == "rename":
            message = api.rename_symbol("sharedFn", "+pkgA/sharedFn.m", "movedFn")
        else:
            message = api.safe_delete_symbol("sharedFn", "+pkgA/sharedFn.m")
        assert target.read_bytes() == b"function sharedFn()\nend\n"
    finally:
        ls.stop()
    stats = json.loads(stats_path.read_text(encoding="utf-8"))
    assert stats["rpcCounts"] == {"matlab/planMutation": 1}
    assert stats["planningAttempts"] == [1]
    return message


@pytest.mark.parametrize(
    ("relative_path", "source", "moved_relative_path"),
    [
        pytest.param("+pkgA/shared.m", "function shared()\n    disp('shared');\nend\n", "+pkgA/moved.m", id="function"),
        pytest.param(
            "+pkgA/@shared/shared.m",
            "classdef shared\n    properties, Label = 'shared', end\nend\n",
            "+pkgA/@moved/moved.m",
            id="class_folder",
        ),
    ],
)
def test_runtime_matlab_rename_lists_places_to_check(tmp_path: Path, relative_path: str, source: str, moved_relative_path: str) -> None:
    """A dynamic call which is unrelated as far as the source shows does not prevent a rename, but the message names it."""
    _, harness, package = _resolve_server_repo_and_harness()
    root, extra = tmp_path / "repo", tmp_path / "extra"
    target, caller, dispatcher = root / relative_path, root / "caller.m", root / "dispatch.m"
    hidden_dispatcher = extra / "ignored" / "hiddenDispatch.m"
    for folder in (target.parent, hidden_dispatcher.parent):
        folder.mkdir(parents=True)
    files: list[dict[str, Any]] = []

    def add_file(path: Path, source: str, **details: Any) -> None:
        path.write_bytes(source.encode())
        files.append({"uri": path.as_uri(), "source": source, "lifecycleState": "closed", **details})

    def add_dispatcher(path: Path) -> None:
        name = path.stem
        info = _caller_code_info(name, 2, [_make_raw_ident(1, 4, "feval")], ["task"], var_refs=[_make_raw_ident(1, 10, "task")])
        add_file(path, f"function {name}(task)\n    feval(task);\nend\n", codeInfo=info)

    if source.startswith("classdef"):
        add_file(target, source, pkg="pkgA", classDefFolder=target.parent.as_uri())
    else:
        info = _caller_code_info("shared", 2, [_make_raw_ident(1, 4, "disp")], []) | {"package": "pkgA"}
        add_file(target, source, codeInfo=info)
    add_file(caller, "function caller()\n    pkgA.shared();\nend\n")
    add_dispatcher(dispatcher)
    add_dispatcher(hidden_dispatcher)

    ls, _ = _launch_paired_navigation_server(
        tmp_path,
        repo_root=root,
        fixture_payload={
            "workspaceRootUri": root.as_uri(),
            "workspaceFolderUris": [root.as_uri(), extra.as_uri()],
            "indexWorkspace": True,
            "files": files,
            "pathMap": {"pkgA.shared": target.as_uri()},
        },
        stdio_harness=harness,
        server_package_json=package,
        ignored_paths=["ignored/**"],
    )
    try:
        ls.start()
        api = _make_navigation_api(ls)
        project = api._get_project()
        project.language_server_manager = None
        project.project_config.encoding = "utf-8"
        message = api._create_ls_code_editor().rename_symbol("shared", relative_path, "moved")
    finally:
        ls.stop()

    # the edits cover the verified uses only
    assert message.startswith("Successfully renamed 'shared' to 'moved'"), message
    assert (root / moved_relative_path).read_bytes() == source.replace("shared", "moved", 1).encode()
    assert caller.read_bytes() == b"function caller()\n    pkgA.moved();\nend\n"

    # the message locates the other places after the rename, but does not reveal an ignored file
    assert "Places to check (3) hidden=1" in message, message
    assert "\ndispatch.m:1 feval(task)" in message, message
    assert f"\n{moved_relative_path}:1 'shared'" in message, message
    assert "hiddenDispatch" not in message, message


@pytest.mark.parametrize("coverage", ["complete", "partial"])
@pytest.mark.parametrize("operation", ["rename", "safeDelete"])
def test_runtime_matlab_mutation_evidence(tmp_path: Path, operation: str, coverage: str) -> None:
    """A conditional import must preserve confirmed conflicts in the same planning response."""
    message = _mutation_refusal(tmp_path, operation, coverage)
    if operation == "rename":
        assert "Blocking references (1) by zero-based line and UTF-16 column" in message, message
        assert "Collisions" not in message, message
        assert "[string_dispatch] dynamicCaller.m:1:16 feval('pkgA.sharedFn')" in message, message
    else:
        assert "Blocking references (2) by zero-based line and UTF-16 column" in message, message
        assert "[identifier] caller.m:1:9" in message and "[string_dispatch] dynamicCaller.m:1:16" in message, message
    if coverage == "partial":
        assert "partial" in message and "Unresolved candidates (2)" in message, message
    else:
        assert "rejected" in message, message


@pytest.mark.parametrize("case", ["admitted", "mixed", "hidden-only", "conditional", "skipped", "limit"])
@pytest.mark.parametrize("operation", ["rename", "safeDelete"])
def test_runtime_matlab_mutation_admission(tmp_path: Path, operation: str, case: str) -> None:
    """Project rules control which evidence the editor can show for a refused mutation."""
    message = _mutation_refusal(tmp_path, operation, case)
    conflicts = "Blocking references"
    if case == "admitted":
        assert "rejected" in message and "dynamicCaller.m" in message, message
        if operation == "rename":
            assert "Blocking references (1)" in message and "feval('pkgA.sharedFn')" in message, message
        else:
            assert "Blocking references (2)" in message and "caller.m" in message, message
        return

    # check the entire response, including the heading and skipped-file diagnostics
    assert all(name not in message for name in ("dynamicCaller", "condCaller", "hiddenLarge", "ignored/")), message
    if case == "skipped":
        assert "partial" in message and "Reference scan did not run." in message, message
        assert "Skipped files (1)" in message and "hidden=1" in message, message
        return
    if case == "limit":
        assert "rejected" in message and f"{conflicts} (6)" in message and "hidden=5" in message, message
        assert "visibleCaller.m" in message, message
        return

    # the hidden literal still blocks the edit even when it is the only caller
    count = 1 if operation == "rename" or case == "hidden-only" else 2
    assert f"{conflicts} ({count})" in message and "hidden=1" in message, message
    assert "feval(" not in message and "pkgA.sharedFn" not in message, message
    if count == 2:
        assert "caller.m" in message, message
    if case == "conditional":
        assert "partial" in message and "Unresolved candidates (2)" in message and "hidden=2" in message, message
    else:
        assert "rejected" in message, message


@pytest.mark.parametrize(
    "case",
    ["write-admitted", "write-hidden", "destination-hidden", "stale-admitted", "stale-hidden", "sync-admitted", "sync-hidden"],
)
def test_runtime_matlab_mutation_transaction(tmp_path: Path, case: str) -> None:
    """Apply project rules to planned writes, stale dependencies and post-commit diagnostics."""
    _, harness, package = _resolve_server_repo_and_harness()
    stage, visibility = case.split("-")
    root = tmp_path / "repo"
    extra = tmp_path / "extra"
    ignored = extra / "ignored"
    target = root / "+pkgA" / "sharedFn.m"
    destination = target.with_name("movedFn.m")
    caller = (ignored if stage == "write" else root) / "caller.m"
    dependency = ignored / "dependency.m"
    target.parent.mkdir(parents=True)
    ignored.mkdir(parents=True)

    # include the second workspace in the server's analysis independently of the editor's ignore rules
    sources = {
        target: "function sharedFn()\nend\n",
        caller: "function caller()\n    pkgA.sharedFn();\nend\n",
        dependency: "function dependency()\nend\n",
    }
    files: list[dict[str, Any]] = []
    for path, source in sources.items():
        path.write_bytes(source.encode())
        spec = {"uri": path.as_uri(), "source": source, "lifecycleState": "closed"}
        if path == target:
            spec["pkg"] = "pkgA"
        files.append(spec)
    fixture: dict[str, Any] = {
        "workspaceRootUri": root.as_uri(),
        "workspaceFolderUris": [root.as_uri(), extra.as_uri()],
        "indexWorkspace": True,
        "files": files,
        "pathMap": {"pkgA.sharedFn": target.as_uri()},
    }
    changed = "function dependency()\n    x = 1;\nend\n"
    if stage == "stale":
        fixture["mutations"] = [
            {"trigger": "validatePlanFreshness", "onCall": 1, "kind": "bound_input_disk", "uri": dependency.as_uri(), "source": changed}
        ]
    if stage == "sync":
        fixture["syncFailedUris"] = [dependency.as_uri()]
    ignored_paths = ["**/movedFn.m"] if stage == "destination" else ["ignored/**"]
    ls, stats_path = _launch_paired_navigation_server(
        tmp_path,
        repo_root=root,
        fixture_payload=fixture,
        stdio_harness=harness,
        server_package_json=package,
        ignored_paths=ignored_paths if visibility == "hidden" else [],
    )
    try:
        ls.start()
        api = _make_navigation_api(ls)
        project = api._get_project()
        project.language_server_manager = None
        project.project_config.encoding = "utf-8"

        # run the editor's transaction across the planning, freshness and synchronization requests
        def rename() -> str:
            return api.rename_symbol("sharedFn", "+pkgA/sharedFn.m", "movedFn")

        if case == "write-admitted":
            assert "Successfully renamed" in rename()
        else:
            if stage == "sync":
                with pytest.raises(CommittedSyncFailedError) as committed:
                    rename()
                message = str(committed.value)
                retry_paths = [Path(PathUtils.uri_to_path(uri)) for uri in committed.value.failed_uris]
                assert retry_paths == ([dependency] if visibility == "admitted" else [])
            else:
                expected = "Mutation plan is stale" if stage == "stale" else "Mutation refused"
                with pytest.raises(ValueError, match=expected) as refused:
                    rename()
                message = str(refused.value)
            if visibility == "hidden":
                hidden = {"write": caller, "destination": destination}.get(stage, dependency)
                assert "hidden=1" in message and hidden.name not in message and "ignored/" not in message.replace("\\", "/"), message
            else:
                assert dependency.name in message, message
            assert "file://" not in message and str(tmp_path) not in message, message
    finally:
        ls.stop()

    # the editor must preserve the committed rename even if synchronization fails
    expected_calls = {"matlab/planMutation": 1}
    if stage in ("stale", "sync") or case == "write-admitted":
        expected_calls["matlab/validatePlanFreshness"] = 1
    if stage == "sync" or case == "write-admitted":
        expected_calls["matlab/syncAfterWorkspaceMutation"] = 1
        assert not target.exists()
        assert destination.read_bytes() == sources[target].replace("sharedFn", "movedFn").encode()
        assert caller.read_bytes() == sources[caller].replace("sharedFn", "movedFn").encode()
    else:
        assert not destination.exists()
        assert target.read_bytes() == sources[target].encode()
        assert caller.read_bytes() == sources[caller].encode()
    assert dependency.read_bytes() == (changed if stage == "stale" else sources[dependency]).encode()
    stats = json.loads(stats_path.read_text(encoding="utf-8"))
    assert stats["rpcCounts"] == expected_calls


def test_runtime_matlab_mutation_dense_rename_commit(tmp_path: Path) -> None:
    """Commit dense per-file edit batches and resolve the renamed declaration after synchronization."""
    _, harness, package = _resolve_server_repo_and_harness()
    root = tmp_path / "repo"
    root.mkdir()
    declaration = root / "oldFn.m"
    renamed_declaration = root / "betterName.m"
    caller = root / "caller.m"
    declaration_source = "function oldFn()\r\nend\r\n"
    caller_line = "x = '😀'; oldFn(); oldFn(); % oldFn"
    caller_source = (caller_line + "\r\n") * 25
    declaration.write_bytes(declaration_source.encode("utf-8"))
    caller.write_bytes(caller_source.encode("utf-8"))

    ls, stats_path = _launch_paired_navigation_server(
        tmp_path,
        repo_root=root,
        fixture_payload={
            "workspaceRootUri": root.as_uri(),
            "indexWorkspace": True,
            "files": [
                {"uri": declaration.as_uri(), "source": declaration_source, "lifecycleState": "closed"},
                {"uri": caller.as_uri(), "source": caller_source, "lifecycleState": "closed"},
            ],
            "pathMap": {"oldFn": declaration.as_uri(), "betterName": renamed_declaration.as_uri()},
        },
        stdio_harness=harness,
        server_package_json=package,
    )
    try:
        ls.start()
        api = _make_navigation_api(ls)
        project = api._get_project()
        project.language_server_manager = None
        project.project_config.encoding = "utf-8"
        editor = api._create_ls_code_editor()
        mutations = ls.get_authoritative_mutations()

        plan = mutations.plan_rename(editor._bind_mutation_target(ls, "oldFn.m", "oldFn"), "betterName")
        assert isinstance(plan, MutationPlan), plan
        changes = plan.workspace_edit["documentChanges"]
        text_changes = [change for change in changes if "edits" in change]
        edits_by_path = {Path(PathUtils.uri_to_path(change["textDocument"]["uri"])): change["edits"] for change in text_changes}
        assert set(edits_by_path) == {declaration, caller}
        assert len(edits_by_path[declaration]) == 1
        assert len(edits_by_path[caller]) == 50
        assert all(edit["newText"] == "betterName" for edits in edits_by_path.values() for edit in edits)
        assert changes[-1]["kind"] == "rename"

        editor._apply_workspace_edit_plan(ls, plan)

        assert renamed_declaration.read_bytes() == b"function betterName()\r\nend\r\n"
        expected_line = "x = '😀'; betterName(); betterName(); % oldFn"
        assert caller.read_bytes() == ((expected_line + "\r\n") * 25).encode("utf-8")

        # Resolve the new name against the post-sync index and plan from that fresh declaration.
        fresh_target = editor._bind_mutation_target(ls, "betterName.m", "betterName")
        assert isinstance(mutations.plan_rename(fresh_target, "finalName"), MutationPlan)
    finally:
        ls.stop()

    stats = json.loads(stats_path.read_text(encoding="utf-8"))
    assert stats["rpcCounts"] == {"matlab/planMutation": 2, "matlab/validatePlanFreshness": 1, "matlab/syncAfterWorkspaceMutation": 1}


@pytest.mark.parametrize(
    "case",
    ["nested-delete", "ignored-empty-dir", "intermediate-destination", "directory-stale"],
)
def test_runtime_matlab_mutation_directories(tmp_path: Path, case: str) -> None:
    """Apply the server-owned v34 directory inventory to admission, freshness and commit."""
    _, harness, package = _resolve_server_repo_and_harness()
    root = tmp_path / "repo"
    root.mkdir()

    class_name = "Solo" if case in ("nested-delete", "directory-stale") else "Old"
    cls_dir = root / f"@{class_name}"
    private_dir = cls_dir / "private"
    nested_dir = private_dir / "nested"
    if case == "nested-delete":
        nested_dir.mkdir(parents=True)
    else:
        private_dir.mkdir(parents=True)
    cls_file = cls_dir / f"{class_name}.m"
    cls_file.write_bytes(f"classdef {class_name}\nend\n".encode())
    ignored_paths = []
    if case == "ignored-empty-dir":
        ignored_paths = ["@Old/private"]
    elif case == "intermediate-destination":
        ignored_paths = ["**/New.m"]

    fixture: dict[str, Any] = {
        "workspaceRootUri": root.as_uri(),
        "indexWorkspace": True,
        "files": [
            {
                "uri": cls_file.as_uri(),
                "source": cls_file.read_text(encoding="utf-8"),
                "classDefFolder": cls_dir.as_uri(),
                "lifecycleState": "closed",
            }
        ],
        "pathMap": {class_name: cls_file.as_uri()},
    }
    ls, stats_path = _launch_paired_navigation_server(
        tmp_path,
        repo_root=root,
        fixture_payload=fixture,
        stdio_harness=harness,
        server_package_json=package,
        ignored_paths=ignored_paths,
    )
    try:
        ls.start()
        api = _make_navigation_api(ls)
        project = api._get_project()
        project.language_server_manager = None
        project.project_config.encoding = "utf-8"
        editor = api._create_ls_code_editor()
        mutations = ls.get_authoritative_mutations()
        relative = f"{cls_dir.name}/{cls_file.name}"
        target = editor._bind_mutation_target(ls, relative, class_name)

        if case == "nested-delete":
            plan = mutations.plan_safe_delete(target)
            assert isinstance(plan, MutationPlan), plan
            expected_dirs = [cls_dir, private_dir, nested_dir]
            assert [Path(PathUtils.uri_to_path(uri)) for uri in plan.plan_token.resources.directories] == expected_dirs
            message = editor.apply_safe_delete_plan(ls, class_name, plan)
            assert message.startswith("OK"), message
            assert not cls_dir.exists()
        elif case == "directory-stale":
            plan = mutations.plan_safe_delete(target)
            assert isinstance(plan, MutationPlan), plan
            assert [Path(PathUtils.uri_to_path(uri)) for uri in plan.plan_token.resources.directories] == [cls_dir, private_dir]
            # add an unobserved empty directory after planning; freshness must catch the drift
            (cls_dir / "surprise").mkdir()
            with pytest.raises(ValueError, match="Mutation plan is stale") as stale:
                editor.apply_safe_delete_plan(ls, class_name, plan)
            assert "A directory affected by the operation changed." in str(stale.value)
            assert cls_file.read_bytes() == f"classdef {class_name}\nend\n".encode()
            assert private_dir.is_dir()
        else:
            plan = mutations.plan_rename(target, "New")
            assert isinstance(plan, MutationPlan), plan
            assert [Path(PathUtils.uri_to_path(uri)) for uri in plan.plan_token.resources.directories] == [cls_dir, private_dir]
            with pytest.raises(ValueError, match="Mutation refused") as refused:
                editor._apply_workspace_edit_plan(ls, plan)
            if case == "ignored-empty-dir":
                assert "hidden=1" in str(refused.value), str(refused.value)
            else:
                # both the intermediate file name and the final file name are excluded
                assert "hidden=2" in str(refused.value), str(refused.value)
            assert cls_dir.is_dir() and cls_file.exists() and not (root / "@New").exists()
    finally:
        ls.stop()

    stats = json.loads(stats_path.read_text(encoding="utf-8"))
    assert stats["planningAttempts"] == [1]
    if case == "nested-delete":
        assert stats["rpcCounts"] == {
            "matlab/planMutation": 1,
            "matlab/validatePlanFreshness": 1,
            "matlab/syncAfterWorkspaceMutation": 1,
        }
    elif case == "directory-stale":
        assert stats["rpcCounts"] == {"matlab/planMutation": 1, "matlab/validatePlanFreshness": 1}
    else:
        assert stats["rpcCounts"] == {"matlab/planMutation": 1}


@pytest.mark.parametrize(
    ("protected_subdir", "operation", "root_order"),
    [
        (protected, operation, order)
        for protected in ("@Solo", "@Solo/private")
        for operation in ("rename", "safeDelete")
        for order in ("parent-first", "root-first")
    ],
    ids=[
        f"{protected}-{operation}-{order}"
        for protected in ("@Solo", "@Solo/private")
        for operation in ("rename", "safeDelete")
        for order in ("parent-first", "root-first")
    ],
)
def test_runtime_matlab_mutation_workspace_roots(tmp_path: Path, protected_subdir: str, operation: str, root_order: str) -> None:
    """Refuse moving or deleting an exact or containing workspace root regardless of folder order."""
    _, harness, package = _resolve_server_repo_and_harness()
    root = tmp_path / "repo"
    cls_dir = root / "@Solo"
    priv_dir = cls_dir / "private"
    priv_dir.mkdir(parents=True)
    cls_file = cls_dir / "Solo.m"
    source = "classdef Solo\nend\n"
    cls_file.write_bytes(source.encode())

    protected = root / protected_subdir
    folders = [root.as_uri(), protected.as_uri()] if root_order == "parent-first" else [protected.as_uri(), root.as_uri()]
    ls, stats_path = _launch_paired_navigation_server(
        tmp_path,
        repo_root=root,
        fixture_payload={
            "workspaceRootUri": root.as_uri(),
            "workspaceFolderUris": folders,
            "indexWorkspace": True,
            "files": [
                {
                    "uri": cls_file.as_uri(),
                    "source": source,
                    "classDefFolder": cls_dir.as_uri(),
                    "lifecycleState": "closed",
                }
            ],
            "pathMap": {"Solo": cls_file.as_uri()},
        },
        stdio_harness=harness,
        server_package_json=package,
    )
    try:
        ls.start()
        api = _make_navigation_api(ls)
        relative = f"@Solo/{cls_file.name}"
        if operation == "rename":
            message = api.rename_symbol("Solo", relative, "New")
        else:
            message = api.safe_delete_symbol("Solo", relative)

        action = "rename" if operation == "rename" else "delete"
        assert message == f"Cannot safely {action} Solo (unsupported). The operation would move or delete a workspace root.", message
        assert str(tmp_path) not in message and "file://" not in message
        assert cls_file.read_bytes() == source.encode()
        assert priv_dir.is_dir()
        assert not (root / "@New").exists()
    finally:
        ls.stop()

    stats = json.loads(stats_path.read_text(encoding="utf-8"))
    assert stats["rpcCounts"] == {"matlab/planMutation": 1}
    assert stats["planningAttempts"] == [1]


def test_runtime_matlab_mutation_sibling_workspace_root(tmp_path: Path) -> None:
    """Plan a class rename when a sibling @Class folder sharing the name prefix is a workspace root."""
    _, harness, package = _resolve_server_repo_and_harness()
    root = tmp_path / "repo"
    cls_dir = root / "@Solo"
    priv_dir = cls_dir / "private"
    priv_dir.mkdir(parents=True)
    cls_file = cls_dir / "Solo.m"
    source = "classdef Solo\nend\n"
    cls_file.write_bytes(source.encode())
    sibling_dir = root / "@Solo2"
    sibling_dir.mkdir()
    sibling_file = sibling_dir / "Solo2.m"
    sibling_source = "classdef Solo2\nend\n"
    sibling_file.write_bytes(sibling_source.encode())

    ls, stats_path = _launch_paired_navigation_server(
        tmp_path,
        repo_root=root,
        fixture_payload={
            "workspaceRootUri": root.as_uri(),
            "workspaceFolderUris": [root.as_uri(), sibling_dir.as_uri()],
            "indexWorkspace": True,
            "files": [
                {
                    "uri": cls_file.as_uri(),
                    "source": source,
                    "classDefFolder": cls_dir.as_uri(),
                    "lifecycleState": "closed",
                },
                {
                    "uri": sibling_file.as_uri(),
                    "source": sibling_source,
                    "classDefFolder": sibling_dir.as_uri(),
                    "lifecycleState": "closed",
                },
            ],
            "pathMap": {"Solo": cls_file.as_uri(), "Solo2": sibling_file.as_uri()},
        },
        stdio_harness=harness,
        server_package_json=package,
    )
    try:
        ls.start()
        api = _make_navigation_api(ls)
        project = api._get_project()
        project.language_server_manager = None
        project.project_config.encoding = "utf-8"
        editor = api._create_ls_code_editor()
        mutations = ls.get_authoritative_mutations()
        target = editor._bind_mutation_target(ls, "@Solo/Solo.m", "Solo")
        plan = mutations.plan_rename(target, "New")
        assert isinstance(plan, MutationPlan), plan

        changes = plan.workspace_edit["documentChanges"]
        renames = [change for change in changes if "kind" in change and change["kind"] == "rename"]
        assert [(Path(PathUtils.uri_to_path(change["oldUri"])), Path(PathUtils.uri_to_path(change["newUri"]))) for change in renames] == [
            (cls_file, cls_dir / "New.m"),
            (cls_dir, root / "@New"),
        ]
        assert [Path(PathUtils.uri_to_path(uri)) for uri in plan.plan_token.resources.directories] == [cls_dir, priv_dir]
        assert cls_file.read_bytes() == source.encode()
        assert sibling_file.read_bytes() == sibling_source.encode()
        assert not (root / "@New").exists()
    finally:
        ls.stop()

    stats = json.loads(stats_path.read_text(encoding="utf-8"))
    assert stats["rpcCounts"] == {"matlab/planMutation": 1}
    assert stats["planningAttempts"] == [1]


def test_runtime_matlab_mutation_committed_class_folder_move(tmp_path: Path) -> None:
    """Commit a class-folder move with one watcher/sync view and reusable destination indexes."""
    _, harness, package = _resolve_server_repo_and_harness()
    root = tmp_path / "repo"
    old_dir = root / "@Solo"
    old_dir.mkdir(parents=True)
    old_class = old_dir / "Solo.m"
    old_method = old_dir / "helper.m"
    sibling_dir = root / "@Solo2"
    sibling_dir.mkdir()
    sibling_class = sibling_dir / "Solo2.m"
    class_source = "classdef Solo\n    methods (Static)\n        out = helper()\n    end\nend\n"
    method_source = "function out = helper()\n    out = 1;\nend\n"
    sibling_source = "classdef Solo2\nend\n"
    old_class.write_bytes(class_source.encode())
    old_method.write_bytes(method_source.encode())
    sibling_class.write_bytes(sibling_source.encode())
    new_dir = root / "@Fresh"
    new_class = new_dir / "Fresh.m"
    new_method = new_dir / "helper.m"

    ls, stats_path = _launch_paired_navigation_server(
        tmp_path,
        repo_root=root,
        fixture_payload={
            "workspaceRootUri": root.as_uri(),
            "indexWorkspace": True,
            "files": [
                {
                    "uri": old_class.as_uri(),
                    "source": class_source,
                    "classDefFolder": old_dir.as_uri(),
                    "lifecycleState": "closed",
                },
                {
                    "uri": old_method.as_uri(),
                    "source": method_source,
                    "classDefFolder": old_dir.as_uri(),
                    "isExternalClassMethod": True,
                    "lifecycleState": "closed",
                },
                {
                    "uri": sibling_class.as_uri(),
                    "source": sibling_source,
                    "classDefFolder": sibling_dir.as_uri(),
                    "lifecycleState": "closed",
                },
            ],
            "pathMap": {"Solo": old_class.as_uri(), "Solo2": sibling_class.as_uri(), "Fresh": new_class.as_uri()},
        },
        stdio_harness=harness,
        server_package_json=package,
    )
    try:
        ls.start()
        api = _make_navigation_api(ls)
        project = api._get_project()
        project.language_server_manager = None
        project.project_config.encoding = "utf-8"
        editor = api._create_ls_code_editor()
        mutations = ls.get_authoritative_mutations()

        plan = mutations.plan_rename(editor._bind_mutation_target(ls, "@Solo/Solo.m", "Solo"), "Fresh")
        assert isinstance(plan, MutationPlan), plan
        editor._apply_workspace_edit_plan(ls, plan)

        assert not old_dir.exists()
        assert new_class.read_text(encoding="utf-8") == class_source.replace("Solo", "Fresh")
        assert new_method.read_text(encoding="utf-8") == method_source
        assert sibling_class.read_text(encoding="utf-8") == sibling_source

        # Bind and plan at the moved class and method to exercise their fresh indexed layout.
        fresh_class = editor._bind_mutation_target(ls, "@Fresh/Fresh.m", "Fresh")
        assert isinstance(mutations.plan_rename(fresh_class, "FreshAgain"), MutationPlan)
        fresh_method = editor._bind_mutation_target(ls, "@Fresh/helper.m", "helper")
        assert isinstance(mutations.plan_rename(fresh_method, "helperAgain"), MutationPlan)
    finally:
        ls.stop()

    stats = json.loads(stats_path.read_text(encoding="utf-8"))
    assert stats["rpcCounts"] == {
        "matlab/planMutation": 3,
        "matlab/validatePlanFreshness": 1,
        "matlab/syncAfterWorkspaceMutation": 1,
    }
    assert len(stats["watchedFileBatches"]) == 1
    events = stats["watchedFileBatches"][0]
    event_rank = {FileChangeType.Deleted: 0, FileChangeType.Created: 1, FileChangeType.Changed: 2}
    assert [event_rank[event["type"]] for event in events] == sorted(event_rank[event["type"]] for event in events)
    event_paths = [Path(PathUtils.uri_to_path(event["uri"])) for event in events]
    assert (old_dir / "Fresh.m") not in event_paths  # absent before and after: no intermediate destination event
    assert sibling_class not in event_paths
    assert event_paths.count(old_class) == 1 and event_paths.count(old_method) == 1
    assert event_paths.count(new_class) == 1 and event_paths.count(new_method) == 1
    assert stats["syncMutationUris"] == [list(dict.fromkeys(event["uri"] for event in events))]
    assert len(stats["syncEligibleFileKeys"]) == 1
    eligible_keys = stats["syncEligibleFileKeys"][0]
    assert any(str(new_class).casefold() in key.casefold() for key in eligible_keys)
    assert any(str(new_method).casefold() in key.casefold() for key in eligible_keys)
    assert not any(str(old_class).casefold() in key.casefold() for key in eligible_keys)
    assert not any(str(old_method).casefold() in key.casefold() for key in eligible_keys)
    assert any(
        any(str(new_class).casefold() in member.casefold() for member in contributions)
        and any(str(new_method).casefold() in member.casefold() for member in contributions)
        for class_contributions in stats["syncClassContributions"]
        for contributions in class_contributions.values()
    )


@pytest.mark.parametrize("case", ["rename", "safeDelete", "reject-legacy-token", "immutable-ops"])
def test_runtime_matlab_mutation_inventory(tmp_path: Path, case: str) -> None:
    """Exercise the v35 resource inventory and the single immutable execution plan end to end."""
    _, harness, package = _resolve_server_repo_and_harness()
    root = tmp_path / "repo"
    root.mkdir()
    cls_dir = root / "@Solo"
    private_dir = cls_dir / "private"
    private_dir.mkdir(parents=True)
    cls_file = cls_dir / "Solo.m"
    cls_source = "classdef Solo\nend\n"
    cls_file.write_bytes(cls_source.encode())
    main_file = root / "main.m"
    main_source = "function main()\nend\n\nfunction f0()\nend\n"
    main_file.write_bytes(main_source.encode())

    ls, stats_path = _launch_paired_navigation_server(
        tmp_path,
        repo_root=root,
        fixture_payload={
            "workspaceRootUri": root.as_uri(),
            "indexWorkspace": True,
            "files": [
                {
                    "uri": cls_file.as_uri(),
                    "source": cls_source,
                    "classDefFolder": cls_dir.as_uri(),
                    "lifecycleState": "closed",
                },
                {"uri": main_file.as_uri(), "source": main_source, "lifecycleState": "closed"},
            ],
            "pathMap": {"Solo": cls_file.as_uri()},
        },
        stdio_harness=harness,
        server_package_json=package,
    )
    try:
        ls.start()
        api = _make_navigation_api(ls)
        project = api._get_project()
        project.language_server_manager = None
        project.project_config.encoding = "utf-8"
        editor = api._create_ls_code_editor()
        mutations = ls.get_authoritative_mutations()

        if case == "safeDelete":
            plan = mutations.plan_safe_delete(editor._bind_mutation_target(ls, "@Solo/Solo.m", "Solo"))
            assert isinstance(plan, MutationPlan), plan
            inventory_hashes = {Path(PathUtils.uri_to_path(uri)): sha for uri, sha in plan.plan_token.resources.files}
            assert inventory_hashes == {cls_file: hashlib.sha256(cls_source.encode()).hexdigest()}
            assert [Path(PathUtils.uri_to_path(uri)) for uri in plan.plan_token.resources.directories] == [cls_dir, private_dir]
            message = editor.apply_safe_delete_plan(ls, "Solo", plan)
            assert message.startswith("OK"), message
            assert not cls_dir.exists()
        else:
            plan = mutations.plan_rename(editor._bind_mutation_target(ls, "main.m", "f0"), "freshName")
            assert isinstance(plan, MutationPlan), plan
            inventory_hashes = {Path(PathUtils.uri_to_path(uri)): sha for uri, sha in plan.plan_token.resources.files}
            assert inventory_hashes == {main_file: hashlib.sha256(main_source.encode()).hexdigest()}
            assert plan.plan_token.resources.directories == ()
            (operation,) = plan.operations
            assert isinstance(operation, DocumentTextEdit)
            assert Path(PathUtils.uri_to_path(operation.uri)) == main_file

            if case == "rename":
                apply_res = editor._apply_workspace_edit_plan(ls, plan)
                assert len(apply_res.executed_operations) == 1
                assert b"freshName" in main_file.read_bytes()
            elif case == "reject-legacy-token":
                legacy = {"planId": "p", "editDigest": "a" * 64, "touchedFileHashes": {}, "touchedDirectoryUris": []}
                with pytest.raises(SolidLSPException, match="planToken requires exactly"):
                    MatlabAuthoritativeMutations._parse_plan_token(legacy)
                stranger = root / "stranger.m"
                stranger.write_bytes(b"function stranger()\nend\n")
                bad_operations = dataclasses.replace(plan.operations[0], uri=stranger.as_uri())
                bad_plan = dataclasses.replace(plan, operations=(bad_operations,))
                with pytest.raises(SolidLSPException, match="outside the plan inventory"):
                    ls.admit_mutation_plan(bad_plan)
            else:
                # the decoded operations are immutable and isolated from the wire edit
                with pytest.raises(dataclasses.FrozenInstanceError):
                    operation.uri = (root / "other.m").as_uri()  # type: ignore[misc]
                plan.workspace_edit["documentChanges"][0]["edits"][0]["newText"] = "tampered"
                assert plan.operations[0].edits[0]["newText"] == "freshName"  # type: ignore[index]
                with pytest.raises(SolidLSPException, match="does not match the plan's editDigest"):
                    ls.validate_plan_freshness(plan)
    finally:
        ls.stop()

    stats = json.loads(stats_path.read_text(encoding="utf-8"))
    assert stats["planningAttempts"] == [1]
    expected_calls = {"matlab/planMutation": 1}
    if case in ("rename", "safeDelete"):
        expected_calls["matlab/validatePlanFreshness"] = 1
        expected_calls["matlab/syncAfterWorkspaceMutation"] = 1
    assert stats["rpcCounts"] == expected_calls


@pytest.mark.parametrize(
    "case",
    ["script", "caller", "missing", "effects", "changed", "local", "ignored", "unrelated"],
)
def test_runtime_matlab_reference_causes(tmp_path: Path, case: str) -> None:
    """Unresolved script causes stay consistent across reference search, rename refusal and safe-delete refusal."""
    _, harness, package = _resolve_server_repo_and_harness()
    root = tmp_path / "repo"
    root.mkdir()

    foo_source = "function y = foo(x)\ny = x;\nend\n"
    caller_source = "function useSetup()\n    run('setup.m');\n    y = foo(1);\nend\n"
    sources: dict[Path, str] = {}
    files: list[dict[str, Any]] = []
    path_map: dict[str, str] = {}

    def add_file(name: str, source: str, code_info: dict[str, Any]) -> Path:
        path = root / name
        path.write_bytes(source.encode("utf-8"))
        sources[path] = source
        files.append({"uri": path.as_uri(), "source": source, "lifecycleState": "closed", "codeInfo": code_info})
        return path

    def add_script(name: str, var_name: str) -> Path:
        source = f"{var_name} = [10 20];\n"
        info = _make_script_code_info([], var_defs=[_make_raw_ident(0, 0, var_name)])
        info["globalScope"]["variableReferences"] = [_make_raw_ident(0, 0, var_name)]
        path = add_file(name, source, info)
        path_map[Path(name).stem] = path.as_uri()
        return path

    target_rel, target_line, target_col = "foo.m", 0, 14
    if case == "caller":
        setup_info = _make_script_code_info([_make_raw_ident(0, 4, "foo")], var_defs=[_make_raw_ident(0, 0, "y")])
        setup_info["globalScope"]["variableReferences"] = [_make_raw_ident(0, 0, "y")]
        setup_path = add_file("setup.m", "y = foo(1);\n", setup_info)
        path_map["setup"] = setup_path.as_uri()
        caller_info = _caller_code_info(
            "useSetup",
            3,
            [_make_raw_ident(2, 4, "run")],
            [],
            var_defs=[_make_raw_ident(1, 4, "foo")],
            var_refs=[_make_raw_ident(1, 4, "foo")],
        )
        add_file("useSetup.m", "function useSetup()\n    foo = [10 20];\n    run('setup.m');\nend\n", caller_info)
    elif case == "effects":
        setup_path = add_file("setup.m", "clear foo;\n", _make_script_code_info([_make_raw_ident(0, 0, "clear")]))
        path_map["setup"] = setup_path.as_uri()
        add_file(
            "useSetup.m",
            caller_source,
            _caller_code_info(
                "useSetup",
                3,
                [_make_raw_ident(1, 4, "run"), _make_raw_ident(2, 8, "foo")],
                [],
                var_defs=[_make_raw_ident(2, 4, "y")],
                outputs=["y"],
            ),
        )
    elif case == "changed":
        add_script("setup.m", "foo")
        overwrite_info = _make_script_code_info([], var_defs=[_make_raw_ident(0, 0, "p")])
        overwrite_info["globalScope"]["variableReferences"] = [_make_raw_ident(0, 0, "p")]
        overwrite_path = add_file("overwrite.m", "p = 'other.m';\n", overwrite_info)
        path_map["overwrite"] = overwrite_path.as_uri()
        changed_info = _caller_code_info(
            "useSetup",
            5,
            [_make_raw_ident(2, 4, "run"), _make_raw_ident(3, 4, "run"), _make_raw_ident(4, 8, "foo")],
            [],
            var_defs=[_make_raw_ident(1, 4, "p"), _make_raw_ident(4, 4, "y")],
            var_refs=[_make_raw_ident(1, 4, "p"), _make_raw_ident(3, 8, "p")],
            outputs=["y"],
        )
        add_file(
            "useSetup.m",
            "function useSetup()\n    p = 'setup.m';\n    run('overwrite.m');\n    run(p);\n    y = foo(1);\nend\n",
            changed_info,
        )
    elif case == "local":
        add_script("setup.m", "foo")
        local_info = _caller_code_info("useSetup", 2, [_make_raw_ident(1, 4, "run")], [])
        local_info["globalScope"]["functionScopes"].append(
            {
                "declarationNameId": {"name": "foo", "range": [4, 13, 4, 16]},
                "range": [4, 0, 6, 3],
                "isPublic": False,
                "isPrototype": False,
                "isConstructor": False,
                "isStaticMethod": False,
                "variableDefinitions": [],
                "variableReferences": [],
                "functionOrUnboundReferences": [],
                "globals": [],
                "nestedScopes": [],
                "inputArgs": ["x"],
                "outputArgs": ["y"],
                "argumentsBlocks": [],
            }
        )
        add_file("useSetup.m", "function useSetup()\n    run('setup.m');\nend\n\nfunction y = foo(x)\ny = x;\nend\n", local_info)
        target_rel, target_line, target_col = "useSetup.m", 4, 14
    else:
        if case != "missing":
            add_script("setup.m", "bar" if case == "unrelated" else "foo")
        add_file(
            "useSetup.m",
            caller_source,
            _caller_code_info(
                "useSetup",
                3,
                [_make_raw_ident(1, 4, "run"), _make_raw_ident(2, 8, "foo")],
                [],
                var_defs=[_make_raw_ident(2, 4, "y")],
                outputs=["y"],
            ),
        )

    if case != "local":
        foo_path = add_file("foo.m", foo_source, _caller_code_info("foo", 2, [], ["x"], decl_col=13, outputs=["y"]))
        path_map["foo"] = foo_path.as_uri()

    ls, stats_path = _launch_paired_navigation_server(
        tmp_path,
        repo_root=root,
        fixture_payload={
            "workspaceRootUri": root.as_uri(),
            "workingDirectory": str(root),
            "indexWorkspace": True,
            "files": files,
            "pathMap": path_map,
        },
        stdio_harness=harness,
        server_package_json=package,
        ignored_paths=["useSetup.m"] if case == "ignored" else [],
    )
    refusals: list[MutationRefusal] = []
    wire_candidates: list[tuple[str, object]] = []
    real_decode = MatlabMutationRefusal.decode

    def capture_decode(self: MatlabMutationRefusal, payload: dict[str, Any], operation: Any) -> MutationRefusal:
        decoded = real_decode(self, payload, operation)
        refusals.append(decoded)
        return decoded

    try:
        ls.start()
        real_send_request = ls.server.send_request

        def capture_send_request(method: str, params: dict[str, Any] | None = None) -> Any:
            result = real_send_request(method, params)
            if method in {"matlab/referencesWithStatus", "matlab/planMutation"}:
                assert isinstance(result, dict)
                wire_candidates.append((method, result.get("unresolvedCandidates")))
            return result

        api = _make_navigation_api(ls)
        project = api._get_project()
        project.language_server_manager = None
        project.project_config.encoding = "utf-8"
        with (
            patch.object(MatlabMutationRefusal, "decode", capture_decode),
            patch.object(ls.server, "send_request", side_effect=capture_send_request),
        ):
            refs = ls.request_references_with_status(target_rel, target_line, target_col)
            # safe-delete first so an applied primary-function rename cannot move foo.m before deletion is checked
            delete_message = api.safe_delete_symbol("foo", target_rel)
            rename_message = api.rename_symbol("foo", target_rel, "renamedFoo")
    finally:
        ls.stop()

    stats = json.loads(stats_path.read_text(encoding="utf-8"))
    expected_rpcs = {"matlab/referencesWithStatus": 1, "matlab/planMutation": 2}
    if case == "unrelated":
        expected_rpcs.update({"matlab/validatePlanFreshness": 1, "matlab/syncAfterWorkspaceMutation": 1})
    assert stats["rpcCounts"] == expected_rpcs
    assert stats["planningAttempts"] == [1, 1]

    if case == "unrelated":
        assert wire_candidates == [
            ("matlab/referencesWithStatus", []),
            ("matlab/planMutation", []),
            ("matlab/planMutation", None),
        ]
        assert refs.coverage.status == "complete"
        assert len(refs.locations) == 1 and refs.locations[0]["relativePath"] == "useSetup.m"
        assert refs.coverage.unresolved_candidates == ()
        assert rename_message.startswith("Successfully renamed 'foo' to 'renamedFoo'"), rename_message
        assert "Blocking references (1)" in delete_message and "useSetup.m" in delete_message, delete_message
        assert refusals[0].unresolved_candidates == () and refusals[0].scan == "complete"
        return

    expected_cause = {
        "script": "script_variable_conflict",
        "caller": "caller_variable_conflict",
        "missing": "script_target_unresolved",
        "effects": "script_effects_unverified",
        "changed": "script_argument_uncertain",
        "local": "script_scope_uncertain",
        "ignored": "script_variable_conflict",
    }[case]
    expected_explanation = {
        "script": "The script defines a variable that conflicts with the selected name.",
        "caller": "A caller variable can change how the script resolves the selected name.",
        "missing": "MATLAB could not verify the script target.",
        "effects": "MATLAB resolved the script but could not verify its effects.",
        "changed": "An earlier script may have changed the value passed to 'run'.",
        "local": "The script may affect references to the selected symbol in this scope.",
        "ignored": "The script defines a variable that conflicts with the selected name.",
    }[case]
    run_line, run_end_col, run_expr = {
        "caller": (2, 18, "run('setup.m')"),
        "changed": (3, 10, "run(p)"),
    }.get(case, (1, 18, "run('setup.m')"))
    search_candidates = wire_candidates[0][1]
    assert isinstance(search_candidates, list) and len(search_candidates) == 1
    search_candidate = search_candidates[0]
    assert isinstance(search_candidate, dict) and isinstance(search_candidate["uri"], str)
    expected_wire_candidate = {
        "uri": search_candidate["uri"],
        "range": {
            "start": {"line": run_line, "character": 4},
            "end": {"line": run_line, "character": run_end_col},
        },
        "expression": run_expr,
        "causeCode": expected_cause,
    }
    assert wire_candidates == [
        ("matlab/referencesWithStatus", [expected_wire_candidate]),
        ("matlab/planMutation", [expected_wire_candidate]),
        ("matlab/planMutation", [expected_wire_candidate]),
    ]
    expected_uses = 1 if case in ("missing", "effects", "changed") else 0
    assert len(refs.locations) == expected_uses
    if expected_uses:
        assert refs.locations[0]["relativePath"] == "useSetup.m"
    assert refs.coverage.status == "partial"
    assert len(refusals) == 2
    delete_refusal, rename_refusal = refusals
    assert isinstance(delete_refusal, SafeDeleteRefusal)
    assert len(delete_refusal.blocking_sites) == expected_uses
    if expected_uses:
        assert delete_refusal.blocking_sites[0].relative_path == "useSetup.m"
        assert delete_refusal.blocking_sites[0].role == "identifier"
    assert isinstance(rename_refusal, RenameRefusal)
    # confirmed identifier sites block deletion only; literal string/script dispatch blocks both
    assert rename_refusal.blocking_sites == ()
    assert rename_refusal.collisions == ()

    def assert_candidate(cand: Any) -> None:
        assert cand.relative_path == "useSetup.m"
        assert (cand.range.start.line, cand.range.start.character, cand.range.end.line, cand.range.end.character) == (
            run_line,
            4,
            run_line,
            run_end_col,
        )
        assert cand.expression == run_expr
        assert cand.cause_code == expected_cause
        assert cand.reason == expected_explanation

    if case == "ignored":
        assert refs.coverage.unresolved_candidates == ()
        assert [d.kind for d in refs.coverage.dropped_diagnostics] == ["unresolved_candidates"]
        for message in (rename_message, delete_message):
            assert "Unresolved candidates (1) hidden=1" in message, message
            assert "run(" not in message and "useSetup.m" not in message and "file://" not in message, message
        for refusal in refusals:
            assert refusal.code == "partial" and refusal.reason_code == "references_incomplete" and refusal.scan == "partial"
            assert refusal.unresolved_candidates == ()
            assert [d.kind for d in refusal.dropped_diagnostics] == ["unresolved_candidates"]
    else:
        assert len(refs.coverage.unresolved_candidates) == 1
        assert_candidate(refs.coverage.unresolved_candidates[0])
        for message in (rename_message, delete_message):
            expected_line = (
                f"Unresolved candidates (1) including {run_expr}. The script defines a variable that conflicts with the selected name."
                if case == "script"
                else f"Unresolved candidates (1) including {run_expr}. {expected_explanation}"
            )
            assert expected_line in message, message
        for refusal in refusals:
            assert refusal.code == "partial" and refusal.reason_code == "references_incomplete" and refusal.scan == "partial"
            assert len(refusal.unresolved_candidates) == 1
            assert_candidate(refusal.unresolved_candidates[0])

    for path, source in sources.items():
        assert path.read_bytes() == source.encode("utf-8")


@pytest.mark.parametrize("case", ["mixed", "two-literals", "hidden", "partial", "direct", "collision", "imports", "metaclass"])
def test_runtime_matlab_mutation_blockers(tmp_path: Path, case: str) -> None:
    """Render confirmed blocking sites with role and column separately from rename collisions."""
    server_repo, harness, package = _resolve_server_repo_and_harness()
    root = tmp_path / "repo"
    root.mkdir()

    files: list[dict[str, Any]] = []
    path_map: dict[str, str] = {}
    target_rel, target_col, target_name, new_name = "foo.m", 9, "foo", "freshName"

    def add_file(name: str, source: str, code_info: dict[str, Any] | None = None, **extra: Any) -> Path:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(source.encode("utf-8"))
        spec: dict[str, Any] = {"uri": path.as_uri(), "source": source, "lifecycleState": "closed", **extra}
        if code_info is not None:
            spec["codeInfo"] = code_info
        files.append(spec)
        return path

    def add_caller(source: str, refs: list[tuple[int, int, str]]) -> Path:
        return add_file(
            "caller.m",
            source,
            _caller_code_info("caller", 2, [_make_raw_ident(line, col, name) for line, col, name in refs], []),
        )

    if case in ("mixed", "hidden", "partial"):
        foo_path = add_file("foo.m", "function foo()\nend\n", _caller_code_info("foo", 2, [], []))
        path_map["foo"] = foo_path.as_uri()
        add_caller("function caller()\n    foo(); feval('foo');\nend\n", [(1, 4, "foo"), (1, 11, "feval")])
        if case == "partial":
            add_file(
                "uncertain.m",
                "function uncertain(f)\n    feval(f);\nend\n",
                _caller_code_info("uncertain", 2, [_make_raw_ident(1, 4, "feval")], ["f"]),
            )
    elif case == "two-literals":
        foo_path = add_file("foo.m", "function foo()\nend\n", _caller_code_info("foo", 2, [], []))
        path_map["foo"] = foo_path.as_uri()
        add_caller("function caller()\n    feval('foo'); feval('foo');\nend\n", [(1, 4, "feval"), (1, 18, "feval")])
    elif case in ("direct", "collision"):
        foo_path = add_file("foo.m", "function foo()\nend\n", _caller_code_info("foo", 2, [], []))
        path_map["foo"] = foo_path.as_uri()
        add_caller("function caller()\n    foo();\nend\n", [(1, 4, "foo")])
        if case == "collision":
            add_file("freshName.m", "function freshName()\nend\n", _caller_code_info("freshName", 2, [], []))
    elif case == "imports":
        fixture = MatlabContractFixture.NAVIGATION.load(server_repo)["fixtures"]["recursive_and_imports"]
        target_rel, target_col, target_name, new_name = "+pkg/target.m", 13, "target", "renamedTarget"
        pkg_spec = fixture["pkgTarget"]
        add_file(target_rel, pkg_spec["source"], pkg="pkg")
        user_spec = fixture["usesPkg"]
        add_file(
            user_spec["relativePath"],
            user_spec["source"],
            _caller_code_info(
                "uses_pkg",
                3,
                [_make_raw_ident(1, 4, "import"), _make_raw_ident(1, 11, "pkg.target"), _make_raw_ident(2, 8, "target")],
                [],
                decl_col=13,
                outputs=["y"],
            ),
        )
        path_map["pkg.target"] = (root / target_rel).as_uri()
    else:  # metaclass
        target_rel, target_col, target_name, new_name = "Widget.m", 9, "Widget", "FreshWidget"
        widget_path = add_file("Widget.m", "classdef Widget\nend\n")
        add_file("caller.m", "function caller()\n    m = ?Widget;\nend\n", _caller_code_info("caller", 2, [], []))
        path_map["Widget"] = widget_path.as_uri()

    ls, stats_path = _launch_paired_navigation_server(
        tmp_path,
        repo_root=root,
        fixture_payload={
            "workspaceRootUri": root.as_uri(),
            "indexWorkspace": True,
            "files": files,
            "pathMap": path_map,
        },
        stdio_harness=harness,
        server_package_json=package,
        ignored_paths=["caller.m"] if case == "hidden" else [],
    )
    refusals: list[MutationRefusal] = []
    real_decode = MatlabMutationRefusal.decode

    def capture_decode(self: MatlabMutationRefusal, payload: dict[str, Any], operation: Any) -> MutationRefusal:
        decoded = real_decode(self, payload, operation)
        refusals.append(decoded)
        return decoded

    try:
        ls.start()
        api = _make_navigation_api(ls)
        project = api._get_project()
        project.language_server_manager = None
        project.project_config.encoding = "utf-8"
        with patch.object(MatlabMutationRefusal, "decode", capture_decode):
            nav = ls.get_authoritative_navigation()
            snapshot, _ = nav.capture_source_view(target_rel)
            refs = nav.resolve_references(
                BoundPositionTarget(source=snapshot, position=NavigationPosition(line=0, character=target_col)),
                include_declaration=False,
                include_imports=True,
            )
            delete_message = api.safe_delete_symbol(target_name, target_rel)
            rename_message = api.rename_symbol(target_name, target_rel, new_name)
    finally:
        ls.stop()

    stats = json.loads(stats_path.read_text(encoding="utf-8"))
    expected_rpcs: dict[str, int] = {"matlab/referencesWithStatus": 1, "matlab/planMutation": 2}
    if case in ("direct", "imports", "metaclass"):
        expected_rpcs.update({"matlab/validatePlanFreshness": 1, "matlab/syncAfterWorkspaceMutation": 1})
    assert stats["rpcCounts"] == expected_rpcs
    assert stats["planningAttempts"] == [1, 1]
    assert len(refusals) == (1 if case in ("direct", "imports", "metaclass") else 2)
    delete_refusal = refusals[0]
    assert isinstance(delete_refusal, SafeDeleteRefusal)
    rename_refusal = refusals[1] if len(refusals) > 1 else None

    def site_coords(refusal: MutationRefusal) -> list[tuple[str, int, int, str, str | None]]:
        return [
            (s.relative_path.replace("\\", "/"), s.range.start.line, s.range.start.character, s.role, s.expression)
            for s in refusal.blocking_sites
        ]

    if case == "mixed":
        expected = [
            ("caller.m", 1, 4, "identifier", None),
            ("caller.m", 1, 18, "string_dispatch", "feval('foo')"),
        ]
        assert refs.coverage.status == "complete"
        assert site_coords(delete_refusal) == expected
        assert delete_message == (
            "Cannot safely delete foo (rejected). Active references remain.\n"
            "Blocking references (2) by zero-based line and UTF-16 column\n"
            "[identifier] caller.m:1:4\n"
            "[string_dispatch] caller.m:1:18 feval('foo')"
        )
        assert rename_refusal is not None and site_coords(rename_refusal) == expected[1:]
        assert rename_message == (
            "Cannot safely rename foo (rejected). Some references cannot be updated automatically.\n"
            "Blocking references (1) by zero-based line and UTF-16 column\n"
            "[string_dispatch] caller.m:1:18 feval('foo')"
        )
    elif case == "two-literals":
        expected = [
            ("caller.m", 1, 11, "string_dispatch", "feval('foo')"),
            ("caller.m", 1, 25, "string_dispatch", "feval('foo')"),
        ]
        assert site_coords(delete_refusal) == expected
        assert rename_refusal is not None
        assert site_coords(rename_refusal) == expected
        for message in (delete_message, rename_message):
            assert "Blocking references (2) by zero-based line and UTF-16 column" in message
            assert "[string_dispatch] caller.m:1:11 feval('foo')" in message
            assert "[string_dispatch] caller.m:1:25 feval('foo')" in message
    elif case == "hidden":
        assert refs.coverage.status == "partial"
        assert delete_refusal.scan == "complete" and rename_refusal is not None and rename_refusal.scan == "complete"
        assert site_coords(delete_refusal) == []
        assert site_coords(rename_refusal) == []
        assert delete_refusal.dropped_sites == ("ignored_path", "ignored_path")
        assert rename_refusal.dropped_sites == ("ignored_path",)
        assert "Blocking references (2) hidden=2" in delete_message
        assert "Blocking references (1) hidden=1" in rename_message
        for message in (delete_message, rename_message):
            assert all(token not in message for token in ("caller", "1:18", "feval", "file://", str(tmp_path)))
    elif case == "partial":
        assert refs.coverage.status == "partial"
        assert len(refs.coverage.unresolved_candidates) == 1
        assert refs.coverage.unresolved_candidates[0].cause_code == "dynamic_dispatch"
        assert delete_refusal.code == "partial" and delete_refusal.reason_code == "references_incomplete"
        assert rename_refusal is not None and rename_refusal.code == "partial" and rename_refusal.reason_code == "references_incomplete"
        expected_partial = [
            ("caller.m", 1, 4, "identifier", None),
            ("caller.m", 1, 18, "string_dispatch", "feval('foo')"),
        ]
        assert site_coords(delete_refusal) == expected_partial
        assert site_coords(rename_refusal) == expected_partial[1:]
        for message, count in ((delete_message, 2), (rename_message, 1)):
            assert "Reference scan was partial." in message
            assert f"Blocking references ({count}) by zero-based line and UTF-16 column" in message
            assert "Unresolved candidates (1) including feval(f)." in message
    elif case == "direct":
        assert refs.coverage.status == "complete"
        assert site_coords(delete_refusal) == [("caller.m", 1, 4, "identifier", None)]
        assert "[identifier] caller.m:1:4" in delete_message
        assert rename_message.startswith("Successfully renamed 'foo' to 'freshName'"), rename_message
    elif case == "collision":
        assert refs.coverage.status == "complete"
        assert site_coords(delete_refusal) == [("caller.m", 1, 4, "identifier", None)]
        assert isinstance(rename_refusal, RenameRefusal)
        assert rename_refusal.reason_code == "rename_collision"
        assert rename_refusal.blocking_sites == ()
        (resource,) = rename_refusal.collisions
        assert isinstance(resource, RenameResourceConflict)
        assert resource.relative_path == "freshName.m"
        assert resource.causes == ("destination_exists", "filesystem_shadowing")
        assert rename_refusal.dropped_collisions == ()
        assert rename_message == (
            "Cannot safely rename foo (rejected). The proposed name conflicts with existing code.\n"
            "Collisions (1)\n"
            "[destination_exists, filesystem_shadowing] freshName.m The destination exists and shadows the proposed name."
        )
    elif case == "imports":
        assert refs.coverage.status == "complete"
        assert site_coords(delete_refusal) == [
            ("+pkg/target.m", 2, 12, "identifier", None),
            ("uses_pkg.m", 1, 15, "import", None),
            ("uses_pkg.m", 2, 8, "identifier", None),
        ]
        assert "[import] uses_pkg.m:1:15" in delete_message
        assert rename_message.startswith("Successfully renamed 'target' to 'renamedTarget'"), rename_message
    else:  # metaclass
        assert refs.coverage.status == "complete"
        assert site_coords(delete_refusal) == [("caller.m", 1, 9, "metaclass", None)]
        assert "[metaclass] caller.m:1:9" in delete_message
        assert rename_message.startswith("Successfully renamed 'Widget' to 'FreshWidget'"), rename_message

    if case != "hidden":
        nav_sites = [(occ.relative_path.replace("\\", "/"), occ.range, occ.role) for occ in refs.occurrences]
        delete_sites = [(s.relative_path.replace("\\", "/"), s.range, s.role) for s in delete_refusal.blocking_sites]
        assert delete_sites == nav_sites
        if rename_refusal is not None:
            rename_sites = [(s.relative_path.replace("\\", "/"), s.range, s.role) for s in rename_refusal.blocking_sites]
            assert rename_sites == [site for site in nav_sites if site[2] in ("string_dispatch", "run_script")]


@pytest.mark.parametrize(
    "case",
    ["folders", "ignored-package", "ignored-both", "all-three", "ignored-file", "class-move", "retry", "case-only"],
)
def test_runtime_matlab_rename_resource_conflicts(tmp_path: Path, case: str) -> None:
    """Group v43 filesystem conflicts per path, count hidden paths once, and inspect a case-only rename without applying it."""
    _, harness, package = _resolve_server_repo_and_harness()
    root = tmp_path / "repo"
    root.mkdir()

    sources: dict[Path, bytes] = {}
    files: list[dict[str, Any]] = []
    path_map: dict[str, str] = {}

    def add_file(name: str, source: str, code_info: dict[str, Any] | None = None, **extra: Any) -> Path:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        raw = source.encode("utf-8")
        path.write_bytes(raw)
        sources[path] = raw
        spec: dict[str, Any] = {"uri": path.as_uri(), "source": source, "lifecycleState": "closed", **extra}
        if code_info is not None:
            spec["codeInfo"] = code_info
        files.append(spec)
        return path

    ignored_paths: list[str] = []
    expected_attempts = [1]
    expected_wire: list[tuple[str, list[str]]] = []
    if case == "class-move":
        target_rel, target_name, new_name = "@Old/Old.m", "Old", "freshName"
        target_path = add_file(
            target_rel,
            "classdef Old\nend\n",
            classDefFolder=(root / "@Old").as_uri(),
        )
        path_map["Old"] = target_path.as_uri()
        add_file("@Old/freshName.m", "function freshName(obj)\nend\n")
        add_file("+freshName/helper.m", "function helper()\nend\n", pkg="freshName")
        add_file("@freshName/freshName.m", "classdef freshName\nend\n", classDefFolder=(root / "@freshName").as_uri())
        expected_wire = [
            ("@Old/freshName.m", ["destination_exists", "filesystem_shadowing"]),
            ("@freshName", ["destination_exists", "filesystem_shadowing"]),
            ("+freshName", ["filesystem_shadowing"]),
        ]
    else:
        target_rel, target_name, new_name = "foo.m", "foo", "Foo" if case == "case-only" else "freshName"
        target_path = add_file("foo.m", "function foo()\nend\n", _caller_code_info("foo", 2, [], []))
        path_map["foo"] = target_path.as_uri()
        add_file(
            "caller.m",
            "function caller()\n    foo();\nend\n",
            _caller_code_info("caller", 2, [_make_raw_ident(1, 4, "foo")], []),
        )
        if case in ("all-three", "ignored-file"):
            add_file("freshName.m", "function freshName()\nend\n", _caller_code_info("freshName", 2, [], []))
            expected_wire.append(("freshName.m", ["destination_exists", "filesystem_shadowing"]))
        if case not in ("case-only", "ignored-file"):
            add_file("+freshName/helper.m", "function helper()\nend\n", pkg="freshName")
            add_file("@freshName/freshName.m", "classdef freshName\nend\n", classDefFolder=(root / "@freshName").as_uri())
            expected_wire.extend([("+freshName", ["filesystem_shadowing"]), ("@freshName", ["filesystem_shadowing"])])
        if case in ("ignored-package", "ignored-both"):
            ignored_paths.append("+freshName/**")
        if case == "ignored-both":
            ignored_paths.append("@freshName/**")
        if case == "ignored-file":
            ignored_paths.append("freshName.m")
        if case == "retry":
            expected_attempts = [2]

    wire_records: list[tuple[str, list[str]]] = []
    refusals: list[RenameRefusal] = []
    real_decode = MatlabMutationRefusal.decode

    def capture_decode(self: MatlabMutationRefusal, payload: dict[str, Any], operation: Any) -> MutationRefusal:
        if operation == "rename":
            wire_records.extend(
                (Path(PathUtils.uri_to_path(item["uri"])).relative_to(root).as_posix(), item["causes"]) for item in payload["collisions"]
            )
        decoded = real_decode(self, payload, operation)
        if isinstance(decoded, RenameRefusal):
            refusals.append(decoded)
        return decoded

    ls, stats_path = _launch_paired_navigation_server(
        tmp_path,
        repo_root=root,
        fixture_payload={
            "workspaceRootUri": root.as_uri(),
            "indexWorkspace": True,
            "files": files,
            "pathMap": path_map,
            **(
                {"mutations": [{"trigger": "planMutation", "onRequest": 1, "onCall": 1, "kind": "resolver_cache_epoch"}]}
                if case == "retry"
                else {}
            ),
        },
        stdio_harness=harness,
        server_package_json=package,
        ignored_paths=ignored_paths,
    )
    try:
        ls.start()
        api = _make_navigation_api(ls)
        project = api._get_project()
        project.language_server_manager = None
        project.project_config.encoding = "utf-8"
        with patch.object(MatlabMutationRefusal, "decode", capture_decode):
            if case == "case-only":
                nav = ls.get_authoritative_navigation()
                call_snapshot, _ = nav.capture_source_view("caller.m")
                target = BoundPositionTarget(source=call_snapshot, position=NavigationPosition(line=1, character=4))
                result = ls.get_authoritative_mutations().plan_rename(target, new_name)
                assert isinstance(result, MutationPlan), result
                changes = result.workspace_edit["documentChanges"]
                text_edits = {
                    os.path.normcase(PathUtils.uri_to_path(change["textDocument"]["uri"])): change["edits"]
                    for change in changes
                    if "edits" in change
                }
                assert text_edits[os.path.normcase(str(root / "caller.m"))][0]["newText"] == "Foo"
                assert text_edits[os.path.normcase(str(target_path))][0]["newText"] == "Foo"
                renames = [
                    (Path(PathUtils.uri_to_path(change["oldUri"])), Path(PathUtils.uri_to_path(change["newUri"])))
                    for change in changes
                    if change.get("kind") == "rename"
                ]
                assert len(renames) == 1
                old_path, new_path = renames[0]
                assert (os.path.normcase(str(old_path.parent)), old_path.name) == (os.path.normcase(str(root)), "foo.m")
                assert (os.path.normcase(str(new_path.parent)), new_path.name) == (os.path.normcase(str(root)), "Foo.m")
                for path, raw in sources.items():
                    assert path.read_bytes() == raw
                assert sorted(p.name for p in root.iterdir()) == ["caller.m", "foo.m"]
            else:
                message = api.rename_symbol(target_name, target_rel, new_name)
    finally:
        ls.stop()

    stats = json.loads(stats_path.read_text(encoding="utf-8"))
    assert stats["rpcCounts"] == {"matlab/planMutation": 1}
    assert stats["planningAttempts"] == expected_attempts
    if case == "case-only":
        assert wire_records == []
        return
    assert wire_records == expected_wire

    explanations = {
        ("destination_exists",): "The destination already exists.",
        ("filesystem_shadowing",): "The destination conflicts with an existing file or folder.",
        ("destination_exists", "filesystem_shadowing"): "The destination exists and shadows the proposed name.",
    }
    visible_lines: list[str] = []
    hidden = 0
    for path, causes in expected_wire:
        if (
            (path.startswith("+freshName") and case in ("ignored-package", "ignored-both"))
            or (path.startswith("@freshName") and case == "ignored-both")
            or (path == "freshName.m" and case == "ignored-file")
        ):
            hidden += 1
        else:
            visible_lines.append(f"[{', '.join(causes)}] {path.replace('/', os.sep)} {explanations[tuple(causes)]}")

    (refusal,) = refusals
    assert refusal.reason_code == "rename_collision"
    assert len(refusal.collisions) == len(visible_lines)
    assert refusal.dropped_collisions == ("ignored_path",) * hidden
    for collision, line in zip(refusal.collisions, visible_lines, strict=True):
        assert isinstance(collision, RenameResourceConflict)
        assert f"[{', '.join(collision.causes)}] {collision.relative_path} {collision.message}" == line

    heading = f"Collisions ({len(expected_wire)})" + (f" hidden={hidden}" if hidden else "")
    expected_message = "\n".join(
        [
            f"Cannot safely rename {target_name} (rejected). The proposed name conflicts with existing code.",
            heading,
            *visible_lines,
        ]
    )
    assert message == expected_message
    if case in ("ignored-both", "ignored-file"):
        for token in ("freshName", "destination_exists", "filesystem_shadowing", "file://", str(tmp_path)):
            assert token not in message
    for path, raw in sources.items():
        assert path.read_bytes() == raw


def _fn_scope(
    name: str,
    line: int,
    end_line: int,
    *,
    public: bool = False,
    indent: int = 0,
    decl_col: int | None = None,
    refs: list[dict[str, Any]] | None = None,
    nested: list[dict[str, Any]] | None = None,
    inputs: list[str] | None = None,
    outputs: list[str] | None = None,
    globals_: list[str] | None = None,
    var_defs: list[dict[str, Any]] | None = None,
    var_refs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Describe one MATLAB function scope with its physical declaration identifier range."""
    col = indent + len("function ") if decl_col is None else decl_col
    return {
        "declarationNameId": {"name": name, "range": [line, col, line, col + len(name)]},
        "range": [line, indent, end_line, indent + 3],
        "isPublic": public,
        "isPrototype": False,
        "isConstructor": False,
        "isStaticMethod": False,
        "variableDefinitions": var_defs or [],
        "variableReferences": var_refs or [],
        "functionOrUnboundReferences": refs or [],
        "globals": globals_ or [],
        "nestedScopes": nested or [],
        "inputArgs": inputs or [],
        "outputArgs": outputs or [],
        "argumentsBlocks": [],
    }


def _fn_range(start_line: int, start_col: int, end_col: int) -> dict[str, Any]:
    return {"start": {"line": start_line, "character": start_col}, "end": {"line": start_line, "character": end_col}}


_BINDING_LABELS = {
    "variable": "A variable or parameter uses this name.",
    "explicit_import": "An explicit import uses this name.",
    "primary_function": "The name conflicts with the primary function.",
    "local_function": "A local function uses this name.",
    "nested_function": "A nested function uses this name.",
    "bare": "The rename would change an existing unqualified reference.",
}


def _binding_collision(tag: str, line: int, start_col: int, end_col: int, uri: str) -> dict[str, Any]:
    range_ = _fn_range(line, start_col, end_col)
    if tag == "bare":
        return {"kind": "site_conflict", "cause": "shadows_bare_reference", "uri": uri, "range": range_}
    return {"kind": "binding_conflict", "bindingKind": tag, "uri": uri, "range": range_}


def _run_paired_binding_case(
    tmp_path: Path,
    *,
    target_name: str,
    new_name: str,
    lines: list[str],
    scopes: list[dict[str, Any]],
    expected: list[tuple[str, int, int, int]] | None = None,
    expected_message: str | None = None,
    position_target: tuple[int, int] | None = None,
    expected_edits: list[tuple[tuple[int, int, int, int], str]] | None = None,
    global_refs: list[dict[str, Any]] | None = None,
    global_var_defs: list[dict[str, Any]] | None = None,
    extra_files: dict[str, str] | None = None,
    mapped_symbols: dict[str, str] | None = None,
    retry: bool = False,
) -> None:
    """Verify one v46 binding refusal or successful plan with closed files, indexing and exact attempt budgets."""
    _, harness, package = _resolve_server_repo_and_harness()
    root = tmp_path / "repo"
    root.mkdir()
    target = root / "demo.m"
    target_uri = target.as_uri()

    files: list[dict[str, Any]] = []
    path_map = {"demo": target_uri}
    for rel_path, source in (extra_files or {}).items():
        path = root / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(source.encode("utf-8"))
        files.append({"uri": path.as_uri(), "source": source, "lifecycleState": "closed"})
    for symbol, rel_path in (mapped_symbols or {}).items():
        path_map[symbol] = (root / rel_path).as_uri()

    original = ("\n".join(lines) + "\n").encode("utf-8")
    target.write_bytes(original)
    code_info = _make_script_code_info(global_refs or [], var_defs=global_var_defs)
    code_info["globalScope"]["functionScopes"] = scopes
    files.insert(0, {"uri": target_uri, "source": original.decode("utf-8"), "lifecycleState": "closed", "codeInfo": code_info})

    raw_payloads: list[dict[str, Any]] = []
    decoded_refusals: list[RenameRefusal] = []
    real_decode = MatlabMutationRefusal.decode

    def capture_decode(self: MatlabMutationRefusal, payload: dict[str, Any], operation: Any) -> MutationRefusal:
        raw_payloads.append(payload)
        decoded = real_decode(self, payload, operation)
        assert isinstance(decoded, RenameRefusal)
        decoded_refusals.append(decoded)
        return decoded

    ls, stats_path = _launch_paired_navigation_server(
        tmp_path,
        repo_root=root,
        fixture_payload={
            "workspaceRootUri": root.as_uri(),
            "indexWorkspace": True,
            "files": files,
            "pathMap": path_map,
            **({"mutations": [{"trigger": "planMutation", "onRequest": 1, "onCall": 1, "kind": "resolver_cache_epoch"}]} if retry else {}),
        },
        stdio_harness=harness,
        server_package_json=package,
    )
    try:
        ls.start()
        api = _make_navigation_api(ls)
        project = api._get_project()
        project.language_server_manager = None
        project.project_config.encoding = "utf-8"
        rendered = ""
        with patch.object(MatlabMutationRefusal, "decode", capture_decode):
            if position_target is not None:
                nav = ls.get_authoritative_navigation()
                snapshot, _ = nav.capture_source_view("demo.m")
                selection = BoundPositionTarget(
                    source=snapshot,
                    position=NavigationPosition(line=position_target[0], character=position_target[1]),
                )
                if expected_edits is not None:
                    plan_result = ls.get_authoritative_mutations().plan_rename(selection, new_name)
                    assert isinstance(plan_result, MutationPlan), plan_result
                    assert raw_payloads == [] and decoded_refusals == []
                else:
                    refusal_result = ls.get_authoritative_mutations().plan_rename(selection, new_name)
                    assert isinstance(refusal_result, RenameRefusal), refusal_result
                    rendered = LanguageServerCodeEditor._format_mutation_refusal(target_name, refusal_result)
            else:
                rendered = api.rename_symbol(target_name, "demo.m", new_name)
    finally:
        ls.stop()

    assert target.read_bytes() == original
    for rel_path, source in (extra_files or {}).items():
        assert (root / rel_path).read_bytes() == source.encode("utf-8")
    stats = json.loads(stats_path.read_text(encoding="utf-8"))
    assert stats["rpcCounts"] == {"matlab/planMutation": 1}
    assert stats["planningAttempts"] == [2 if retry else 1]

    if expected_edits is not None:
        changes = plan_result.workspace_edit["documentChanges"]
        assert len(changes) == 1
        change = changes[0]
        assert "edits" in change and PathUtils.uri_to_path(change["textDocument"]["uri"]) == str(target)
        edits = sorted(
            (
                (e["range"]["start"]["line"], e["range"]["start"]["character"], e["range"]["end"]["line"], e["range"]["end"]["character"]),
                e["newText"],
            )
            for e in change["edits"]
        )
        assert edits == sorted(expected_edits)
        return

    assert expected is not None
    expected_wire = [_binding_collision(tag, sl, sc, ec, target_uri) for tag, sl, sc, ec in expected]
    (payload,) = raw_payloads
    assert payload["outcome"] == "refused"
    assert payload["code"] == "rejected"
    assert payload["reasonCode"] == "rename_collision"
    assert payload["scan"] == "complete"
    wire_collisions = [{**c, "uri": os.path.normcase(PathUtils.uri_to_path(c["uri"]))} for c in payload["collisions"]]
    expected_collisions = [{**c, "uri": os.path.normcase(str(target))} for c in expected_wire]
    assert wire_collisions == expected_collisions

    (refusal,) = decoded_refusals
    assert refusal.code == "rejected"
    assert refusal.reason_code == "rename_collision"
    assert refusal.scan == "complete"
    assert refusal.dropped_collisions == ()
    assert len(refusal.collisions) == len(expected)
    for collision, (tag, sl, sc, ec) in zip(refusal.collisions, expected, strict=True):
        expected_range = NavigationRange(
            start=NavigationPosition(line=sl, character=sc),
            end=NavigationPosition(line=sl, character=ec),
        )
        assert collision.relative_path == "demo.m"
        assert collision.range == expected_range
        assert collision.message == _BINDING_LABELS[tag]
        if tag == "bare":
            assert isinstance(collision, RenameSiteConflict)
            assert collision.cause == "shadows_bare_reference"
            assert collision.related_path is None
        else:
            assert isinstance(collision, RenameBindingConflict)
            assert collision.kind == "binding_conflict"
            assert collision.binding_kind == tag

    if expected_message is None:
        expected_message = "\n".join(
            [
                f"Cannot safely rename {target_name} (rejected). The proposed name conflicts with existing code.",
                f"Collisions ({len(expected)}) by zero-based line and UTF-16 column",
                *(
                    f"[{'shadows_bare_reference' if tag == 'bare' else tag}] demo.m:{sl}:{sc} {_BINDING_LABELS[tag]}"
                    for tag, sl, sc, _ in expected
                ),
            ]
        )
    assert rendered == expected_message


@pytest.mark.parametrize(
    "case",
    ["local", "extra", "primary", "mixed", "nested-target", "two-parents", "parameter", "unrelated", "retry", "fresh"],
)
def test_runtime_matlab_rename_function_conflicts(tmp_path: Path, case: str) -> None:
    """Cases 201-210: report each conflicting function declaration once as a binding_conflict."""
    base_lines = [
        "function demo()",
        "    helper();",
        "end",
        "function helper()",
        "end",
        "function taken()",
        "end",
    ]
    demo_refs = [_make_raw_ident(1, 4, "helper")]
    other_taken_refs = [_make_raw_ident(10, 4, "taken"), _make_raw_ident(10, 13, "taken")]
    target_name = "helper"
    new_name = "taken"
    position_target: tuple[int, int] | None = None
    expected: list[tuple[str, int, int, int]] | None
    expected_edits: list[tuple[tuple[int, int, int, int], str]] | None = None
    if case in ("local", "retry"):
        lines = base_lines
        scopes = [
            _fn_scope("demo", 0, 2, public=True, refs=demo_refs),
            _fn_scope("helper", 3, 4),
            _fn_scope("taken", 5, 6),
        ]
        expected = [("local_function", 5, 9, 14)]
    elif case == "extra":
        lines = [*base_lines, "function extra()", "end"]
        scopes = [
            _fn_scope("demo", 0, 2, public=True, refs=demo_refs),
            _fn_scope("helper", 3, 4),
            _fn_scope("taken", 5, 6),
            _fn_scope("extra", 7, 8),
        ]
        expected = [("local_function", 5, 9, 14)]
    elif case == "primary":
        lines = base_lines[:5]
        scopes = [
            _fn_scope("demo", 0, 2, public=True, refs=demo_refs),
            _fn_scope("helper", 3, 4),
        ]
        new_name = "demo"
        expected = [("primary_function", 0, 9, 13)]
    elif case == "mixed":
        lines = [
            *base_lines,
            "function extra()",
            "end",
            "function other()",
            "    taken(); taken();",
            "end",
        ]
        scopes = [
            _fn_scope("demo", 0, 2, public=True, refs=demo_refs),
            _fn_scope("helper", 3, 4),
            _fn_scope("taken", 5, 6),
            _fn_scope("extra", 7, 8),
            _fn_scope("other", 9, 11, refs=other_taken_refs),
        ]
        expected = [("local_function", 5, 9, 14), ("bare", 10, 4, 9), ("bare", 10, 13, 18)]
    elif case == "nested-target":
        lines = [
            "function demo()",
            "    helper();",
            "    function helper()",
            "    end",
            "    function taken()",
            "    end",
            "end",
            "function other()",
            "    function taken()",
            "    end",
            "end",
        ]
        scopes = [
            _fn_scope(
                "demo",
                0,
                6,
                public=True,
                refs=demo_refs,
                nested=[_fn_scope("helper", 2, 3, indent=4), _fn_scope("taken", 4, 5, indent=4)],
            ),
            _fn_scope("other", 7, 10, nested=[_fn_scope("taken", 8, 9, indent=4)]),
        ]
        expected = [("nested_function", 4, 13, 18)]
    elif case == "two-parents":
        lines = [
            "function demo()",
            "    helper();",
            "    function taken()",
            "    end",
            "end",
            "function helper()",
            "end",
            "function other()",
            "    function taken()",
            "    end",
            "end",
        ]
        scopes = [
            _fn_scope("demo", 0, 4, public=True, refs=demo_refs, nested=[_fn_scope("taken", 2, 3, indent=4)]),
            _fn_scope("helper", 5, 6),
            _fn_scope("other", 7, 10, nested=[_fn_scope("taken", 8, 9, indent=4)]),
        ]
        expected = [("nested_function", 2, 13, 18), ("nested_function", 8, 13, 18)]
    elif case == "parameter":
        lines = [
            "function demo()",
            "    function taken()",
            "    end",
            "    function worker(x)",
            "    end",
            "end",
        ]
        scopes = [
            _fn_scope(
                "demo",
                0,
                5,
                public=True,
                nested=[
                    _fn_scope("taken", 1, 2, indent=4),
                    _fn_scope("worker", 3, 4, indent=4, inputs=["x"], var_defs=[_make_raw_ident(3, 20, "x")]),
                ],
            )
        ]
        target_name = "x"
        position_target = (3, 20)
        expected = [("nested_function", 1, 13, 18)]
    elif case == "unrelated":
        lines = [
            "function demo()",
            "    helper();",
            "    function helper()",
            "    end",
            "end",
            "function other()",
            "    function taken()",
            "    end",
            "end",
        ]
        scopes = [
            _fn_scope("demo", 0, 4, public=True, refs=demo_refs, nested=[_fn_scope("helper", 2, 3, indent=4)]),
            _fn_scope("other", 5, 8, nested=[_fn_scope("taken", 6, 7, indent=4)]),
        ]
        position_target = (2, 13)
        expected = None
        expected_edits = [((1, 4, 1, 10), "taken"), ((2, 13, 2, 19), "taken")]
    else:  # fresh
        lines = base_lines
        scopes = [
            _fn_scope("demo", 0, 2, public=True, refs=demo_refs),
            _fn_scope("helper", 3, 4),
            _fn_scope("taken", 5, 6),
        ]
        new_name = "freshName"
        position_target = (3, 9)
        expected = None
        expected_edits = [((1, 4, 1, 10), "freshName"), ((3, 9, 3, 15), "freshName")]

    _run_paired_binding_case(
        tmp_path,
        target_name=target_name,
        new_name=new_name,
        lines=lines,
        scopes=scopes,
        expected=expected,
        position_target=position_target,
        expected_edits=expected_edits,
        retry=case == "retry",
    )


_IMPORT_MIXED_MESSAGE = (
    "Cannot safely rename helper (rejected). The proposed name conflicts with existing code.\n"
    "Collisions (3) by zero-based line and UTF-16 column\n"
    "[explicit_import] demo.m:1:15 An explicit import uses this name.\n"
    "[shadows_bare_reference] demo.m:10:8 The rename would change an existing unqualified reference.\n"
    "[shadows_bare_reference] demo.m:10:17 The rename would change an existing unqualified reference."
)


@pytest.mark.parametrize(
    "case",
    ["single", "inherited", "mixed", "siblings", "override", "parameter", "quoted", "multi", "both", "wildcard", "retry", "fresh"],
)
def test_runtime_matlab_rename_import_conflicts(tmp_path: Path, case: str) -> None:
    """Cases 211-222: report each effective exact import once at its last component alongside nested functions and calls."""
    pkg_taken = {"+pkg/taken.m": "function taken()\nend\n"}
    extra_files = pkg_taken
    mapped_symbols = {"pkg.taken": "+pkg/taken.m"}
    import_refs = [_make_raw_ident(1, 4, "import")]
    helper_ref = [_make_raw_ident(2, 4, "helper")]
    target_name = "helper"
    new_name = "taken"
    position_target: tuple[int, int] | None = None
    expected: list[tuple[str, int, int, int]] | None
    expected_edits: list[tuple[tuple[int, int, int, int], str]] | None = None

    if case == "single":
        lines = [
            "function demo()",
            "    import pkg.taken",
            "    helper();",
            "end",
            "function helper()",
            "end",
        ]
        scopes = [
            _fn_scope("demo", 0, 3, public=True, refs=[*import_refs, *helper_ref]),
            _fn_scope("helper", 4, 5),
        ]
        expected = [("explicit_import", 1, 15, 20)]
    elif case in ("inherited", "retry", "fresh") or case in ("mixed", "quoted", "multi", "wildcard"):
        lines = [
            "function demo()",
            "    import pkg.taken",
            "    helper();",
            "    function child1()",
            "    end",
            "end",
            "function helper()",
            "end",
        ]
        if case == "quoted":
            lines[1] = "    import('pkg.taken');"
        elif case == "multi":
            lines[1] = "    import pkg.free pkg.taken"
            extra_files = {**pkg_taken, "+pkg/free.m": "function free()\nend\n"}
            mapped_symbols["pkg.free"] = "+pkg/free.m"
        elif case == "wildcard":
            lines[1] = "    import pkg.*"
        demo_refs = [*import_refs, *helper_ref]
        scopes = [
            _fn_scope("demo", 0, 5, public=True, refs=demo_refs, nested=[_fn_scope("child1", 3, 4, indent=4)]),
            _fn_scope("helper", 6, 7),
        ]
        expected = [("explicit_import", 1, 15, 20)]
        if case in ("mixed", "retry", "fresh"):
            lines = [
                "function demo()",
                "    import pkg.taken",
                "    helper();",
                "    function child1()",
                "    end",
                "    function child2()",
                "    end",
                "    function child3()",
                "    end",
                "    function child4()",
                "        taken(); taken();",
                "    end",
                "end",
                "function helper()",
                "end",
            ]
            scopes = [
                _fn_scope(
                    "demo",
                    0,
                    12,
                    public=True,
                    refs=demo_refs,
                    nested=[
                        _fn_scope("child1", 3, 4, indent=4),
                        _fn_scope("child2", 5, 6, indent=4),
                        _fn_scope("child3", 7, 8, indent=4),
                        _fn_scope("child4", 9, 11, indent=4, refs=[_make_raw_ident(10, 8, "taken"), _make_raw_ident(10, 17, "taken")]),
                    ],
                ),
                _fn_scope("helper", 13, 14),
            ]
            expected = [("explicit_import", 1, 15, 20), ("bare", 10, 8, 13), ("bare", 10, 17, 22)]
            if case == "fresh":
                new_name = "freshName"
                position_target = (13, 9)
                expected = None
                expected_edits = [((2, 4, 2, 10), "freshName"), ((13, 9, 13, 15), "freshName")]
        elif case == "quoted":
            expected = [("explicit_import", 1, 16, 21)]
        elif case == "multi":
            expected = [("explicit_import", 1, 24, 29)]
        elif case == "wildcard":
            position_target = (6, 9)
            expected = None
            expected_edits = [((2, 4, 2, 10), "taken"), ((6, 9, 6, 15), "taken")]
    elif case == "siblings":
        lines = [
            "function demo()",
            "    helper();",
            "    function child1()",
            "        import pkg.taken",
            "    end",
            "    function child2()",
            "        import pkg.taken",
            "    end",
            "end",
            "function helper()",
            "end",
        ]
        scopes = [
            _fn_scope(
                "demo",
                0,
                8,
                public=True,
                refs=[_make_raw_ident(1, 4, "helper")],
                nested=[
                    _fn_scope("child1", 2, 4, indent=4, refs=[_make_raw_ident(3, 8, "import")]),
                    _fn_scope("child2", 5, 7, indent=4, refs=[_make_raw_ident(6, 8, "import")]),
                ],
            ),
            _fn_scope("helper", 9, 10),
        ]
        expected = [("explicit_import", 3, 19, 24), ("explicit_import", 6, 19, 24)]
    elif case == "override":
        lines = [
            "function demo()",
            "    import pkg.taken",
            "    helper();",
            "    function child1()",
            "        import alt.taken",
            "    end",
            "    function child2()",
            "    end",
            "end",
            "function helper()",
            "end",
        ]
        extra_files = {**pkg_taken, "+alt/taken.m": "function taken()\nend\n"}
        mapped_symbols["alt.taken"] = "+alt/taken.m"
        scopes = [
            _fn_scope(
                "demo",
                0,
                8,
                public=True,
                refs=[*import_refs, *helper_ref],
                nested=[
                    _fn_scope("child1", 3, 5, indent=4, refs=[_make_raw_ident(4, 8, "import")]),
                    _fn_scope("child2", 6, 7, indent=4),
                ],
            ),
            _fn_scope("helper", 9, 10),
        ]
        expected = [("explicit_import", 1, 15, 20), ("explicit_import", 4, 19, 24)]
    elif case == "parameter":
        lines = [
            "function demo()",
            "    import pkg.taken",
            "    function child1(x)",
            "    end",
            "end",
        ]
        scopes = [
            _fn_scope(
                "demo",
                0,
                4,
                public=True,
                refs=import_refs,
                nested=[_fn_scope("child1", 2, 3, indent=4, inputs=["x"], var_defs=[_make_raw_ident(2, 20, "x")])],
            )
        ]
        target_name = "x"
        position_target = (2, 20)
        expected = [("explicit_import", 1, 15, 20)]
    else:  # both
        lines = [
            "function demo()",
            "    import pkg.taken",
            "    helper();",
            "    function child1()",
            "    end",
            "end",
            "function helper()",
            "end",
            "function other()",
            "    function taken()",
            "    end",
            "end",
        ]
        scopes = [
            _fn_scope(
                "demo",
                0,
                5,
                public=True,
                refs=[*import_refs, *helper_ref],
                nested=[_fn_scope("child1", 3, 4, indent=4)],
            ),
            _fn_scope("helper", 6, 7),
            _fn_scope("other", 8, 11, nested=[_fn_scope("taken", 9, 10, indent=4)]),
        ]
        expected = [("explicit_import", 1, 15, 20), ("nested_function", 9, 13, 18)]

    _run_paired_binding_case(
        tmp_path,
        target_name=target_name,
        new_name=new_name,
        lines=lines,
        scopes=scopes,
        expected=expected,
        expected_message=_IMPORT_MIXED_MESSAGE if case in ("mixed", "retry") else None,
        position_target=position_target,
        expected_edits=expected_edits,
        extra_files=extra_files,
        mapped_symbols=mapped_symbols,
        retry=case == "retry",
    )


_VARIABLE_MIXED_MESSAGE = (
    "Cannot safely rename helper (rejected). The proposed name conflicts with existing code.\n"
    "Collisions (3) by zero-based line and UTF-16 column\n"
    "[variable] demo.m:0:14 A variable or parameter uses this name.\n"
    "[shadows_bare_reference] demo.m:14:4 The rename would change an existing unqualified reference.\n"
    "[shadows_bare_reference] demo.m:14:13 The rename would change an existing unqualified reference."
)


@pytest.mark.parametrize(
    "case",
    [
        "single",
        "inherited",
        "shadow",
        "mixed",
        "siblings",
        "write",
        "shared",
        "parameter",
        "persistent",
        "global",
        "output",
        "field",
        "script",
        "shield",
        "retry",
        "fresh",
    ],
)
def test_runtime_matlab_rename_variable_conflicts(tmp_path: Path, case: str) -> None:
    """Cases 223-238: report each variable/parameter binding once at its owning declaration or defining identifier."""
    helper_ref = [_make_raw_ident(1, 4, "helper")]
    target_name = "helper"
    new_name = "size"
    position_target: tuple[int, int] | None = None
    global_refs: list[dict[str, Any]] | None = None
    global_var_defs: list[dict[str, Any]] | None = None
    expected: list[tuple[str, int, int, int]] | None
    expected_edits: list[tuple[tuple[int, int, int, int], str]] | None = None

    if case in ("mixed", "retry", "fresh"):
        lines = [
            "function demo(size)",
            "    helper();",
            "    function child1()",
            "    end",
            "    function child2()",
            "    end",
            "    function child3()",
            "    end",
            "    function child4()",
            "    end",
            "end",
            "function helper()",
            "end",
            "function other()",
            "    size(1); size(2);",
            "end",
        ]
        scopes = [
            _fn_scope(
                "demo",
                0,
                10,
                public=True,
                inputs=["size"],
                refs=helper_ref,
                nested=[_fn_scope(f"child{i}", 2 * i, 2 * i + 1, indent=4) for i in range(1, 5)],
            ),
            _fn_scope("helper", 11, 12),
            _fn_scope("other", 13, 15, refs=[_make_raw_ident(14, 4, "size"), _make_raw_ident(14, 13, "size")]),
        ]
        expected = [("variable", 0, 14, 18), ("bare", 14, 4, 8), ("bare", 14, 13, 17)]
        if case == "fresh":
            new_name = "freshName"
            position_target = (11, 9)
            expected = None
            expected_edits = [((1, 4, 1, 10), "freshName"), ((11, 9, 11, 15), "freshName")]
    elif case == "single":
        lines = [
            "function demo(size)",
            "    helper();",
            "end",
            "function helper()",
            "end",
        ]
        scopes = [
            _fn_scope("demo", 0, 2, public=True, inputs=["size"], refs=helper_ref),
            _fn_scope("helper", 3, 4),
        ]
        expected = [("variable", 0, 14, 18)]
    elif case in ("inherited", "shadow"):
        child_inputs = ["size"] if case == "shadow" else []
        lines = [
            "function demo(size)",
            "    helper();",
            "    function child1(size)" if case == "shadow" else "    function child1()",
            "    end",
            "end",
            "function helper()",
            "end",
        ]
        scopes = [
            _fn_scope(
                "demo",
                0,
                4,
                public=True,
                inputs=["size"],
                refs=helper_ref,
                nested=[_fn_scope("child1", 2, 3, indent=4, inputs=child_inputs)],
            ),
            _fn_scope("helper", 5, 6),
        ]
        expected = [("variable", 0, 14, 18)]
        if case == "shadow":
            expected.append(("variable", 2, 20, 24))
    elif case == "siblings":
        lines = [
            "function demo()",
            "    helper();",
            "    function child1(size)",
            "    end",
            "    function child2(size)",
            "    end",
            "end",
            "function helper()",
            "end",
        ]
        scopes = [
            _fn_scope(
                "demo",
                0,
                6,
                public=True,
                refs=helper_ref,
                nested=[
                    _fn_scope("child1", 2, 3, indent=4, inputs=["size"]),
                    _fn_scope("child2", 4, 5, indent=4, inputs=["size"]),
                ],
            ),
            _fn_scope("helper", 7, 8),
        ]
        expected = [("variable", 2, 20, 24), ("variable", 4, 20, 24)]
    elif case == "write":
        lines = [
            "function demo()",
            "    size = 1;",
            "    size = 2;",
            "    helper();",
            "    function child1()",
            "    end",
            "end",
            "function helper()",
            "end",
        ]
        scopes = [
            _fn_scope(
                "demo",
                0,
                6,
                public=True,
                refs=[_make_raw_ident(3, 4, "helper")],
                nested=[_fn_scope("child1", 4, 5, indent=4)],
                var_defs=[_make_raw_ident(1, 4, "size"), _make_raw_ident(2, 4, "size")],
            ),
            _fn_scope("helper", 7, 8),
        ]
        expected = [("variable", 1, 4, 8)]
    elif case == "shared":
        lines = [
            "function demo()",
            "    size = 1;",
            "    helper();",
            "    function child1()",
            "        size = size + 1;",
            "    end",
            "end",
            "function helper()",
            "end",
        ]
        scopes = [
            _fn_scope(
                "demo",
                0,
                6,
                public=True,
                refs=[_make_raw_ident(2, 4, "helper")],
                nested=[
                    _fn_scope(
                        "child1",
                        3,
                        5,
                        indent=4,
                        var_defs=[_make_raw_ident(4, 8, "size")],
                        var_refs=[_make_raw_ident(4, 15, "size")],
                    )
                ],
                var_defs=[_make_raw_ident(1, 4, "size")],
            ),
            _fn_scope("helper", 7, 8),
        ]
        expected = [("variable", 1, 4, 8)]
    elif case in ("persistent", "global"):
        keyword = "persistent" if case == "persistent" else "global"
        decl_col = 15 if case == "persistent" else 11
        lines = [
            "function demo()",
            f"    {keyword} size",
            "    size = 1;",
            "    helper();",
            "    function child1()",
            "    end",
            "end",
            "function helper()",
            "end",
        ]
        scopes = [
            _fn_scope(
                "demo",
                0,
                6,
                public=True,
                refs=[_make_raw_ident(3, 4, "helper")],
                nested=[_fn_scope("child1", 4, 5, indent=4)],
                globals_=["size"] if case == "global" else None,
                var_defs=[_make_raw_ident(2, 4, "size")],
            ),
            _fn_scope("helper", 7, 8),
        ]
        expected = [("variable", 1, decl_col, decl_col + 4)]
    elif case == "output":
        lines = [
            "function size = demo()",
            "    size = 1;",
            "    helper();",
            "    function child1()",
            "    end",
            "end",
            "function helper()",
            "end",
        ]
        scopes = [
            _fn_scope(
                "demo",
                0,
                5,
                public=True,
                decl_col=16,
                outputs=["size"],
                refs=[_make_raw_ident(2, 4, "helper")],
                nested=[_fn_scope("child1", 3, 4, indent=4)],
                var_defs=[_make_raw_ident(1, 4, "size")],
            ),
            _fn_scope("helper", 6, 7),
        ]
        expected = [("variable", 0, 9, 13)]
    elif case == "field":
        lines = [
            "function demo()",
            "    size.field = 1;",
            "    helper();",
            "    function child1()",
            "    end",
            "end",
            "function helper()",
            "end",
        ]
        scopes = [
            _fn_scope(
                "demo",
                0,
                5,
                public=True,
                refs=[_make_raw_ident(2, 4, "helper")],
                nested=[_fn_scope("child1", 3, 4, indent=4)],
                var_defs=[_make_raw_ident(1, 4, "size.field")],
            ),
            _fn_scope("helper", 6, 7),
        ]
        expected = [("variable", 1, 4, 8)]
    elif case == "parameter":
        lines = [
            "function demo(size)",
            "    function child1(x)",
            "    end",
            "end",
        ]
        scopes = [
            _fn_scope(
                "demo",
                0,
                3,
                public=True,
                inputs=["size"],
                nested=[_fn_scope("child1", 1, 2, indent=4, inputs=["x"], var_defs=[_make_raw_ident(1, 20, "x")])],
            )
        ]
        target_name = "x"
        position_target = (1, 20)
        expected = [("variable", 0, 14, 18)]
    elif case == "script":
        lines = [
            "size = 1;",
            "helper();",
            "function helper()",
            "end",
        ]
        scopes = [_fn_scope("helper", 2, 3)]
        global_refs = [_make_raw_ident(1, 0, "helper")]
        global_var_defs = [_make_raw_ident(0, 0, "size")]
        expected = [("variable", 0, 0, 4)]
    else:  # shield
        lines = [
            "function demo(x)",
            "    function child1(size)",
            "    end",
            "end",
        ]
        scopes = [
            _fn_scope(
                "demo",
                0,
                3,
                public=True,
                inputs=["x"],
                var_defs=[_make_raw_ident(0, 14, "x")],
                nested=[_fn_scope("child1", 1, 2, indent=4, inputs=["size"], var_defs=[_make_raw_ident(1, 20, "size")])],
            )
        ]
        target_name = "x"
        position_target = (0, 14)
        expected = None
        expected_edits = [((0, 14, 0, 15), "size")]

    _run_paired_binding_case(
        tmp_path,
        target_name=target_name,
        new_name=new_name,
        lines=lines,
        scopes=scopes,
        expected=expected,
        expected_message=_VARIABLE_MIXED_MESSAGE if case in ("mixed", "retry") else None,
        position_target=position_target,
        expected_edits=expected_edits,
        global_refs=global_refs,
        global_var_defs=global_var_defs,
        retry=case == "retry",
    )


_EXACT_IMPORT_BINDING_KINDS = frozenset({"variable", "explicit_import", "primary_function", "local_function", "nested_function"})
_EXACT_IMPORT_LABELS = {
    **_BINDING_LABELS,
    "step1_variable_capture": "A variable would take precedence.",
    "step2_exact_import_capture": "An explicit import would take precedence.",
    "step2_import_hijack": "The import would change an existing unqualified reference.",
}

_PRIV_CLS_SOURCE = (
    "classdef PrivCls\n"
    "    methods (Static, Access = private)\n"
    "        function privFn()\n"
    "        end\n"
    "    end\n"
    "    methods (Static)\n"
    "        function run(taken)\n"
    "            import PrivCls.privFn\n"
    "            privFn();\n"
    "        end\n"
    "        function otherUse()\n"
    "            import PrivCls.privFn\n"
    "            import other.taken\n"
    "            privFn(); taken();\n"
    "        end\n"
    "    end\n"
    "end\n"
)


def _function_code_info(scopes: list[dict[str, Any]]) -> dict[str, Any]:
    code_info = _make_script_code_info([])
    code_info["globalScope"]["functionScopes"] = scopes
    return code_info


def _import_refs(line: int, indent: int, qualified: str) -> list[dict[str, Any]]:
    return [_make_raw_ident(line, indent, "import"), _make_raw_ident(line, indent + 7, qualified)]


def _run_paired_exact_import_case(
    tmp_path: Path,
    *,
    files: dict[str, str],
    code_infos: dict[str, dict[str, Any]],
    target_rel: str,
    target_selector: str,
    new_name: str,
    expected: list[tuple[str, str, int, int, int]] | None = None,
    expected_message: str | None = None,
    expected_edits: dict[str, list[tuple[tuple[int, int, int, int], str]]] | None = None,
    expected_move: tuple[str, str] | None = None,
    retry: bool = False,
) -> None:
    """Verify one v47 exact-import rename refusal or unapplied plan with package targets and per-record URIs."""
    _, harness, package = _resolve_server_repo_and_harness()
    root = tmp_path / "repo"
    root.mkdir()

    sources: dict[Path, bytes] = {}
    fixture_files: list[dict[str, Any]] = []
    path_map: dict[str, str] = {}
    for rel_path, source in files.items():
        path = root / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        raw = source.encode("utf-8")
        path.write_bytes(raw)
        sources[path] = raw
        uri = path.as_uri()
        spec: dict[str, Any] = {"uri": uri, "source": source, "lifecycleState": "closed"}
        stem = Path(rel_path).stem
        if rel_path in code_infos:
            spec["codeInfo"] = code_infos[rel_path]
        elif rel_path.startswith("+"):
            pkg_name = rel_path.split("/", 1)[0][1:]
            spec["pkg"] = pkg_name
            path_map[f"{pkg_name}.{stem}"] = uri
        else:
            path_map[stem] = uri
        path_map[stem] = uri
        fixture_files.append(spec)

    raw_payloads: list[dict[str, Any]] = []
    decoded_refusals: list[RenameRefusal] = []
    real_decode = MatlabMutationRefusal.decode

    def capture_decode(self: MatlabMutationRefusal, payload: dict[str, Any], operation: Any) -> MutationRefusal:
        raw_payloads.append(payload)
        decoded = real_decode(self, payload, operation)
        assert isinstance(decoded, RenameRefusal)
        decoded_refusals.append(decoded)
        return decoded

    ls, stats_path = _launch_paired_navigation_server(
        tmp_path,
        repo_root=root,
        fixture_payload={
            "workspaceRootUri": root.as_uri(),
            "indexWorkspace": True,
            "files": fixture_files,
            "pathMap": path_map,
            **({"mutations": [{"trigger": "planMutation", "onRequest": 1, "onCall": 1, "kind": "resolver_cache_epoch"}]} if retry else {}),
        },
        stdio_harness=harness,
        server_package_json=package,
    )
    plan_result: MutationPlan | RenameRefusal | None = None
    try:
        ls.start()
        api = _make_navigation_api(ls)
        project = api._get_project()
        project.language_server_manager = None
        project.project_config.encoding = "utf-8"
        with patch.object(MatlabMutationRefusal, "decode", capture_decode):
            if expected_edits is not None:
                nav = ls.get_authoritative_navigation()
                plan_result = ls.get_authoritative_mutations().plan_rename(nav.bind_name_target(target_rel, target_selector), new_name)
                assert isinstance(plan_result, MutationPlan), plan_result
                assert raw_payloads == [] and decoded_refusals == []
            else:
                rendered = api.rename_symbol(target_selector, target_rel, new_name)
    finally:
        ls.stop()

    for path, raw in sources.items():
        assert path.read_bytes() == raw
    stats = json.loads(stats_path.read_text(encoding="utf-8"))
    assert stats["rpcCounts"] == {"matlab/planMutation": 1}
    assert stats["planningAttempts"] == [2 if retry else 1]

    if expected_edits is not None:
        assert plan_result is not None
        changes = plan_result.workspace_edit["documentChanges"]
        text_changes = [c for c in changes if "edits" in c]
        move_changes = [c for c in changes if c.get("kind") == "rename"]
        assert len(text_changes) == len(expected_edits)
        observed_edits: dict[str, list[tuple[tuple[int, int, int, int], str]]] = {}
        for change in text_changes:
            rel = Path(PathUtils.uri_to_path(change["textDocument"]["uri"])).relative_to(root).as_posix()
            observed_edits[rel] = sorted(
                (
                    (
                        e["range"]["start"]["line"],
                        e["range"]["start"]["character"],
                        e["range"]["end"]["line"],
                        e["range"]["end"]["character"],
                    ),
                    e["newText"],
                )
                for e in change["edits"]
            )
        assert observed_edits == {rel: sorted(edits) for rel, edits in expected_edits.items()}
        if expected_move is not None:
            assert len(move_changes) == 1
            old_rel = Path(PathUtils.uri_to_path(move_changes[0]["oldUri"])).relative_to(root).as_posix()
            new_rel = Path(PathUtils.uri_to_path(move_changes[0]["newUri"])).relative_to(root).as_posix()
            assert (old_rel, new_rel) == expected_move
        else:
            assert move_changes == []
        return

    assert expected is not None
    expected_wire = [
        {
            "kind": "binding_conflict" if tag in _EXACT_IMPORT_BINDING_KINDS else "site_conflict",
            **({"bindingKind": tag} if tag in _EXACT_IMPORT_BINDING_KINDS else {"cause": tag}),
            "uri": (root / rel_path).as_uri(),
            "range": _fn_range(sl, sc, ec),
        }
        for tag, rel_path, sl, sc, ec in expected
    ]
    (payload,) = raw_payloads
    assert payload["outcome"] == "refused"
    assert payload["code"] == "rejected"
    assert payload["reasonCode"] == "rename_collision"
    assert payload["scan"] == "complete"
    assert payload["failedFiles"] == [] and payload["skippedFiles"] == []
    assert payload["unresolvedCandidates"] == [] and payload["blockingSites"] == []
    wire_collisions = [{**c, "uri": os.path.normcase(PathUtils.uri_to_path(c["uri"]))} for c in payload["collisions"]]
    expected_collisions = [{**c, "uri": os.path.normcase(PathUtils.uri_to_path(c["uri"]))} for c in expected_wire]
    assert wire_collisions == expected_collisions

    (refusal,) = decoded_refusals
    assert refusal.code == "rejected"
    assert refusal.reason_code == "rename_collision"
    assert refusal.scan == "complete"
    assert refusal.dropped_collisions == ()
    assert len(refusal.collisions) == len(expected)
    for collision, (tag, rel_path, sl, sc, ec) in zip(refusal.collisions, expected, strict=True):
        expected_range = NavigationRange(start=NavigationPosition(line=sl, character=sc), end=NavigationPosition(line=sl, character=ec))
        assert collision.relative_path == rel_path
        assert collision.range == expected_range
        assert collision.message == _EXACT_IMPORT_LABELS[tag]
        if tag in _EXACT_IMPORT_BINDING_KINDS:
            assert isinstance(collision, RenameBindingConflict)
            assert collision.kind == "binding_conflict"
            assert collision.binding_kind == tag
        else:
            assert isinstance(collision, RenameSiteConflict)
            assert collision.cause == tag
            assert collision.related_path is None

    if expected_message is None:
        expected_message = "\n".join(
            [
                f"Cannot safely rename {target_selector} (rejected). The proposed name conflicts with existing code.",
                f"Collisions ({len(expected)}) by zero-based line and UTF-16 column",
                *(f"[{tag}] {rel_path}:{sl}:{sc} {_EXACT_IMPORT_LABELS[tag]}" for tag, rel_path, sl, sc, _ in expected),
            ]
        )
    assert rendered == expected_message


@pytest.mark.parametrize(
    "case",
    [
        "other_first",
        "target_first",
        "mixed",
        "quoted",
        "repeated",
        "inherited",
        "override",
        "own_target",
        "shield",
        "script",
        "nested",
        "separate",
        "private",
        "retry",
        "fresh",
        "private_fresh",
    ],
)
def test_runtime_matlab_rename_exact_imports(tmp_path: Path, case: str) -> None:
    """Cases 239-254: exact-import rename validation is independent of import order and reports precise bindings."""
    pkg_files = {
        "+pkg/oldFn.m": "function oldFn()\nend\n",
        "+other/taken.m": "function taken()\nend\n",
    }
    other_first_lines = [
        "function demo()",
        "    import other.taken",
        "    import pkg.oldFn",
        "    oldFn(); taken(); taken();",
        "end",
    ]
    target_first_lines = [
        "function demo()",
        "    import pkg.oldFn",
        "    import other.taken",
        "    oldFn(); taken(); taken();",
        "end",
    ]

    def simple_demo(lines: list[str], imports: list[tuple[int, str]]) -> dict[str, Any]:
        refs = [ref for line, qualified in imports for ref in _import_refs(line, 4, qualified)]
        call_line = lines.index("    oldFn(); taken(); taken();")
        refs.extend(
            [_make_raw_ident(call_line, 4, "oldFn"), _make_raw_ident(call_line, 13, "taken"), _make_raw_ident(call_line, 22, "taken")]
        )
        return _function_code_info([_fn_scope("demo", 0, len(lines) - 1, public=True, refs=refs)])

    files: dict[str, str] = dict(pkg_files)
    code_infos: dict[str, dict[str, Any]] = {}
    target_rel = "+pkg/oldFn.m"
    target_selector = "oldFn"
    new_name = "taken"
    expected: list[tuple[str, str, int, int, int]] | None
    expected_message: str | None = None
    expected_edits: dict[str, list[tuple[tuple[int, int, int, int], str]]] | None = None
    expected_move: tuple[str, str] | None = None
    retry = False

    if case in ("other_first", "retry"):
        files["demo.m"] = "\n".join(other_first_lines) + "\n"
        code_infos["demo.m"] = simple_demo(other_first_lines, [(1, "other.taken"), (2, "pkg.oldFn")])
        expected = [("explicit_import", "demo.m", 1, 17, 22)]
        retry = case == "retry"
    elif case == "target_first":
        files["demo.m"] = "\n".join(target_first_lines) + "\n"
        code_infos["demo.m"] = simple_demo(target_first_lines, [(1, "pkg.oldFn"), (2, "other.taken")])
        expected = [("explicit_import", "demo.m", 2, 17, 22)]
    elif case == "mixed":
        side_lines = [
            "function side(taken)",
            "    import pkg.oldFn",
            "    oldFn(); oldFn();",
            "end",
        ]
        files["demo.m"] = "\n".join(other_first_lines) + "\n"
        files["side.m"] = "\n".join(side_lines) + "\n"
        code_infos["demo.m"] = simple_demo(other_first_lines, [(1, "other.taken"), (2, "pkg.oldFn")])
        code_infos["side.m"] = _function_code_info(
            [
                _fn_scope(
                    "side",
                    0,
                    3,
                    public=True,
                    inputs=["taken"],
                    var_defs=[_make_raw_ident(0, 14, "taken")],
                    refs=[*_import_refs(1, 4, "pkg.oldFn"), _make_raw_ident(2, 4, "oldFn"), _make_raw_ident(2, 13, "oldFn")],
                )
            ]
        )
        expected = [
            ("explicit_import", "demo.m", 1, 17, 22),
            ("variable", "side.m", 0, 14, 19),
            ("step1_variable_capture", "side.m", 2, 4, 9),
            ("step1_variable_capture", "side.m", 2, 13, 18),
        ]
        expected_message = (
            "Cannot safely rename oldFn (rejected). The proposed name conflicts with existing code.\n"
            "Collisions (4) by zero-based line and UTF-16 column\n"
            "[explicit_import] demo.m:1:17 An explicit import uses this name.\n"
            "[variable] side.m:0:14 A variable or parameter uses this name.\n"
            "[step1_variable_capture] side.m:2:4 A variable would take precedence.\n"
            "[step1_variable_capture] side.m:2:13 A variable would take precedence."
        )
    elif case == "quoted":
        lines = [
            "function demo()",
            "    import pkg.oldFn",
            "    import('other.taken');",
            "    oldFn(); taken(); taken();",
            "end",
        ]
        files["demo.m"] = "\n".join(lines) + "\n"
        code_infos["demo.m"] = _function_code_info(
            [
                _fn_scope(
                    "demo",
                    0,
                    4,
                    public=True,
                    refs=[
                        *_import_refs(1, 4, "pkg.oldFn"),
                        _make_raw_ident(2, 4, "import"),
                        _make_raw_ident(3, 4, "oldFn"),
                        _make_raw_ident(3, 13, "taken"),
                        _make_raw_ident(3, 22, "taken"),
                    ],
                )
            ]
        )
        expected = [("explicit_import", "demo.m", 2, 18, 23)]
    elif case == "repeated":
        lines = [
            "function demo()",
            "    import pkg.oldFn",
            "    import other.taken",
            "    import other.taken",
            "    oldFn(); taken(); taken();",
            "end",
        ]
        files["demo.m"] = "\n".join(lines) + "\n"
        code_infos["demo.m"] = _function_code_info(
            [
                _fn_scope(
                    "demo",
                    0,
                    5,
                    public=True,
                    refs=[
                        *_import_refs(1, 4, "pkg.oldFn"),
                        *_import_refs(2, 4, "other.taken"),
                        *_import_refs(3, 4, "other.taken"),
                        _make_raw_ident(4, 4, "oldFn"),
                        _make_raw_ident(4, 13, "taken"),
                        _make_raw_ident(4, 22, "taken"),
                    ],
                )
            ]
        )
        expected = [("explicit_import", "demo.m", 2, 17, 22)]
    elif case in ("inherited", "override", "own_target", "shield"):
        if case == "inherited":
            lines = [
                "function demo()",
                "    import pkg.oldFn",
                "    import other.taken",
                "    function child()",
                "        oldFn(); taken(); taken();",
                "    end",
                "end",
            ]
            demo_scope = _fn_scope(
                "demo",
                0,
                6,
                public=True,
                refs=[*_import_refs(1, 4, "pkg.oldFn"), *_import_refs(2, 4, "other.taken")],
                nested=[
                    _fn_scope(
                        "child",
                        3,
                        5,
                        indent=4,
                        refs=[_make_raw_ident(4, 8, "oldFn"), _make_raw_ident(4, 17, "taken"), _make_raw_ident(4, 26, "taken")],
                    )
                ],
            )
            expected = [("explicit_import", "demo.m", 2, 17, 22)]
        elif case == "override":
            lines = [
                "function demo()",
                "    import pkg.oldFn",
                "    function child()",
                "        import other.taken",
                "        oldFn(); taken(); taken();",
                "    end",
                "end",
            ]
            demo_scope = _fn_scope(
                "demo",
                0,
                6,
                public=True,
                refs=_import_refs(1, 4, "pkg.oldFn"),
                nested=[
                    _fn_scope(
                        "child",
                        2,
                        5,
                        indent=4,
                        refs=[
                            *_import_refs(3, 8, "other.taken"),
                            _make_raw_ident(4, 8, "oldFn"),
                            _make_raw_ident(4, 17, "taken"),
                            _make_raw_ident(4, 26, "taken"),
                        ],
                    )
                ],
            )
            expected = [("step2_exact_import_capture", "demo.m", 4, 8, 13)]
        elif case == "own_target":
            lines = [
                "function demo()",
                "    import other.taken",
                "    function child()",
                "        import pkg.oldFn",
                "        oldFn(); taken(); taken();",
                "    end",
                "end",
            ]
            demo_scope = _fn_scope(
                "demo",
                0,
                6,
                public=True,
                refs=_import_refs(1, 4, "other.taken"),
                nested=[
                    _fn_scope(
                        "child",
                        2,
                        5,
                        indent=4,
                        refs=[
                            *_import_refs(3, 8, "pkg.oldFn"),
                            _make_raw_ident(4, 8, "oldFn"),
                            _make_raw_ident(4, 17, "taken"),
                            _make_raw_ident(4, 26, "taken"),
                        ],
                    )
                ],
            )
            expected = [("step2_import_hijack", "demo.m", 4, 17, 22), ("step2_import_hijack", "demo.m", 4, 26, 31)]
        else:  # shield
            lines = [
                "function demo()",
                "    import pkg.oldFn",
                "    import other.taken",
                "    function child()",
                "        import other.taken",
                "        oldFn(); taken(); taken();",
                "    end",
                "end",
            ]
            demo_scope = _fn_scope(
                "demo",
                0,
                7,
                public=True,
                refs=[*_import_refs(1, 4, "pkg.oldFn"), *_import_refs(2, 4, "other.taken")],
                nested=[
                    _fn_scope(
                        "child",
                        3,
                        6,
                        indent=4,
                        refs=[
                            *_import_refs(4, 8, "other.taken"),
                            _make_raw_ident(5, 8, "oldFn"),
                            _make_raw_ident(5, 17, "taken"),
                            _make_raw_ident(5, 26, "taken"),
                        ],
                    )
                ],
            )
            expected = [("explicit_import", "demo.m", 2, 17, 22), ("step2_exact_import_capture", "demo.m", 5, 8, 13)]
        files["demo.m"] = "\n".join(lines) + "\n"
        code_infos["demo.m"] = _function_code_info([demo_scope])
    elif case == "script":
        lines = [
            "import pkg.oldFn",
            "taken = 1;",
            "oldFn(); oldFn();",
        ]
        files["demo.m"] = "\n".join(lines) + "\n"
        code_infos["demo.m"] = _make_script_code_info(
            [*_import_refs(0, 0, "pkg.oldFn"), _make_raw_ident(2, 0, "oldFn"), _make_raw_ident(2, 9, "oldFn")],
            var_defs=[_make_raw_ident(1, 0, "taken")],
        )
        expected = [
            ("variable", "demo.m", 1, 0, 5),
            ("step1_variable_capture", "demo.m", 2, 0, 5),
            ("step1_variable_capture", "demo.m", 2, 9, 14),
        ]
    elif case == "nested":
        lines = [
            "function demo()",
            "    import pkg.oldFn",
            "    oldFn();",
            "    function taken()",
            "    end",
            "end",
        ]
        files["demo.m"] = "\n".join(lines) + "\n"
        code_infos["demo.m"] = _function_code_info(
            [
                _fn_scope(
                    "demo",
                    0,
                    5,
                    public=True,
                    refs=[*_import_refs(1, 4, "pkg.oldFn"), _make_raw_ident(2, 4, "oldFn")],
                    nested=[_fn_scope("taken", 3, 4, indent=4)],
                )
            ]
        )
        expected = [("nested_function", "demo.m", 3, 13, 18)]
    elif case == "separate":
        side_lines = [
            "function side()",
            "    import pkg.oldFn",
            "    oldFn(); taken(); taken();",
            "end",
        ]
        files["demo.m"] = "\n".join(target_first_lines) + "\n"
        files["side.m"] = "\n".join(side_lines) + "\n"
        code_infos["demo.m"] = simple_demo(target_first_lines, [(1, "pkg.oldFn"), (2, "other.taken")])
        code_infos["side.m"] = _function_code_info(
            [
                _fn_scope(
                    "side",
                    0,
                    3,
                    public=True,
                    refs=[
                        *_import_refs(1, 4, "pkg.oldFn"),
                        _make_raw_ident(2, 4, "oldFn"),
                        _make_raw_ident(2, 13, "taken"),
                        _make_raw_ident(2, 22, "taken"),
                    ],
                )
            ]
        )
        expected = [
            ("explicit_import", "demo.m", 2, 17, 22),
            ("step2_import_hijack", "side.m", 2, 13, 18),
            ("step2_import_hijack", "side.m", 2, 22, 27),
        ]
    elif case == "private":
        files["PrivCls.m"] = _PRIV_CLS_SOURCE
        target_rel = "PrivCls.m"
        target_selector = "PrivCls/privFn"
        expected = [
            ("explicit_import", "PrivCls.m", 12, 25, 30),
            ("variable", "PrivCls.m", 6, 21, 26),
            ("step1_variable_capture", "PrivCls.m", 8, 12, 18),
        ]
    elif case == "fresh":
        files["demo.m"] = "\n".join(target_first_lines) + "\n"
        code_infos["demo.m"] = simple_demo(target_first_lines, [(1, "pkg.oldFn"), (2, "other.taken")])
        new_name = "freshFn"
        expected = None
        expected_edits = {
            "+pkg/oldFn.m": [((0, 9, 0, 14), "freshFn")],
            "demo.m": [((3, 4, 3, 9), "freshFn"), ((1, 15, 1, 20), "freshFn")],
        }
        expected_move = ("+pkg/oldFn.m", "+pkg/freshFn.m")
    else:  # private_fresh
        files["PrivCls.m"] = _PRIV_CLS_SOURCE
        target_rel = "PrivCls.m"
        target_selector = "PrivCls/privFn"
        new_name = "freshFn"
        expected = None
        expected_edits = {
            "PrivCls.m": [
                ((13, 12, 13, 18), "freshFn"),
                ((11, 27, 11, 33), "freshFn"),
                ((8, 12, 8, 18), "freshFn"),
                ((7, 27, 7, 33), "freshFn"),
                ((2, 17, 2, 23), "freshFn"),
            ]
        }

    _run_paired_exact_import_case(
        tmp_path,
        files=files,
        code_infos=code_infos,
        target_rel=target_rel,
        target_selector=target_selector,
        new_name=new_name,
        expected=expected,
        expected_message=expected_message,
        expected_edits=expected_edits,
        expected_move=expected_move,
        retry=retry,
    )


_TRAY_STATIC_SOURCE = "classdef Tray\n    methods (Static)\n        function work()\n        end\n    end\nend\n"

_HOLD_ITEM_SOURCE = "function holdItem(obj)\nend\n"


def _tray_class_code_info(
    class_folder: str,
    *,
    ctor: bool = False,
    prototype: bool = False,
    abstract_method: bool = False,
    method_access: str = "public",
    with_properties: bool = False,
) -> dict[str, Any]:
    """Build classdef CodeInfo with exact zero-based UTF-16 ranges matching the MATLAB source lines."""
    lines = ["classdef (Abstract) Tray" if abstract_method else "classdef Tray"]
    methods_blocks: list[dict[str, Any]] = []
    properties_blocks: list[dict[str, Any]] = []
    properties: list[dict[str, Any]] = []
    nested: list[dict[str, Any]] = []

    if ctor:
        start = len(lines)
        lines.extend(["    methods", "        function obj = Tray()", "        end", "    end"])
        methods_blocks.append({"name": "methods", "range": [start, 4, start + 3, 7]})
        nested.append(_make_fn_scope("Tray", start + 1, 23, 27, is_constructor=True, output_args=["obj"]))
    if prototype or abstract_method:
        start = len(lines)
        name = "taken" if abstract_method else "holdItem"
        lines.extend(["    methods (Abstract)" if abstract_method else "    methods", f"        {name}(obj)", "    end"])
        methods_blocks.append({"name": "methods", "range": [start, 4, start + 2, 7]})
        nested.append(_make_fn_scope(name, start + 1, 8, 8 + len(name), is_prototype=True, input_args=["obj"]))
    if with_properties:
        start = len(lines)
        lines.extend(["    properties (Access = private)", "        secret = 1", "        hidden = 2", "    end"])
        properties_blocks.append({"name": "properties", "range": [start, 4, start + 3, 7]})
        properties.extend(
            [
                {"name": "secret", "range": [start + 1, 8, start + 1, 14], "isPublic": False},
                {"name": "hidden", "range": [start + 2, 8, start + 2, 14], "isPublic": False},
            ]
        )
        m_start = len(lines)
        lines.extend(
            [
                "    methods",
                "        function v = get.hidden(obj)",
                "            v = obj.hidden;",
                "        end",
                "        function obj = set.hidden(obj, v)",
                "            obj.hidden = v;",
                "        end",
                "    end",
            ]
        )
        methods_blocks.append({"name": "methods", "range": [m_start, 4, m_start + 7, 7]})
        nested.append(
            _make_fn_scope(
                "get.hidden",
                m_start + 1,
                21,
                31,
                output_args=["v"],
                input_args=["obj"],
                var_defs=[
                    _make_raw_ident(m_start + 1, 17, "v"),
                    _make_raw_ident(m_start + 1, 32, "obj"),
                    _make_raw_ident(m_start + 2, 12, "v"),
                ],
                var_refs=[_make_raw_ident(m_start + 2, 16, "obj.hidden")],
            )
        )
        nested.append(
            _make_fn_scope(
                "set.hidden",
                m_start + 4,
                23,
                33,
                output_args=["obj"],
                input_args=["obj", "v"],
                var_defs=[
                    _make_raw_ident(m_start + 4, 17, "obj"),
                    _make_raw_ident(m_start + 4, 34, "obj"),
                    _make_raw_ident(m_start + 4, 39, "v"),
                    _make_raw_ident(m_start + 5, 12, "obj.hidden"),
                ],
                var_refs=[
                    _make_raw_ident(m_start + 4, 17, "obj"),
                    _make_raw_ident(m_start + 4, 34, "obj"),
                    _make_raw_ident(m_start + 4, 39, "v"),
                    _make_raw_ident(m_start + 5, 12, "obj.hidden"),
                    _make_raw_ident(m_start + 5, 25, "v"),
                ],
            )
        )
    else:
        header = {
            "public": "    methods (Static)",
            "private_static": "    methods (Static, Access = private)",
            "private_instance": "    methods (Access = private)",
        }[method_access]
        start = len(lines)
        lines.extend(
            [
                header,
                "        function work(obj)" if method_access == "private_instance" else "        function work()",
                "        end",
                "    end",
            ]
        )
        methods_blocks.append({"name": "methods", "range": [start, 4, start + 3, 7]})
        nested.append(
            _make_fn_scope(
                "work",
                start + 1,
                17,
                21,
                is_static=method_access != "private_instance",
                input_args=["obj"] if method_access == "private_instance" else [],
            )
        )
    lines.append("end")

    info = _make_script_code_info([])
    info["hasClassInfo"] = True
    info["classDefFolder"] = class_folder
    info["globalScope"]["classScope"] = {
        "declarationNameId": _make_raw_ident(0, 20 if abstract_method else 9, "Tray"),
        "range": [0, 0, len(lines) - 1, 3],
        "isPublic": True,
        "baseClasses": [],
        "propertiesBlocks": properties_blocks,
        "methodsBlocks": methods_blocks,
        "eventsBlocks": [],
        "enumerationsBlocks": [],
        "properties": properties,
        "enumerations": [],
        "nestedScopes": nested,
    }
    return info


def _make_fn_scope(
    name: str,
    line: int,
    start_col: int,
    end_col: int,
    *,
    is_static: bool = False,
    is_constructor: bool = False,
    is_prototype: bool = False,
    input_args: list[str] | None = None,
    output_args: list[str] | None = None,
    var_defs: list[dict[str, Any]] | None = None,
    var_refs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "declarationNameId": _make_raw_ident(line, start_col, name),
        "range": [line, 8 if not is_prototype else start_col, line if is_prototype else line + 1, end_col if is_prototype else 11],
        "isPublic": True,
        "isConstructor": is_constructor,
        "isStaticMethod": is_static,
        "isPrototype": is_prototype,
        "inputArgs": input_args or [],
        "outputArgs": output_args or [],
        "variableDefinitions": var_defs or [],
        "variableReferences": var_refs or [],
        "functionOrUnboundReferences": [],
        "argumentsBlocks": [],
        "globals": [],
        "nestedScopes": [],
    }


def _run_paired_class_member_case(
    tmp_path: Path,
    *,
    files: dict[str, str],
    code_infos: dict[str, dict[str, Any]],
    disk_only: dict[str, str],
    target_rel: str,
    target_selector: str,
    new_name: str,
    server_ignored: list[str] | None = None,
    client_ignored: list[str] | None = None,
    late_file: str | None = None,
    retry: bool = False,
    expected_wire: list[dict[str, Any]] | None = None,
    expected_rendered: str | None = None,
    expected_edits: list[tuple[tuple[int, int, int, int], str]] | None = None,
    expected_stale: tuple[str, tuple[str, ...], int, str] | None = None,
) -> None:
    """Verify one v48 class-member refusal, late-file freshness result, or fresh plan across both peers."""
    _, harness, package = _resolve_server_repo_and_harness()
    root = tmp_path / "repo"
    root.mkdir()
    class_folder_uri = (root / "@Tray").as_uri()

    sources: dict[Path, bytes] = {}
    fixture_files: list[dict[str, Any]] = []
    path_map: dict[str, str] = {}
    for rel_path, source in files.items():
        path = root / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        raw = source.encode("utf-8")
        path.write_bytes(raw)
        sources[path] = raw
        spec: dict[str, Any] = {"uri": path.as_uri(), "source": source, "lifecycleState": "closed"}
        if rel_path in code_infos:
            spec["codeInfo"] = code_infos[rel_path]
        if rel_path.startswith("@Tray/") and rel_path != "@Tray/Tray.m":
            spec["classDefFolder"] = class_folder_uri
            spec["isExternalClassMethod"] = True
        fixture_files.append(spec)
        path_map[Path(rel_path).stem] = path.as_uri()

    for rel_path, source in disk_only.items():
        path = root / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        raw = source.encode("utf-8")
        path.write_bytes(raw)
        sources[path] = raw

    mutations: list[dict[str, Any]] = []
    if retry:
        mutations.append({"trigger": "planMutation", "onRequest": 1, "onCall": 1, "kind": "resolver_cache_epoch"})
    if late_file is not None:
        mutations.append(
            {
                "trigger": "validatePlanFreshness",
                "onCall": 1,
                "kind": "bound_input_disk",
                "uri": (root / late_file).as_uri(),
                "source": f"function {Path(late_file).stem}(obj)\nend\n",
            }
        )

    raw_payloads: list[dict[str, Any]] = []
    decoded_refusals: list[RenameRefusal] = []
    real_decode = MatlabMutationRefusal.decode

    def capture_decode(self: MatlabMutationRefusal, payload: dict[str, Any], operation: Any) -> MutationRefusal:
        raw_payloads.append(payload)
        decoded = real_decode(self, payload, operation)
        assert isinstance(decoded, RenameRefusal)
        decoded_refusals.append(decoded)
        return decoded

    ls, stats_path = _launch_paired_navigation_server(
        tmp_path,
        repo_root=root,
        fixture_payload={
            "workspaceRootUri": root.as_uri(),
            "indexWorkspace": True,
            "files": fixture_files,
            "pathMap": path_map,
            "ignoredPaths": server_ignored or [],
            "ignoredPathsBaseUri": root.as_uri(),
            "mutations": mutations,
        },
        stdio_harness=harness,
        server_package_json=package,
        ignored_paths=client_ignored,
    )
    try:
        ls.start()
        api = _make_navigation_api(ls)
        project = api._get_project()
        project.language_server_manager = None
        project.project_config.encoding = "utf-8"
        nav = ls.get_authoritative_navigation()
        mutations_api = ls.get_authoritative_mutations()
        with patch.object(MatlabMutationRefusal, "decode", capture_decode):
            if expected_wire is not None:
                rendered = api.rename_symbol(target_selector, target_rel, new_name)
            else:
                plan = mutations_api.plan_rename(nav.bind_name_target(target_rel, target_selector), new_name)
                assert isinstance(plan, MutationPlan), plan
                assert raw_payloads == [] and decoded_refusals == []
                changes = plan.workspace_edit["documentChanges"]
                assert changes is not None and len(changes) == 1 and "edits" in changes[0]
                observed_edits = sorted(
                    (
                        (
                            e["range"]["start"]["line"],
                            e["range"]["start"]["character"],
                            e["range"]["end"]["line"],
                            e["range"]["end"]["character"],
                        ),
                        e["newText"],
                    )
                    for e in changes[0]["edits"]
                )
                assert observed_edits == sorted(expected_edits or [])
                assert len(plan.plan_token.resources.file_hashes) == 1
                touched_uri = next(iter(plan.plan_token.resources.file_hashes))
                assert os.path.normcase(PathUtils.uri_to_path(touched_uri)) == os.path.normcase(str(root / target_rel))
                assert plan.plan_token.resources.directories == ()
                freshness = ls.validate_plan_freshness(plan)
                if expected_stale is None:
                    assert isinstance(freshness, SealedPlan)
                else:
                    assert isinstance(freshness, StalePlan)
                    reason, paths, hidden, described = expected_stale
                    assert (freshness.reason, freshness.affected_paths, freshness.hidden) == (reason, paths, hidden)
                    assert freshness.describe() == described
                    if hidden:
                        assert "laterOp.m" not in described
    finally:
        ls.stop()

    for path, raw in sources.items():
        assert path.read_bytes() == raw
    stats = json.loads(stats_path.read_text(encoding="utf-8"))
    assert stats["planningAttempts"] == [2 if retry else 1]
    assert stats["rpcCounts"]["matlab/planMutation"] == 1
    assert stats["rpcCounts"].get("matlab/validatePlanFreshness", 0) == (0 if expected_wire is not None else 1)

    if expected_wire is None:
        return

    (payload,) = raw_payloads
    assert payload["outcome"] == "refused"
    assert payload["code"] == "rejected"
    assert payload["reasonCode"] == "rename_collision"
    assert payload["scan"] == "complete"
    assert payload["failedFiles"] == [] and payload["skippedFiles"] == []
    assert payload["unresolvedCandidates"] == [] and payload["blockingSites"] == []

    def norm(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [{**c, "uri": os.path.normcase(PathUtils.uri_to_path(c["uri"]))} for c in records]

    assert norm(payload["collisions"]) == norm(expected_wire)

    (refusal,) = decoded_refusals
    assert refusal.code == "rejected"
    assert refusal.reason_code == "rename_collision"
    assert refusal.scan == "complete"
    assert rendered == expected_rendered


@pytest.mark.parametrize(
    "case",
    [
        "external",
        "indexed_hidden",
        "disk_only",
        "private_static",
        "private_method",
        "private_property",
        "late_hidden",
        "late_visible",
        "free",
        "ordinary_folder",
        "class_move",
        "constructor",
        "implicit",
        "prototype",
        "prototype_only",
        "accessors",
        "accessor_edits",
        "retry",
    ],
)
def test_runtime_matlab_rename_class_members(tmp_path: Path, case: str) -> None:
    """Cases 255-272: class-member renames refuse indexed and excluded external methods, seal late files, and report exact declarations."""
    hold_item_rel = "holdItem.m" if case == "ordinary_folder" else "@Tray/holdItem.m"
    tray_rel = "Tray.m" if case == "ordinary_folder" else "@Tray/Tray.m"
    tray_disp = str(Path(tray_rel))
    hold_item_disp = str(Path(hold_item_rel))
    later_disp = str(Path("@Tray/laterOp.m"))
    tray_uri = (tmp_path / "repo" / tray_rel).as_uri()
    hold_item_uri = (tmp_path / "repo" / hold_item_rel).as_uri()
    target_selector = (
        "Tray/Secret"
        if case == "private_property"
        else ("Tray" if case == "class_move" else ("Tray/secret" if case == "accessors" else "Tray/work"))
    )
    hidden_message = (
        f"Cannot safely rename {target_selector} (rejected). The proposed name conflicts with existing code.\nCollisions (1) hidden=1"
    )
    method_wire = {
        "kind": "binding_conflict",
        "bindingKind": "method",
        "uri": hold_item_uri,
        "range": _fn_range(0, 9, 17),
    }
    disk_wire = {"kind": "resource_conflict", "uri": hold_item_uri, "causes": ["filesystem_shadowing"]}
    both_wire = {"kind": "resource_conflict", "uri": hold_item_uri, "causes": ["destination_exists", "filesystem_shadowing"]}

    files: dict[str, str] = {tray_rel: _TRAY_STATIC_SOURCE}
    code_infos: dict[str, dict[str, Any]] = {}
    disk_only: dict[str, str] = {}
    server_ignored: list[str] = []
    client_ignored: list[str] = []
    late_file: str | None = None
    retry = False
    expected_wire: list[dict[str, Any]] | None = None
    expected_rendered: str | None = None
    expected_edits: list[tuple[tuple[int, int, int, int], str]] | None = None
    expected_stale: tuple[str, tuple[str, ...], int, str] | None = None
    target_rel = tray_rel
    new_name = "holdItem"

    if case in ("external", "indexed_hidden", "retry"):
        files[hold_item_rel] = _HOLD_ITEM_SOURCE
        if case == "indexed_hidden":
            client_ignored = [hold_item_rel]
            expected_rendered = hidden_message
        else:
            expected_rendered = (
                "Cannot safely rename Tray/work (rejected). The proposed name conflicts with existing code.\n"
                "Collisions (1) by zero-based line and UTF-16 column\n"
                f"[method] {hold_item_disp}:0:9 A method uses this name."
            )
        expected_wire = [method_wire]
        retry = case == "retry"
    elif case in ("disk_only", "private_static", "private_method", "private_property"):
        disk_only[hold_item_rel] = _HOLD_ITEM_SOURCE
        server_ignored = [hold_item_rel]
        client_ignored = [hold_item_rel]
        if case == "private_static":
            files[tray_rel] = _TRAY_STATIC_SOURCE.replace("methods (Static)", "methods (Static, Access = private)")
            code_infos[tray_rel] = _tray_class_code_info((tmp_path / "repo" / "@Tray").as_uri(), method_access="private_static")
        elif case == "private_method":
            files[tray_rel] = _TRAY_STATIC_SOURCE.replace("methods (Static)", "methods (Access = private)").replace("work()", "work(obj)")
            code_infos[tray_rel] = _tray_class_code_info((tmp_path / "repo" / "@Tray").as_uri(), method_access="private_instance")
        elif case == "private_property":
            files[tray_rel] = "classdef Tray\n    properties (Access = private)\n        Secret = 1\n    end\nend\n"
            info = _make_script_code_info([])
            info["hasClassInfo"] = True
            info["classDefFolder"] = (tmp_path / "repo" / "@Tray").as_uri()
            info["globalScope"]["classScope"] = {
                "declarationNameId": _make_raw_ident(0, 9, "Tray"),
                "range": [0, 0, 4, 3],
                "isPublic": True,
                "baseClasses": [],
                "propertiesBlocks": [{"name": "properties", "range": [1, 4, 3, 7]}],
                "methodsBlocks": [],
                "eventsBlocks": [],
                "enumerationsBlocks": [],
                "properties": [{"name": "Secret", "range": [2, 8, 2, 14], "isPublic": False}],
                "enumerations": [],
                "nestedScopes": [],
            }
            code_infos[tray_rel] = info
        expected_wire = [disk_wire]
        expected_rendered = hidden_message
    elif case in ("late_hidden", "late_visible"):
        late_file = "@Tray/laterOp.m"
        new_name = "laterOp"
        expected_edits = [((2, 17, 2, 21), "laterOp")]
        if case == "late_hidden":
            server_ignored = [late_file]
            client_ignored = [late_file]
            expected_stale = (
                "The source or destination of a rename changed.",
                (),
                1,
                "The source or destination of a rename changed. hidden=1",
            )
        else:
            expected_stale = (
                "The set of MATLAB files changed.",
                (later_disp,),
                0,
                f"The set of MATLAB files changed. Affected files: {later_disp}",
            )
    elif case == "free":
        disk_only[hold_item_rel] = _HOLD_ITEM_SOURCE
        server_ignored = [hold_item_rel]
        client_ignored = [hold_item_rel]
        new_name = "freshOp"
        expected_edits = [((2, 17, 2, 21), "freshOp")]
    elif case == "ordinary_folder":
        disk_only[hold_item_rel] = _HOLD_ITEM_SOURCE
        server_ignored = [hold_item_rel]
        client_ignored = [hold_item_rel]
        expected_edits = [((2, 17, 2, 21), "holdItem")]
    elif case == "class_move":
        files[hold_item_rel] = _HOLD_ITEM_SOURCE
        expected_wire = [method_wire, both_wire]
        expected_rendered = (
            "Cannot safely rename Tray (rejected). The proposed name conflicts with existing code.\n"
            "Collisions (2) by zero-based line and UTF-16 column\n"
            f"[method] {hold_item_disp}:0:9 A method uses this name.\n"
            f"[destination_exists, filesystem_shadowing] {hold_item_disp} The destination exists and shadows the proposed name."
        )
    elif case in ("constructor", "implicit"):
        if case == "constructor":
            files[tray_rel] = (
                "classdef Tray\n"
                "    methods\n"
                "        function obj = Tray()\n"
                "        end\n"
                "    end\n"
                "    methods (Static)\n"
                "        function work()\n"
                "        end\n"
                "    end\n"
                "end\n"
            )
            code_infos[tray_rel] = _tray_class_code_info((tmp_path / "repo" / "@Tray").as_uri(), ctor=True)
        new_name = "Tray"
        expected_wire = [{"kind": "binding_conflict", "bindingKind": "class_name", "uri": tray_uri, "range": _fn_range(0, 9, 13)}]
        expected_rendered = (
            "Cannot safely rename Tray/work (rejected). The proposed name conflicts with existing code.\n"
            "Collisions (1) by zero-based line and UTF-16 column\n"
            f"[class_name] {tray_disp}:0:9 The name conflicts with the class name."
        )
    elif case == "prototype":
        files[tray_rel] = (
            "classdef Tray\n"
            "    methods\n"
            "        holdItem(obj)\n"
            "    end\n"
            "    methods (Static)\n"
            "        function work()\n"
            "        end\n"
            "    end\n"
            "end\n"
        )
        files[hold_item_rel] = _HOLD_ITEM_SOURCE
        code_infos[tray_rel] = _tray_class_code_info((tmp_path / "repo" / "@Tray").as_uri(), prototype=True)
        expected_wire = [method_wire]
        expected_rendered = (
            "Cannot safely rename Tray/work (rejected). The proposed name conflicts with existing code.\n"
            "Collisions (1) by zero-based line and UTF-16 column\n"
            f"[method] {hold_item_disp}:0:9 A method uses this name."
        )
    elif case == "prototype_only":
        files[tray_rel] = (
            "classdef (Abstract) Tray\n"
            "    methods (Abstract)\n"
            "        taken(obj)\n"
            "    end\n"
            "    methods (Static)\n"
            "        function work()\n"
            "        end\n"
            "    end\n"
            "end\n"
        )
        code_infos[tray_rel] = _tray_class_code_info((tmp_path / "repo" / "@Tray").as_uri(), abstract_method=True)
        new_name = "taken"
        expected_wire = [{"kind": "binding_conflict", "bindingKind": "method", "uri": tray_uri, "range": _fn_range(2, 8, 13)}]
        expected_rendered = (
            "Cannot safely rename Tray/work (rejected). The proposed name conflicts with existing code.\n"
            "Collisions (1) by zero-based line and UTF-16 column\n"
            f"[method] {tray_disp}:2:8 A method uses this name."
        )
    elif case in ("accessors", "accessor_edits"):
        files[tray_rel] = (
            "classdef Tray\n"
            "    properties (Access = private)\n"
            "        secret = 1\n"
            "        hidden = 2\n"
            "    end\n"
            "    methods\n"
            "        function v = get.hidden(obj)\n"
            "            v = obj.hidden;\n"
            "        end\n"
            "        function obj = set.hidden(obj, v)\n"
            "            obj.hidden = v;\n"
            "        end\n"
            "    end\n"
            "end\n"
        )
        code_infos[tray_rel] = _tray_class_code_info((tmp_path / "repo" / "@Tray").as_uri(), with_properties=True)
        if case == "accessors":
            new_name = "hidden"
            expected_wire = [{"kind": "binding_conflict", "bindingKind": "property", "uri": tray_uri, "range": _fn_range(3, 8, 14)}]
            expected_rendered = (
                "Cannot safely rename Tray/secret (rejected). The proposed name conflicts with existing code.\n"
                "Collisions (1) by zero-based line and UTF-16 column\n"
                f"[property] {tray_disp}:3:8 A property uses this name."
            )
        else:
            target_selector = "Tray/hidden"
            new_name = "freshProp"
            expected_edits = [
                ((3, 8, 3, 14), "freshProp"),
                ((6, 25, 6, 31), "freshProp"),
                ((7, 20, 7, 26), "freshProp"),
                ((9, 27, 9, 33), "freshProp"),
                ((10, 16, 10, 22), "freshProp"),
            ]

    _run_paired_class_member_case(
        tmp_path,
        files=files,
        code_infos=code_infos,
        disk_only=disk_only,
        target_rel=target_rel,
        target_selector=target_selector,
        new_name=new_name,
        server_ignored=server_ignored,
        client_ignored=client_ignored,
        late_file=late_file,
        retry=retry,
        expected_wire=expected_wire,
        expected_rendered=expected_rendered,
        expected_edits=expected_edits,
        expected_stale=expected_stale,
    )


@pytest.mark.parametrize(
    "case",
    [
        "builtin",
        "model",
        "repeated_path",
        "distinct_paths",
        "exact_then_wildcard",
        "wildcard_then_exact",
        "two_calls",
        "hidden_caller",
        "retry",
        "fresh",
        "scoped",
    ],
)
def test_runtime_matlab_rename_counted_conflicts(tmp_path: Path, case: str) -> None:
    """Cases 273-283: destination and caller-site rename conflicts are counted once per physical identity and scope."""
    _, harness, package = _resolve_server_repo_and_harness()
    root = tmp_path / "repo"
    root.mkdir()

    is_destination_case = case in ("builtin", "model", "repeated_path", "distinct_paths")
    target_rel = "myHelperFunction.m" if is_destination_case else "+package/sampleFunction.m"
    target_name = "myHelperFunction" if is_destination_case else "sampleFunction"
    target_uri = (root / target_rel).as_uri()
    target_disp = str(Path(target_rel))
    demo_uri = (root / "demo.m").as_uri()
    demo_disp = str(Path("demo.m"))

    sources: dict[str, str] = {target_rel: f"function {target_name}()\nend\n"}
    files: list[dict[str, Any]] = []
    path_map: dict[str, str] = {target_name: target_uri}
    if not is_destination_case:
        path_map["package.sampleFunction"] = target_uri
    builtins: list[str] = []
    rename_probes: dict[str, dict[str, Any]] = {}
    client_ignored: list[str] = []
    retry = case == "retry"
    new_name = "taken"
    expected_wire: list[dict[str, Any]] | None = None
    expected_rendered: str | None = None
    expected_dropped: tuple[str, ...] = ()
    expected_admitted: list[tuple[str, str, NavigationRange | None, str | None]] = []

    def add_caller(lines: list[str]) -> None:
        sources["demo.m"] = "\n".join(lines) + "\n"
        sources["taken.m"] = "function taken()\nend\n"
        path_map["demo"] = demo_uri
        path_map["taken"] = (root / "taken.m").as_uri()

    def mixed_lines(first: str, second: str, call_line: str = "    taken();") -> list[str]:
        return [
            "function demo()",
            f"    import {first}",
            f"    import {second}",
            "    sampleFunction(1,2,3);",
            call_line,
            "end",
        ]

    hijack_wire = {"kind": "site_conflict", "uri": demo_uri, "range": _fn_range(4, 4, 9), "cause": "step2_import_hijack"}
    hijack_rendered = (
        "Cannot safely rename sampleFunction (rejected). The proposed name conflicts with existing code.\n"
        "Collisions (1) by zero-based line and UTF-16 column\n"
        f"[step2_import_hijack] {demo_disp}:4:4 The import would change an existing unqualified reference."
    )
    if case == "builtin":
        new_name = "disp"
        builtins = ["disp"]
        expected_wire = [{"kind": "destination_conflict", "uri": target_uri, "cause": "builtin_shadowing"}]
        expected_admitted = [(target_rel, "builtin_shadowing", None, None)]
        expected_rendered = (
            f"Cannot safely rename {target_name} (rejected). The proposed name conflicts with existing code.\n"
            "Collisions (1)\n"
            f"[builtin_shadowing] {target_disp} The name conflicts with a MATLAB built-in."
        )
    elif case == "model":
        new_name = "slModel"
        rename_probes = {"slModel": {"hasLoadedSimulinkModel": True}}
        expected_wire = [{"kind": "destination_conflict", "uri": target_uri, "cause": "simulink_model_shadowing"}]
        expected_admitted = [(target_rel, "simulink_model_shadowing", None, None)]
        expected_rendered = (
            f"Cannot safely rename {target_name} (rejected). The proposed name conflicts with existing code.\n"
            "Collisions (1)\n"
            f"[simulink_model_shadowing] {target_disp} The name conflicts with a Simulink model."
        )
    elif case in ("repeated_path", "distinct_paths"):
        visible_rel = "visible/taken.m"
        hidden_rel = "ignored/taken.m"
        visible_uri = (root / visible_rel).as_uri()
        hidden_uri = (root / hidden_rel).as_uri()
        sources[visible_rel] = "function taken()\nend\n"
        path_map["taken"] = visible_uri
        if case == "repeated_path":
            rename_probes = {"taken": {"entries": [str(root / visible_rel)]}}
            expected_wire = [{"kind": "destination_conflict", "uri": target_uri, "cause": "path_shadowing", "relatedUri": visible_uri}]
            expected_admitted = [(target_rel, "path_shadowing", None, visible_rel)]
            expected_rendered = (
                f"Cannot safely rename {target_name} (rejected). The proposed name conflicts with existing code.\n"
                "Collisions (1)\n"
                f"[path_shadowing] {target_disp} (also {Path(visible_rel)}) The destination conflicts with a symbol on the MATLAB path."
            )
        else:
            sources[hidden_rel] = "function taken()\nend\n"
            client_ignored = ["ignored"]
            rename_probes = {
                "taken|": {"entries": [str(root / visible_rel)]},
                f"taken|{os.path.normcase(str(root))}": {"entries": [str(root / hidden_rel)]},
            }
            expected_wire = [
                {"kind": "destination_conflict", "uri": target_uri, "cause": "path_shadowing", "relatedUri": visible_uri},
                {"kind": "destination_conflict", "uri": target_uri, "cause": "path_shadowing", "relatedUri": hidden_uri},
            ]
            expected_admitted = [(target_rel, "path_shadowing", None, visible_rel)]
            expected_dropped = ("ignored_path",)
            expected_rendered = (
                f"Cannot safely rename {target_name} (rejected). The proposed name conflicts with existing code.\n"
                "Collisions (2) hidden=1\n"
                f"[path_shadowing] {target_disp} (also {Path(visible_rel)}) The destination conflicts with a symbol on the MATLAB path."
            )
    elif case in ("exact_then_wildcard", "wildcard_then_exact", "retry"):
        first, second = (
            ("package.*", "package.sampleFunction") if case == "wildcard_then_exact" else ("package.sampleFunction", "package.*")
        )
        add_caller(mixed_lines(first, second))
        expected_wire = [hijack_wire]
        expected_admitted = [
            (
                "demo.m",
                "step2_import_hijack",
                NavigationRange(start=NavigationPosition(line=4, character=4), end=NavigationPosition(line=4, character=9)),
                None,
            )
        ]
        expected_rendered = hijack_rendered
    elif case == "two_calls":
        add_caller(mixed_lines("package.sampleFunction", "package.*", "    taken(); taken();"))
        expected_wire = [
            hijack_wire,
            {"kind": "site_conflict", "uri": demo_uri, "range": _fn_range(4, 13, 18), "cause": "step2_import_hijack"},
        ]
        expected_admitted = [
            (
                "demo.m",
                "step2_import_hijack",
                NavigationRange(start=NavigationPosition(line=4, character=4), end=NavigationPosition(line=4, character=9)),
                None,
            ),
            (
                "demo.m",
                "step2_import_hijack",
                NavigationRange(start=NavigationPosition(line=4, character=13), end=NavigationPosition(line=4, character=18)),
                None,
            ),
        ]
        expected_rendered = (
            "Cannot safely rename sampleFunction (rejected). The proposed name conflicts with existing code.\n"
            "Collisions (2) by zero-based line and UTF-16 column\n"
            f"[step2_import_hijack] {demo_disp}:4:4 The import would change an existing unqualified reference.\n"
            f"[step2_import_hijack] {demo_disp}:4:13 The import would change an existing unqualified reference."
        )
    elif case == "hidden_caller":
        add_caller(mixed_lines("package.sampleFunction", "package.*"))
        client_ignored = ["demo.m"]
        expected_wire = [hijack_wire]
        expected_dropped = ("ignored_path",)
        expected_rendered = (
            "Cannot safely rename sampleFunction (rejected). The proposed name conflicts with existing code.\nCollisions (1) hidden=1"
        )
    elif case == "scoped":
        add_caller(
            [
                "function demo()",
                "    import package.sampleFunction",
                "    import package.*",
                "    sampleFunction(1,2,3);",
                "    taken();",
                "end",
                "function side()",
                "    import package.*",
                "    taken();",
                "end",
            ]
        )
        expected_wire = [
            hijack_wire,
            {"kind": "site_conflict", "uri": demo_uri, "range": _fn_range(8, 4, 9), "cause": "step5_wildcard_reverse_capture"},
        ]
        expected_admitted = [
            (
                "demo.m",
                "step2_import_hijack",
                NavigationRange(start=NavigationPosition(line=4, character=4), end=NavigationPosition(line=4, character=9)),
                None,
            ),
            (
                "demo.m",
                "step5_wildcard_reverse_capture",
                NavigationRange(start=NavigationPosition(line=8, character=4), end=NavigationPosition(line=8, character=9)),
                None,
            ),
        ]
        expected_rendered = (
            "Cannot safely rename sampleFunction (rejected). The proposed name conflicts with existing code.\n"
            "Collisions (2) by zero-based line and UTF-16 column\n"
            f"[step2_import_hijack] {demo_disp}:4:4 The import would change an existing unqualified reference.\n"
            f"[step5_wildcard_reverse_capture] {demo_disp}:8:4 A wildcard import would change an existing reference."
        )
    else:  # fresh
        new_name = "freshFn"
        sources["demo.m"] = "function demo()\n    import package.*\n    sampleFunction(1,2,3);\nend\n"
        path_map["demo"] = demo_uri

    for rel_path, source in sources.items():
        path = root / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(source.encode("utf-8"))
        spec: dict[str, Any] = {"uri": path.as_uri(), "source": source, "lifecycleState": "closed"}
        if rel_path.startswith("+"):
            spec["pkg"] = rel_path.split("/", 1)[0][1:]
        files.append(spec)

    raw_payloads: list[dict[str, Any]] = []
    decoded_refusals: list[RenameRefusal] = []
    real_decode = MatlabMutationRefusal.decode

    def capture_decode(self: MatlabMutationRefusal, payload: dict[str, Any], operation: Any) -> MutationRefusal:
        raw_payloads.append(payload)
        decoded = real_decode(self, payload, operation)
        assert isinstance(decoded, RenameRefusal)
        decoded_refusals.append(decoded)
        return decoded

    mutations = [{"trigger": "planMutation", "onRequest": 1, "onCall": 1, "kind": "resolver_cache_epoch"}] if retry else []
    ls, stats_path = _launch_paired_navigation_server(
        tmp_path,
        repo_root=root,
        fixture_payload={
            "workspaceRootUri": root.as_uri(),
            "indexWorkspace": True,
            "builtins": builtins,
            "renameProbes": rename_probes,
            "files": files,
            "pathMap": path_map,
            "mutations": mutations,
        },
        stdio_harness=harness,
        server_package_json=package,
        ignored_paths=client_ignored,
    )
    try:
        ls.start()
        api = _make_navigation_api(ls)
        project = api._get_project()
        project.language_server_manager = None
        project.project_config.encoding = "utf-8"
        nav = ls.get_authoritative_navigation()
        mutations_api = ls.get_authoritative_mutations()
        with patch.object(MatlabMutationRefusal, "decode", capture_decode):
            if expected_wire is not None:
                rendered = api.rename_symbol(target_name, target_rel, new_name)
            else:
                plan = mutations_api.plan_rename(nav.bind_name_target(target_rel, target_name), new_name)
                assert isinstance(plan, MutationPlan), plan
                assert raw_payloads == [] and decoded_refusals == []
                changes = plan.workspace_edit["documentChanges"]
                assert changes is not None and len(changes) == 3
                edits_by_rel: dict[str, list[tuple[tuple[int, int, int, int], str]]] = {}
                for change in changes:
                    if "edits" in change:
                        rel = Path(PathUtils.uri_to_path(change["textDocument"]["uri"])).relative_to(root).as_posix()
                        edits_by_rel[rel] = [
                            (
                                (
                                    e["range"]["start"]["line"],
                                    e["range"]["start"]["character"],
                                    e["range"]["end"]["line"],
                                    e["range"]["end"]["character"],
                                ),
                                e["newText"],
                            )
                            for e in change["edits"]
                        ]
                assert edits_by_rel == {
                    "+package/sampleFunction.m": [((0, 9, 0, 23), "freshFn")],
                    "demo.m": [((2, 4, 2, 18), "freshFn")],
                }
                move = changes[-1]
                assert move["kind"] == "rename"
                assert Path(PathUtils.uri_to_path(move["oldUri"])).relative_to(root).as_posix() == "+package/sampleFunction.m"
                assert Path(PathUtils.uri_to_path(move["newUri"])).relative_to(root).as_posix() == "+package/freshFn.m"
                assert isinstance(ls.validate_plan_freshness(plan), SealedPlan)
    finally:
        ls.stop()

    for rel_path, source in sources.items():
        assert (root / rel_path).read_bytes() == source.encode("utf-8")
    stats = json.loads(stats_path.read_text(encoding="utf-8"))
    assert stats["planningAttempts"] == [2 if retry else 1]
    assert stats["rpcCounts"]["matlab/planMutation"] == 1

    if expected_wire is None:
        return

    (payload,) = raw_payloads
    assert payload["outcome"] == "refused"
    assert payload["code"] == "rejected"
    assert payload["reasonCode"] == "rename_collision"
    assert payload["scan"] == "complete"
    assert payload["failedFiles"] == [] and payload["skippedFiles"] == []
    assert payload["unresolvedCandidates"] == [] and payload["blockingSites"] == []

    def norm(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
        normalized = []
        for record in records:
            item = {**record, "uri": os.path.normcase(PathUtils.uri_to_path(record["uri"]))}
            if "relatedUri" in item:
                item["relatedUri"] = os.path.normcase(PathUtils.uri_to_path(item["relatedUri"]))
            normalized.append(item)
        return normalized

    assert norm(payload["collisions"]) == norm(expected_wire)

    (refusal,) = decoded_refusals
    assert refusal.code == "rejected"
    assert refusal.reason_code == "rename_collision"
    assert refusal.scan == "complete"
    assert refusal.dropped_collisions == expected_dropped
    assert len(refusal.collisions) == len(expected_admitted)
    for collision, (rel_path, cause, expected_range, related_rel) in zip(refusal.collisions, expected_admitted, strict=True):
        assert collision.relative_path == str(Path(rel_path))
        assert collision.cause == cause
        assert collision.related_path == (str(Path(related_rel)) if related_rel is not None else None)
        if expected_range is not None:
            assert isinstance(collision, RenameSiteConflict)
            assert collision.range == expected_range
        else:
            assert isinstance(collision, RenameDestinationConflict)
    if case == "hidden_caller":
        assert "demo.m" not in rendered and "demo" not in rendered and "4:4" not in rendered and "step2" not in rendered
    if case == "distinct_paths":
        assert "ignored" not in rendered and "file://" not in rendered
    assert rendered == expected_rendered


@pytest.mark.parametrize("operation", ["rename", "safeDelete"])
def test_runtime_matlab_mutation_ignores_non_eligible_failed_entries(tmp_path: Path, operation: str) -> None:
    """Plan and seal local and workspace mutations when unrelated non-eligible failed entries exist in the index."""
    _, harness, package_json = _resolve_server_repo_and_harness()
    repo = tmp_path / "repo"
    repo.mkdir()
    main_file = repo / "main.m"
    unused_file = repo / "unused.m"
    mlx_file = repo / "notebook.mlx"
    main_src = "function main()\nend\n\nfunction deadLocal()\nend\n"
    unused_src = "function unused()\nend\n"
    main_file.write_bytes(main_src.encode("utf-8"))
    unused_file.write_bytes(unused_src.encode("utf-8"))
    mlx_file.write_bytes(b"PK\x03\x04fake-mlx-payload")

    ls, _stats_path = _launch_paired_navigation_server(
        tmp_path,
        repo_root=repo,
        fixture_payload={
            "workspaceRootUri": repo.as_uri(),
            "indexWorkspace": True,
            "files": [
                {"uri": main_file.as_uri(), "source": main_src, "lifecycleState": "closed"},
                {"uri": unused_file.as_uri(), "source": unused_src, "lifecycleState": "closed"},
                {
                    "uri": mlx_file.as_uri(),
                    "source": "",
                    "lifecycleState": "closed",
                    "markFailed": "Binary .mlx file failed parse",
                    "includeInEligible": False,
                },
            ],
            "pathMap": {
                "main": main_file.as_uri(),
                "unused": unused_file.as_uri(),
            },
        },
        stdio_harness=harness,
        server_package_json=package_json,
    )

    try:
        ls.start()
        nav = ls.get_authoritative_navigation()
        mutations = ls.get_authoritative_mutations()

        for rel_path, symbol_name, replacement in (
            ("unused.m", "unused", "renamedUnused"),
            ("main.m", "deadLocal", "renamedLocal"),
        ):
            target = nav.bind_name_target(rel_path, symbol_name)
            planned = mutations.plan_rename(target, replacement) if operation == "rename" else mutations.plan_safe_delete(target)
            assert isinstance(planned, MutationPlan), planned
            assert isinstance(ls.validate_plan_freshness(planned), SealedPlan)
    finally:
        ls.stop()
