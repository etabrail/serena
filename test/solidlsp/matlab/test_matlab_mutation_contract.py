"""Paired mutation planning over framed MATLAB language-server stdio."""

from __future__ import annotations

import dataclasses
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from solidlsp.language_servers.matlab_mutation import MatlabAuthoritativeMutations
from solidlsp.ls import (
    CommittedSyncFailedError,
    DocumentTextEdit,
    MutationPlan,
    SealedPlan,
    StalePlan,
)
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.ls_utils import PathUtils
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


@pytest.mark.parametrize("coverage", ["complete", "partial"])
@pytest.mark.parametrize("operation", ["rename", "safeDelete"])
def test_runtime_matlab_mutation_evidence(tmp_path: Path, operation: str, coverage: str) -> None:
    """A conditional import must preserve confirmed conflicts in the same planning response."""
    message = _mutation_refusal(tmp_path, operation, coverage)
    if operation == "rename":
        assert "Collisions (1)" in message and "string_dispatch_reference" in message, message
        assert message.count("Literal string-dispatch reference") == 1, message
        assert "zero-based" in message and "dynamicCaller.m:1" in message, message
    else:
        assert "Blocking references (2)" in message and "caller.m" in message and "dynamicCaller.m" in message, message
    if coverage == "partial":
        assert "partial" in message and "Unresolved candidates (2)" in message, message
    else:
        assert "rejected" in message, message


@pytest.mark.parametrize("case", ["admitted", "mixed", "hidden-only", "conditional", "skipped", "limit"])
@pytest.mark.parametrize("operation", ["rename", "safeDelete"])
def test_runtime_matlab_mutation_admission(tmp_path: Path, operation: str, case: str) -> None:
    """Project rules control which evidence the editor can show for a refused mutation."""
    message = _mutation_refusal(tmp_path, operation, case)
    conflicts = "Collisions" if operation == "rename" else "Blocking references"
    if case == "admitted":
        assert "rejected" in message and "dynamicCaller.m" in message, message
        if operation == "rename":
            assert "Collisions (1)" in message and "feval(" in message, message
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
