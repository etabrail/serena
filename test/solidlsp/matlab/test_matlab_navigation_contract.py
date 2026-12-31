"""Paired cross-repository MATLAB navigation contract tests over real framed JSON-RPC stdio."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import pathlib
from typing import Any
from unittest.mock import Mock

import pytest

from serena.repl.api.lsp_api import LspApi, LspOutgoingCalls
from serena.symbol import LanguageServerSymbolLocation, LanguageServerSymbolRetriever
from serena.tools.symbol_tools import FindImplementationsTool
from serena.util.text_utils import MatchedConsecutiveLines
from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.ls_utils import PathUtils
from solidlsp.lsp_protocol_handler.lsp_types import ErrorCodes, LSPErrorCodes, SymbolKind
from solidlsp.lsp_protocol_handler.server import LSPError
from solidlsp.navigation import (
    BoundNameTarget,
    BoundPositionTarget,
    ExternalDefinitionCandidate,
    ExternalNavigationTarget,
    FileExternalTarget,
    LocalDefinitionCandidate,
    NavigationEntity,
    NavigationPosition,
    ResolvedCallSite,
    ScriptTarget,
    UnresolvedCallSite,
    WorkspaceCallee,
)
from solidlsp.symbol_source import (
    DiskSourceEvidence,
    OpenSourceEvidence,
    StaleSymbolSourceError,
    SymbolSourceSnapshot,
    SymbolSourceVerifier,
)
from test.solidlsp.matlab.contract_fixtures import MatlabContractFixture
from test.solidlsp.matlab.contract_stdio import PairedMatlabServer, resolve_paired_stdio_server


def _resolve_server_repo_and_harness() -> tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
    paired = resolve_paired_stdio_server("navigation")
    return paired.repo, paired.entrypoint, paired.package_json


def _launch_paired_navigation_server(
    scenario_dir: pathlib.Path,
    *,
    repo_root: pathlib.Path,
    fixture_payload: dict[str, Any],
    stdio_harness: pathlib.Path,
    server_package_json: pathlib.Path,
    index_workspace: bool = True,
    ignored_paths: list[str] | None = None,
) -> tuple[MatlabLanguageServer, pathlib.Path]:
    paired = PairedMatlabServer(
        harness="navigation",
        repo=server_package_json.parent,
        package_json=server_package_json,
        entrypoint=stdio_harness,
    )
    launcher = paired.write_launcher(scenario_dir, fixture_payload)
    ls = launcher.create_language_server(
        repo_root,
        index_workspace=index_workspace,
        ignored_paths=ignored_paths,
        additional_workspace_folders=[
            PathUtils.uri_to_path(uri) for uri in fixture_payload.get("workspaceFolderUris", []) if uri != repo_root.as_uri()
        ],
    )
    return ls, launcher.stats_path


def test_runtime_matlab_declaration_contract(tmp_path: pathlib.Path) -> None:
    """
    Paired declaration contract over real framed stdio:
    - Real TS producer -> Python materializer with physical entity identity and open/closed evidence
    - Multiple valid struct-field writes survive wire contract and raw-location projection
    - Script file entity with full verified range and body
    - External @Class method preserves physical URI/range and implementation-over-prototype preference
    - Former unbound textDocument/position request shape is strictly rejected with InvalidParams
    """
    server_repo, stdio_harness, server_package_json = _resolve_server_repo_and_harness()
    fixtures = MatlabContractFixture.NAVIGATION.load(server_repo)["fixtures"]

    scenario_dir = tmp_path / "declaration_contract"
    repo_root = scenario_dir / "repo"
    repo_root.mkdir(parents=True)

    basic = fixtures["basic_function"]
    multi = fixtures["multi_field_writes"]
    ext_cls = fixtures["external_class_method"]
    script_src = "%% Lead\nx = 1;\ny = x + 2;\n"

    # Write real workspace files on disk
    callee_file = repo_root / basic["callee"]["relativePath"]
    caller_file = repo_root / basic["caller"]["relativePath"]
    multi_file = repo_root / multi["relativePath"]
    widget_dir = repo_root / "@Widget"
    widget_dir.mkdir(parents=True)
    widget_cls_file = repo_root / ext_cls["classdef"]["relativePath"]
    widget_impl_file = repo_root / ext_cls["implementation"]["relativePath"]
    script_file = repo_root / "startup_script.m"
    script_caller_file = repo_root / "call_script.m"
    script_caller_src = "function call_script()\n    startup_script;\nend\n"

    callee_file.write_bytes(basic["callee"]["source"].encode("utf-8"))
    caller_file.write_bytes(basic["caller"]["source"].encode("utf-8"))
    multi_file.write_bytes(multi["source"].encode("utf-8"))
    widget_cls_file.write_bytes(ext_cls["classdef"]["source"].encode("utf-8"))
    widget_impl_file.write_bytes(ext_cls["implementation"]["source"].encode("utf-8"))
    script_file.write_bytes(script_src.encode("utf-8"))
    script_caller_file.write_bytes(script_caller_src.encode("utf-8"))

    fixture_payload = {
        "workspaceRootUri": repo_root.as_uri(),
        "indexWorkspace": True,
        "files": [
            {"uri": callee_file.as_uri(), "source": basic["callee"]["source"], "lifecycleState": "closed"},
            {"uri": caller_file.as_uri(), "source": basic["caller"]["source"], "lifecycleState": "closed"},
            {"uri": multi_file.as_uri(), "source": multi["source"], "lifecycleState": "closed"},
            {
                "uri": widget_cls_file.as_uri(),
                "source": ext_cls["classdef"]["source"],
                "classDefFolder": widget_dir.as_uri(),
                "lifecycleState": "closed",
            },
            {
                "uri": widget_impl_file.as_uri(),
                "source": ext_cls["implementation"]["source"],
                "classDefFolder": widget_dir.as_uri(),
                "isExternalClassMethod": True,
                "lifecycleState": "closed",
            },
            {"uri": script_file.as_uri(), "source": script_src, "lifecycleState": "closed"},
            {"uri": script_caller_file.as_uri(), "source": script_caller_src, "lifecycleState": "closed"},
        ],
        "pathMap": {
            "callee": callee_file.as_uri(),
            "Widget": widget_cls_file.as_uri(),
            "startup_script": script_file.as_uri(),
        },
    }

    ls, stats_path = _launch_paired_navigation_server(
        scenario_dir,
        repo_root=repo_root,
        fixture_payload=fixture_payload,
        stdio_harness=stdio_harness,
        server_package_json=server_package_json,
    )

    try:
        ls.start()
        nav = ls.get_authoritative_navigation()

        # 1. Closed bound definition -> physical symbol entity + closed disk evidence + verified body; closed file stays closed
        snap_closed, _view = nav.capture_source_view("caller.m")
        assert isinstance(snap_closed.evidence, DiskSourceEvidence)
        assert snap_closed.evidence.raw_byte_sha256 == basic["caller"]["sha256"]
        assert not ls.open_file_buffers

        def_res = nav.resolve_definition(
            BoundPositionTarget(source=snap_closed, position=NavigationPosition(line=1, character=12)),
            include_body=True,
        )
        assert not ls.open_file_buffers, "Closed definition input must remain closed"
        assert def_res.status == "resolved"
        assert len(def_res.declarations) == 1
        decl = def_res.declarations[0]
        assert decl.entity_kind == "symbol"
        assert decl.name == "callee"
        assert decl.name_path == "callee"
        assert decl.symbol_kind == SymbolKind.Function
        assert decl.relative_path == "callee.m"
        assert isinstance(decl.source_snapshot.evidence, DiskSourceEvidence)
        assert decl.source_snapshot.evidence.raw_byte_sha256 == basic["callee"]["sha256"]
        assert decl.body is not None
        assert decl.body.get_text() == "function y = callee(x)\n    y = x + 1;\nend"

        # 2. Open bound definition -> open source evidence preserved
        with ls.open_file("caller.m") as fb:
            snap_open, _open_view = nav.capture_source_view("caller.m")
            assert isinstance(snap_open.evidence, OpenSourceEvidence)
            assert snap_open.evidence.open_version == fb.version
            assert snap_open.evidence.text_utf8_sha256 == basic["caller"]["sha256"]
            open_def = nav.resolve_definition(
                BoundPositionTarget(source=snap_open, position=NavigationPosition(line=1, character=12)),
                include_body=False,
            )
            assert open_def.status == "resolved"
            assert open_def.primary_declaration is not None
            assert open_def.primary_declaration.name == "callee"

        # 3. Multiple valid struct-field writes -> BOTH sites survive wire contract and raw-location projection
        snap_multi, _ = nav.capture_source_view("multi_writes.m")
        multi_def = nav.resolve_definition(
            BoundPositionTarget(source=snap_multi, position=NavigationPosition(line=3, character=11)),
            include_body=True,
        )
        assert multi_def.status == "resolved"
        assert len(multi_def.declarations) == 2
        assert all(d.entity_kind == "binding" and d.symbol_kind == SymbolKind.Field for d in multi_def.declarations)
        assert [(d.range.start.line, d.range.start.character, d.range.end.line, d.range.end.character) for d in multi_def.declarations] == [
            tuple(multi["write1FieldRange"]),
            tuple(multi["write2FieldRange"]),
        ]
        assert multi_def.declarations[0].body is not None
        assert multi_def.declarations[0].body.get_text() == "field"

        raw_locs = ls.request_definition_with_status("multi_writes.m", 3, 11)
        assert raw_locs.status == "resolved"
        assert len(raw_locs.locations) == 2

        # 4. Script target -> explicit file entity with full verified analysis range (never hijacked by leading %% section)
        snap_sc, _ = nav.capture_source_view("call_script.m")
        script_def = nav.resolve_definition(
            BoundPositionTarget(source=snap_sc, position=NavigationPosition(line=1, character=6)),
            include_body=True,
        )
        assert script_def.status == "resolved"
        assert len(script_def.declarations) == 1
        sc_ent = script_def.declarations[0]
        assert sc_ent.entity_kind == "file"
        assert sc_ent.symbol_kind == SymbolKind.File
        assert sc_ent.name == "startup_script"
        assert sc_ent.range.start == NavigationPosition(line=0, character=0)
        assert sc_ent.range.end == NavigationPosition(line=2, character=10)
        assert sc_ent.body is not None
        assert sc_ent.body.get_text() == "%% Lead\nx = 1;\ny = x + 2;"

        # 5. External @Class method prototype -> resolves to physical @Widget/compute.m implementation
        snap_widget, _ = nav.capture_source_view("@Widget/Widget.m")
        proto_def = nav.resolve_definition(
            BoundPositionTarget(source=snap_widget, position=NavigationPosition(line=2, character=13)),
            include_body=True,
        )
        assert proto_def.status == "resolved"
        assert proto_def.primary_declaration is not None
        impl = proto_def.primary_declaration
        assert impl.entity_kind == "symbol"
        assert impl.name == "compute"
        assert impl.declaration_role == "implementation"
        assert impl.relative_path.replace("\\", "/") == "@Widget/compute.m"
        assert impl.qualified_name == "Widget.compute"
        assert impl.body is not None
        assert "callee(x)" in impl.body.get_text()

        # 6. Strict rejection of former unbound request shape on matlab/definitionWithStatus
        with pytest.raises(SolidLSPException) as legacy_exc:
            ls.server.send_request(
                "matlab/definitionWithStatus",
                {"textDocument": {"uri": caller_file.as_uri()}, "position": {"line": 1, "character": 12}},
            )
        assert isinstance(legacy_exc.value.cause, LSPError)
        assert legacy_exc.value.cause.code == ErrorCodes.InvalidParams
    finally:
        ls.stop()

    assert not ls.server.is_running()
    stats = json.loads(stats_path.read_text(encoding="utf-8"))
    assert stats["rpcCounts"]["matlab/definitionWithStatus"] == 7


def _make_retriever_for_ls(ls: MatlabLanguageServer) -> LanguageServerSymbolRetriever:
    ls_manager = Mock()
    ls_manager.get_language_server.return_value = ls
    project = Mock()
    project.project_root = ls.repository_root_path
    project.serena_config.symbol_info_budget = 5.0
    project.project_config.symbol_info_budget = None
    project.get_language_server_manager_or_raise.return_value = ls_manager
    return LanguageServerSymbolRetriever(project)


def _make_navigation_api(ls: MatlabLanguageServer) -> LspApi:
    agent = Mock()
    project = agent.get_active_project_or_raise.return_value
    project.project_root = ls.repository_root_path
    project.get_language_server_manager_or_raise.return_value.get_language_server.return_value = ls
    agent.serena_config.default_max_tool_answer_chars = 100_000
    return LspApi(agent)


@pytest.mark.parametrize("case", ["ignored-match", "ignored-diagnostic"])
@pytest.mark.parametrize("operation", ["references", "implementations"])
def test_runtime_matlab_navigation_coverage(tmp_path: pathlib.Path, operation: str, case: str) -> None:
    """Retain the release warning when project rules exclude a match or a diagnostic."""
    _, harness, package = _resolve_server_repo_and_harness()
    root = tmp_path / "repo"
    extra = tmp_path / "extra"
    ignored = extra / "ignored"
    root.mkdir()
    ignored.mkdir(parents=True)

    # select one visible match and one item subject to admission in the second workspace
    if operation == "references":
        target = root / "callee.m"
        sources = {
            target: "function y = callee(x)\n    y = x + 1;\nend\n",
            root / "caller.m": "function y = caller(x)\n    y = callee(x);\nend\n",
        }
        if case == "ignored-match":
            sources[ignored / "hiddenCaller.m"] = "function y = hiddenCaller(x)\n    y = callee(x);\nend\n"
    else:
        target = root / "Base.m"
        sources = {target: "classdef Base\nend\n", root / "Child.m": "classdef Child < Base\nend\n"}
        if case == "ignored-match":
            sources[ignored / "HiddenChild.m"] = "classdef HiddenChild < Base\nend\n"
    skipped = ignored / "hiddenLarge.m" if case == "ignored-diagnostic" else root / "large.m"
    sources[skipped] = "x = 1;\n" * 100
    files = []
    for path, text in sources.items():
        path.write_bytes(text.encode("utf-8"))
        spec = {"uri": path.as_uri(), "source": text, "lifecycleState": "closed"}
        if path == skipped:
            spec["markSkipped"] = "File exceeds maxFileSizeForAnalysis."
        files.append(spec)

    ls, stats_path = _launch_paired_navigation_server(
        tmp_path,
        repo_root=root,
        fixture_payload={
            "workspaceRootUri": root.as_uri(),
            "workspaceFolderUris": [root.as_uri(), extra.as_uri()],
            "indexWorkspace": True,
            "files": files,
            "pathMap": {target.stem: target.as_uri()},
            "envInfo": None,
        },
        stdio_harness=harness,
        server_package_json=package,
        ignored_paths=["ignored/**"],
    )
    try:
        ls.start()
        api = _make_navigation_api(ls)
        if operation == "references":
            result = api.find_referencing_symbols(target.stem, target.name)
            assert [ref.get_relative_path() for ref in result.references] == ["caller.m"]
            assert set(result.result.coverage.coverage_causes) == {"release_unavailable", "skipped_files"}
        else:
            result = api.find_implementations(target.stem, target.name)
            assert [symbol.relative_path for symbol in result.symbols] == ["Child.m"]

            # preserve the same evidence through selection, location projection and display filtering
            retriever = _make_retriever_for_ls(ls)
            named = retriever.find_implementing_symbols_with_status(target.stem, target.name)
            positioned = ls.request_implementation_with_status(target.name, 0, 9)
            filtered = retriever.find_implementing_symbols_by_location_with_status(
                LanguageServerSymbolLocation(target.name, 0, 9), exclude_kinds=[SymbolKind.Class]
            )
            assert [loc["relativePath"] for loc in positioned.locations] == ["Child.m"]
            assert filtered.symbols == []
            assert named.coverage == positioned.coverage == filtered.coverage
            assert named.coverage.status == "partial"
            assert set(named.coverage.coverage_causes) == {"release_unavailable", "skipped_files"}
            hidden = api.find_implementations(target.stem, target.name, exclude_kinds=[SymbolKind.Class])
            assert hidden.symbols == []
            assert hidden.completeness_warning == result.completeness_warning

        # distinguish dropped matches from rejected diagnostics without exposing their paths
        warning = result.completeness_warning
        assert warning is not None and "partial" in warning
        assert warning.count("MATLAB release is unknown") == 1
        rendered = result.represent()
        assert all(name not in rendered for name in ("hiddenLarge", "hiddenCaller", "HiddenChild"))
        if case == "ignored-match":
            assert warning.count("dropped_locations=1") == 1
            assert "skipped_files=1" in warning and warning.lower().count("skipped") == 1
            assert "dropped_diagnostics" not in warning
        else:
            assert warning.count("dropped_diagnostics=1") == 1
            assert "dropped_locations" not in warning and "skipped_files=1" not in warning

        # require the same coverage details when diagnostics need a complete reference search
        if operation == "references":
            with pytest.raises(ValueError, match="status 'partial'") as by_name:
                api.get_diagnostics_for_symbol(target.stem, reference_file=target.name, check_symbol_references=True)
            with pytest.raises(ValueError, match="status 'partial'") as by_position:
                _make_retriever_for_ls(ls).get_symbol_diagnostics_by_location(
                    LanguageServerSymbolLocation(target.name, 0, 13), check_symbol_references=True
                )
            for failure in (by_name, by_position):
                message = str(failure.value)
                assert message.count("MATLAB release is unknown") == 1
                assert "hiddenLarge" not in message and "hiddenCaller" not in message
                if case == "ignored-match":
                    assert message.count("skipped_files=1") == 1 and message.count("dropped_locations=1") == 1
                else:
                    assert message.count("dropped_diagnostics=1") == 1 and "dropped_locations" not in message
            stats = json.loads(stats_path.read_text(encoding="utf-8"))
            assert "textDocument/diagnostic" not in stats["rpcCounts"]
            assert stats["diagnosticPullUris"] == []
    finally:
        ls.stop()


def test_runtime_matlab_private_helper(tmp_path: pathlib.Path) -> None:
    """Keep a private helper's callers inside its folder and reject destructive edits."""
    _, harness, package = _resolve_server_repo_and_harness()
    root = tmp_path / "repo"
    helper = "function y = estimate(x)\n    y = x + 1;\nend\n"
    sources = {
        "fit/private/estimate.m": helper,
        "fit/direct.m": "function y = direct(x)\n    y = estimate(x);\nend\n",
        "fit/indirect.m": "function y = indirect(x)\n    y = cellfun(@estimate, x);\nend\n",
        "other/private/estimate.m": helper,
        "other/caller.m": "function y = caller(x)\n    y = estimate(x);\nend\n",
    }
    for name, text in sources.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(text.encode())
    ls, _ = _launch_paired_navigation_server(
        tmp_path,
        repo_root=root,
        fixture_payload={
            "workspaceRootUri": root.as_uri(),
            "indexWorkspace": True,
            "files": [{"uri": (root / name).as_uri(), "source": text, "lifecycleState": "closed"} for name, text in sources.items()],
            "pathMap": {},
        },
        stdio_harness=harness,
        server_package_json=package,
    )
    try:
        ls.start()
        api = _make_navigation_api(ls)
        target = "fit/private/estimate.m"
        refs = api.find_referencing_symbols("estimate", target, require_complete=True)
        assert [(pathlib.Path(ref.get_relative_path()).as_posix(), ref.line) for ref in refs.references] == [
            ("fit/direct.m", 1),
            ("fit/indirect.m", 1),
        ]
        assert "Cannot safely delete" in api.safe_delete_symbol("estimate", target)
        assert "Cannot safely rename" in api.rename_symbol("estimate", target, "otherEstimate")
        for name, text in sources.items():
            assert (root / name).read_bytes() == text.encode()
        assert not (root / "fit/private/otherEstimate.m").exists()
    finally:
        ls.stop()


def test_runtime_matlab_reference_files(tmp_path: pathlib.Path) -> None:
    """Keep reference sites in source order and render each site under its physical owner."""
    _, harness, package = _resolve_server_repo_and_harness()
    root = tmp_path / "repo"
    root.mkdir()
    calls = [f"    a = callee(a + {n});" for n in range(130)]
    sources = {
        "callee.m": "function y = callee(x)\n    y = x + 1;\nend\n",
        "caller.m": "function z = caller(a)\n" + "\n".join(calls) + "\n    z = a;\nend\n",
        "run_demo.m": "top_val = callee(1);\n%% Analysis Section\nsec_val = callee(2);\n",
        "unused.m": "function y = unused(x)\n    % Return the argument.\n    y = x;\nend\n",
    }
    for name, text in sources.items():
        (root / name).write_bytes(text.encode("utf-8"))

    callee_uri = (root / "callee.m").as_uri()
    ls, stats_path = _launch_paired_navigation_server(
        tmp_path,
        repo_root=root,
        fixture_payload={
            "workspaceRootUri": root.as_uri(),
            "indexWorkspace": True,
            "files": [{"uri": (root / name).as_uri(), "source": text, "lifecycleState": "closed"} for name, text in sources.items()],
            "pathMap": {"callee": callee_uri, "unused": (root / "unused.m").as_uri()},
        },
        stdio_harness=harness,
        server_package_json=package,
    )

    try:
        ls.start()

        # check the grouped wire result, including the target without a declaration site
        result = ls.server.send_request(
            "matlab/referencesWithStatus",
            {
                "target": {
                    "kind": "name",
                    "source": {
                        "uri": callee_uri,
                        "lifecycleState": "closed",
                        "rawByteSha256": hashlib.sha256(sources["callee.m"].encode("utf-8")).hexdigest(),
                    },
                    "selector": {"kind": "namePath", "segments": [{"name": "callee"}], "matchMode": "exact"},
                },
                "includeDeclaration": False,
                "includeImports": False,
            },
        )
        assert result["outcome"] == "analyzed"
        assert result["limitations"] == []
        compact = ls.get_server_capabilities()["experimental"].get("matlabReferenceRuns") is True
        records, ranges = ("runs", "spans") if compact else ("sites", "span")
        for group in result["files"]:
            assert set(group) == {"revision", "entities", records}
            entity_ids = {entity["id"] for entity in group["entities"]}
            for record in group[records]:
                assert set(record) == {ranges, "role", "ownerId"}
                assert record["ownerId"] in entity_ids
                assert record["role"] == "identifier"
        if compact:
            (caller_run,) = result["files"][1]["runs"]
            assert caller_run["spans"] == [coord for line in range(1, len(calls) + 1) for coord in (line, 8, line, 14)]
        else:
            assert [site["span"] for site in result["files"][1]["sites"]] == [
                {"start": {"line": line, "character": 8}, "end": {"line": line, "character": 14}} for line in range(1, len(calls) + 1)
            ]
        assert result["failedFiles"] == []
        assert result["skippedFiles"] == []
        assert result["unresolvedCandidates"] == []
        assert [(PathUtils.uri_to_path(f["revision"]["uri"]), len(f[records])) for f in result["files"]] == [
            (str(root / "callee.m"), 0),
            (str(root / "caller.m"), 1 if compact else len(calls)),
            (str(root / "run_demo.m"), 2),
        ]

        # verify order and snippet alignment after projection into the user-facing collection
        api = _make_navigation_api(ls)
        all_refs = api.find_referencing_symbols("callee", "callee.m")
        assert all_refs.result.coverage.status == "complete"
        expected = [
            *(("caller.m", "caller", line) for line in range(1, len(calls) + 1)),
            ("run_demo.m", "run_demo", 0),
            ("run_demo.m", "Analysis Section", 2),
        ]
        assert [(ref.get_relative_path(), ref.symbol.name, ref.line) for ref in all_refs.references] == expected
        assert all_refs.contents_around_references_ == [
            MatchedConsecutiveLines.from_file_contents(
                sources[path], line, context_lines_before=1, context_lines_after=1
            ).to_display_string()
            for path, _, line in expected
        ]

        sections = api.find_referencing_symbols("callee", "callee.m", include_kinds=[SymbolKind.Module])
        assert [r.symbol.name for r in sections.references] == ["Analysis Section"]
        assert sections.contents_around_references_ == all_refs.contents_around_references_[-1:]

        # keep the selected declaration even when no calls refer to it
        nav = ls.get_authoritative_navigation()
        snapshot, _ = nav.capture_source_view("unused.m")
        unused = nav.resolve_references(
            BoundPositionTarget(source=snapshot, position=NavigationPosition(line=0, character=13)),
            include_declaration=False,
        )
        assert unused.target is not None and unused.target.name == "unused"
        assert unused.coverage.status == "complete"
        assert unused.occurrences == ()

        # reject positions inside the comment and the indentation before the assignment
        for position in (NavigationPosition(line=1, character=8), NavigationPosition(line=2, character=2)):
            with pytest.raises(ValueError) as not_found:
                nav.resolve_references(BoundPositionTarget(source=snapshot, position=position))
            assert isinstance(not_found.value.__cause__, SolidLSPException)
            error = not_found.value.__cause__.cause
            assert isinstance(error, LSPError)
            assert error.code == LSPErrorCodes.RequestFailed
            assert error.data["reason"] == "target_not_found"
    finally:
        ls.stop()

    # one direct request, two facade calls and three position lookups
    stats = json.loads(stats_path.read_text(encoding="utf-8"))
    assert stats["rpcCounts"] == {"matlab/referencesWithStatus": 6}


def test_runtime_matlab_reference_diagnostics_share_document_reports(tmp_path: pathlib.Path) -> None:
    """Share each current document report across the target and all visible reference owners."""
    _, harness, package = _resolve_server_repo_and_harness()
    root = tmp_path / "repo"
    root.mkdir()
    sources = {
        "callee.m": "function y = callee(x)\n    y = x + 1;\nend\n",
        "callers.m": ("function y = callers(x)\n    y = callee(x);\nend\nfunction y = secondCaller(x)\n    y = callee(x);\nend\n"),
        "main.m": "top_val = callee(1);\n%% Analysis Section\nsec_val = callee(2);\n",
    }
    for name, text in sources.items():
        (root / name).write_bytes(text.encode("utf-8"))

    def diagnostic(line: int, message: str, code: str = "TEST") -> dict[str, Any]:
        return {
            "range": {"start": {"line": line, "character": 4}, "end": {"line": line, "character": 10}},
            "severity": 2,
            "code": code,
            "message": message,
        }

    target_report = [diagnostic(1, "target finding")]
    changed_target_report = [*target_report, diagnostic(1, "changed target finding")]
    files = [
        {
            "uri": (root / "callee.m").as_uri(),
            "source": sources["callee.m"],
            "lifecycleState": "closed",
            "diagnosticReports": [target_report, target_report, changed_target_report],
        },
        {
            "uri": (root / "callers.m").as_uri(),
            "source": sources["callers.m"],
            "lifecycleState": "closed",
            "diagnostics": [diagnostic(1, "first caller finding"), diagnostic(4, "second caller finding")],
        },
        {
            "uri": (root / "main.m").as_uri(),
            "source": sources["main.m"],
            "lifecycleState": "closed",
            "diagnostics": [diagnostic(2, "section finding", "NBRAK2")],
        },
    ]
    ls, stats_path = _launch_paired_navigation_server(
        tmp_path,
        repo_root=root,
        fixture_payload={
            "workspaceRootUri": root.as_uri(),
            "indexWorkspace": True,
            "files": files,
            "pathMap": {"callee": (root / "callee.m").as_uri()},
        },
        stdio_harness=harness,
        server_package_json=package,
    )

    expected = [
        ("callee", ["target finding"]),
        ("callers", ["first caller finding"]),
        ("secondCaller", ["second caller finding"]),
        ("main", ["section finding"]),
        ("Analysis Section", ["section finding"]),
    ]

    def summarize(result: dict[Any, list[Any]]) -> list[tuple[str, list[str]]]:
        return [(symbol.name, [item["message"] for item in diagnostics]) for symbol, diagnostics in result.items()]

    try:
        ls.start()
        retriever = _make_retriever_for_ls(ls)
        by_name = retriever.get_symbol_diagnostics(
            "callee",
            reference_file="callee.m",
            check_symbol_references=True,
            min_severity=2,
        )
        by_position = retriever.get_symbol_diagnostics_by_location(
            LanguageServerSymbolLocation("callee.m", 0, 13),
            check_symbol_references=True,
            min_severity=2,
        )
        assert summarize(by_name) == expected
        assert summarize(by_position) == expected
        for symbol in by_name:
            if symbol.name in {"main", "Analysis Section"}:
                assert [item["code"] for item in by_name[symbol]] == ["NBRAK2"]

        changed = retriever.get_symbol_diagnostics(
            "callee",
            reference_file="callee.m",
            check_symbol_references=True,
            min_severity=2,
        )
        target_diagnostics = next(diagnostics for symbol, diagnostics in changed.items() if symbol.name == "callee")
        assert [item["message"] for item in target_diagnostics] == ["target finding", "changed target finding"]
    finally:
        ls.stop()

    stats = json.loads(stats_path.read_text(encoding="utf-8"))
    operation_paths = [str(root / name) for name in ("callee.m", "callers.m", "main.m")]
    assert [PathUtils.uri_to_path(uri) for uri in stats["diagnosticPullUris"]] == operation_paths * 3
    assert stats["rpcCounts"] == {"matlab/referencesWithStatus": 3, "textDocument/diagnostic": 9}
    assert stats["totalCustomRpcCount"] == 3


def test_runtime_matlab_referencing_symbols_contract(tmp_path: pathlib.Path) -> None:
    """
    Paired referencing-symbols contract over real framed stdio:
    - Named selection executes inside the single matlab/referencesWithStatus RPC (zero querySymbols/documentSymbol preflights)
    - Structured exact/suffix tiebreak, target_not_found, target_ambiguous, and target_incomplete outcomes
    - Selected-target admission refusal raises ValueError (never target_not_found or targetless partial)
    - Target/owner closure, function/section/file owners, recursive self-call with body, and import provenance filtering
    - A confirmed site with an unresolved physical owner retains its source snapshot and makes the result partial
    - Kind filtering removing all visible references preserves partial status and diagnostic metadata
    - Former unbound textDocument/position/context request shape is rejected with InvalidParams
    """
    server_repo, stdio_harness, server_package_json = _resolve_server_repo_and_harness()
    fixtures = MatlabContractFixture.NAVIGATION.load(server_repo)["fixtures"]

    scenario_dir = tmp_path / "references_contract"
    repo_root = scenario_dir / "repo"
    repo_root.mkdir(parents=True)

    basic = fixtures["basic_function"]
    rec_imp = fixtures["recursive_and_imports"]

    callee_file = repo_root / basic["callee"]["relativePath"]
    caller_file = repo_root / basic["caller"]["relativePath"]
    script_file = repo_root / "run_demo.m"
    script_src = "top_val = callee(1);\n%% Analysis Section\nsec_val = callee(2);\n"
    # File with exact/suffix tiebreak + ambiguous nested functions
    tiebreak_file = repo_root / "tiebreak.m"
    tiebreak_src = (
        "function y = tiebreak(x)\n"
        "    y = inner_a(x) + inner_b(x);\n"
        "    function z = tiebreak(a)\n"
        "        z = a + 1;\n"
        "    end\n"
        "    function z = inner_a(a)\n"
        "        z = dup(a);\n"
        "        function w = dup(v)\n"
        "            w = v;\n"
        "        end\n"
        "    end\n"
        "    function z = inner_b(a)\n"
        "        z = dup(a);\n"
        "        function w = dup(v)\n"
        "            w = v;\n"
        "        end\n"
        "    end\n"
        "end\n"
    )

    def _fn_info(
        name: str, name_range: list[int], fn_range: list[int], is_public: bool, nested: list[dict[str, Any]] | None = None
    ) -> dict[str, Any]:
        return {
            "declarationNameId": {"name": name, "range": name_range},
            "range": fn_range,
            "isPublic": is_public,
            "isPrototype": False,
            "isConstructor": False,
            "isStaticMethod": False,
            "variableDefinitions": [],
            "variableReferences": [],
            "functionOrUnboundReferences": [],
            "globals": [],
            "nestedScopes": nested or [],
            "inputArgs": [],
            "outputArgs": [],
            "argumentsBlocks": [],
        }

    tiebreak_code_info = {
        "package": "",
        "sections": [],
        "classReferences": [],
        "conditionalBlocks": [],
        "hasClassInfo": False,
        "globalScope": {
            "variableDefinitions": [],
            "variableReferences": [],
            "functionOrUnboundReferences": [],
            "globals": [],
            "functionScopes": [
                _fn_info(
                    "tiebreak",
                    [0, 13, 0, 21],
                    [0, 0, 17, 3],
                    True,
                    nested=[
                        _fn_info("tiebreak", [2, 17, 2, 25], [2, 4, 4, 7], False),
                        _fn_info(
                            "inner_a",
                            [5, 17, 5, 24],
                            [5, 4, 10, 7],
                            False,
                            nested=[_fn_info("dup", [7, 21, 7, 24], [7, 8, 9, 11], False)],
                        ),
                        _fn_info(
                            "inner_b",
                            [11, 17, 11, 24],
                            [11, 4, 16, 7],
                            False,
                            nested=[_fn_info("dup", [13, 21, 13, 24], [13, 8, 15, 11], False)],
                        ),
                    ],
                )
            ],
        },
    }
    tiebreak_caller_file = repo_root / "call_tiebreak.m"
    tiebreak_caller_src = "function y = call_tiebreak()\n    y = tiebreak(5);\nend\n"

    # Broken file to test target_incomplete
    broken_file = repo_root / "broken.m"
    broken_src = "function broken(\n"

    # Recursive + package import files
    pkg_dir = repo_root / "+pkg"
    pkg_dir.mkdir(parents=True)
    rec_file = repo_root / rec_imp["pkgTarget"]["relativePath"]
    imp_file = repo_root / rec_imp["usesPkg"]["relativePath"]

    # Ignored directory file to test selected-target admission refusal
    ignored_dir = repo_root / "ignored_dir"
    ignored_dir.mkdir(parents=True)
    ignored_target = ignored_dir / "secret_fn.m"
    ignored_src = "function secret_fn()\nend\n"

    # File with overlapping section ranges in CodeInfo to force a genuine unresolved physical owner
    bad_owner_file = repo_root / "straddle_owner.m"
    bad_owner_src = "%% Sec A\ny = callee(9);\n"
    bad_owner_code_info = {
        "package": "",
        "sections": [
            {"name": "Sec A", "range": [0, 0, 1, 14], "isExplicit": True},
            {"name": "Sec B", "range": [0, 0, 1, 14], "isExplicit": True},
        ],
        "classReferences": [],
        "conditionalBlocks": [],
        "hasClassInfo": False,
        "globalScope": {
            "variableDefinitions": [],
            "variableReferences": [],
            "functionOrUnboundReferences": [
                {"name": "callee", "range": [1, 4, 1, 10], "components": [{"name": "callee", "range": [1, 4, 1, 10]}]}
            ],
            "globals": [],
            "functionScopes": [],
        },
    }

    callee_file.write_bytes(basic["callee"]["source"].encode("utf-8"))
    caller_file.write_bytes(basic["caller"]["source"].encode("utf-8"))
    script_file.write_bytes(script_src.encode("utf-8"))
    tiebreak_file.write_bytes(tiebreak_src.encode("utf-8"))
    tiebreak_caller_file.write_bytes(tiebreak_caller_src.encode("utf-8"))
    broken_file.write_bytes(broken_src.encode("utf-8"))
    rec_file.write_bytes(rec_imp["pkgTarget"]["source"].encode("utf-8"))
    imp_file.write_bytes(rec_imp["usesPkg"]["source"].encode("utf-8"))
    ignored_target.write_bytes(ignored_src.encode("utf-8"))
    bad_owner_file.write_bytes(bad_owner_src.encode("utf-8"))
    # Explicit MATLAB index record with both the import keyword and the dotted pkg.target reference
    uses_pkg_code_info = {
        "package": "",
        "sections": [],
        "classReferences": [],
        "conditionalBlocks": [],
        "hasClassInfo": False,
        "globalScope": {
            "variableDefinitions": [],
            "variableReferences": [],
            "functionOrUnboundReferences": [],
            "globals": [],
            "functionScopes": [
                {
                    "declarationNameId": {"name": "uses_pkg", "range": [0, 13, 0, 21]},
                    "range": [0, 0, 3, 3],
                    "isPublic": True,
                    "isPrototype": False,
                    "isConstructor": False,
                    "isStaticMethod": False,
                    "variableDefinitions": [],
                    "variableReferences": [],
                    "functionOrUnboundReferences": [
                        _make_raw_ident(1, 4, "import"),
                        _make_raw_ident(1, 11, "pkg.target"),
                        _make_raw_ident(2, 8, "target"),
                    ],
                    "globals": [],
                    "nestedScopes": [],
                    "inputArgs": [],
                    "outputArgs": ["y"],
                    "argumentsBlocks": [],
                }
            ],
        },
    }

    fixture_payload = {
        "workspaceRootUri": repo_root.as_uri(),
        "indexWorkspace": True,
        "files": [
            {"uri": callee_file.as_uri(), "source": basic["callee"]["source"], "lifecycleState": "closed"},
            {"uri": caller_file.as_uri(), "source": basic["caller"]["source"], "lifecycleState": "closed"},
            {"uri": script_file.as_uri(), "source": script_src, "lifecycleState": "closed"},
            {"uri": tiebreak_file.as_uri(), "source": tiebreak_src, "codeInfo": tiebreak_code_info, "lifecycleState": "closed"},
            {"uri": tiebreak_caller_file.as_uri(), "source": tiebreak_caller_src, "lifecycleState": "closed"},
            {"uri": broken_file.as_uri(), "source": broken_src, "lifecycleState": "closed", "markFailed": "Parse error in broken.m"},
            {"uri": rec_file.as_uri(), "source": rec_imp["pkgTarget"]["source"], "pkg": "pkg", "lifecycleState": "closed"},
            {
                "uri": imp_file.as_uri(),
                "source": rec_imp["usesPkg"]["source"],
                "codeInfo": uses_pkg_code_info,
                "lifecycleState": "closed",
            },
            {"uri": ignored_target.as_uri(), "source": ignored_src, "lifecycleState": "closed"},
            {
                "uri": bad_owner_file.as_uri(),
                "source": bad_owner_src,
                "codeInfo": bad_owner_code_info,
                "lifecycleState": "closed",
            },
        ],
        "pathMap": {
            "callee": callee_file.as_uri(),
            "tiebreak": tiebreak_file.as_uri(),
            "pkg.target": rec_file.as_uri(),
            "secret_fn": ignored_target.as_uri(),
        },
    }

    ls, stats_path = _launch_paired_navigation_server(
        scenario_dir,
        repo_root=repo_root,
        fixture_payload=fixture_payload,
        stdio_harness=stdio_harness,
        server_package_json=server_package_json,
        ignored_paths=["ignored_dir"],
    )

    try:
        ls.start()
        retriever = _make_retriever_for_ls(ls)
        nav = ls.get_authoritative_navigation()

        # 1. Named reference lookup via Serena retriever: 1 referencesWithStatus RPC, 0 querySymbols/documentSymbol preflights
        refs_res = retriever.find_referencing_symbols_with_status("callee", "callee.m", include_body=True)
        assert refs_res.coverage.status == "partial"
        assert refs_res.coverage.symbol_scope == "workspace"
        owner_summary = {(r.symbol.name, r.symbol.symbol_kind, r.line) for r in refs_res.references}
        assert ("caller", SymbolKind.Function, 1) in owner_summary
        assert ("Analysis Section", SymbolKind.Module, 2) in owner_summary
        assert ("run_demo", SymbolKind.File, 0) in owner_summary

        # retain the confirmed site and its disk revision when its enclosing section is ambiguous
        assert all(r.get_relative_path() != "straddle_owner.m" for r in refs_res.references)
        (site,) = refs_res.coverage.unresolved_owners
        assert (site.relative_path, site.range.start.line, site.range.start.character) == ("straddle_owner.m", 1, 4)
        assert site.unresolved_owner_issue == "ambiguous_section"
        assert site.unresolved_owner_reason
        assert site.source_snapshot.evidence == DiskSourceEvidence(raw_byte_sha256=hashlib.sha256(bad_owner_file.read_bytes()).hexdigest())
        assert refs_res.coverage.unresolved_candidates == ()

        # check the admitted source snapshot and verified body for each resolved owner
        for ref in refs_res.references:
            assert ref.source_snapshot is not None
            assert isinstance(ref.source_snapshot.evidence, DiskSourceEvidence)
            assert ref.symbol.symbol_root.get("body") is not None

        # retain coverage when the kind filter removes all visible references
        api = _make_navigation_api(ls)
        filtered = api.find_referencing_symbols("callee", "callee.m", include_kinds=[SymbolKind.Class])
        filtered_res = filtered.result
        assert filtered.completeness_warning is not None
        assert "unresolved_owners=1" in filtered.completeness_warning
        assert "unresolved_candidates=" not in filtered.completeness_warning
        assert not filtered_res.references
        assert "unresolved_owners" in filtered_res.coverage.coverage_causes
        assert filtered_res.coverage == refs_res.coverage

        # report the same confirmed site when diagnostics require complete references
        with pytest.raises(ValueError, match="unresolved_owners=1") as refusal:
            api.get_diagnostics_for_symbol("callee", reference_file="callee.m", check_symbol_references=True)
        assert "unresolved_candidates=" not in str(refusal.value)

        # 3. Structured exact/suffix tiebreak: suffix "tiebreak" matches outer + nested, exact tiebreak picks outer uniquely
        tb_res = retriever.find_referencing_symbols_with_status("tiebreak", "tiebreak.m", include_body=False)
        assert tb_res.coverage.status in {"partial", "complete"}
        assert any(r.symbol.name == "call_tiebreak" and r.line == 1 for r in tb_res.references)

        # 4. Target selection errors: target_not_found, target_ambiguous, target_incomplete
        with pytest.raises(ValueError) as not_found_exc:
            retriever.find_referencing_symbols_with_status("no_such_sym", "callee.m")
        assert isinstance(not_found_exc.value.__cause__, SolidLSPException)
        assert isinstance(not_found_exc.value.__cause__.cause, LSPError)
        assert not_found_exc.value.__cause__.cause.code == LSPErrorCodes.RequestFailed
        assert not_found_exc.value.__cause__.cause.data["reason"] == "target_not_found"

        with pytest.raises(ValueError, match="dup") as ambig_exc:
            retriever.find_referencing_symbols_with_status("dup", "tiebreak.m")
        assert isinstance(ambig_exc.value.__cause__, SolidLSPException)
        assert isinstance(ambig_exc.value.__cause__.cause, LSPError)
        assert ambig_exc.value.__cause__.cause.data["reason"] == "target_ambiguous"

        with pytest.raises(ValueError) as inc_exc:
            retriever.find_referencing_symbols_with_status("broken", "broken.m")
        assert isinstance(inc_exc.value.__cause__, SolidLSPException)
        assert isinstance(inc_exc.value.__cause__.cause, LSPError)
        assert inc_exc.value.__cause__.cause.data["reason"] == "target_incomplete"

        # 5. Selected-target admission refusal (ignored_dir/secret_fn.m) raises ValueError, never empty/not_found
        with pytest.raises(ValueError, match="ignored"):
            retriever.find_referencing_symbols_with_status("secret_fn", "ignored_dir/secret_fn.m")

        # 6. Unified reference roles across all four declaration/import flag combinations:
        #    each physical range appears once with its classified role and physical owner
        expected_rec_sites: dict[tuple[bool, bool], list[tuple[str, tuple[int, int, int, int], str, str]]] = {
            (False, False): [
                ("+pkg/target.m", (2, 12, 2, 18), "identifier", "target"),
                ("uses_pkg.m", (2, 8, 2, 14), "identifier", "uses_pkg"),
            ],
            (False, True): [
                ("+pkg/target.m", (2, 12, 2, 18), "identifier", "target"),
                ("uses_pkg.m", (1, 15, 1, 21), "import", "uses_pkg"),
                ("uses_pkg.m", (2, 8, 2, 14), "identifier", "uses_pkg"),
            ],
            (True, False): [
                ("+pkg/target.m", (0, 13, 0, 19), "declaration", "target"),
                ("+pkg/target.m", (2, 12, 2, 18), "identifier", "target"),
                ("uses_pkg.m", (2, 8, 2, 14), "identifier", "uses_pkg"),
            ],
            (True, True): [
                ("+pkg/target.m", (0, 13, 0, 19), "declaration", "target"),
                ("+pkg/target.m", (2, 12, 2, 18), "identifier", "target"),
                ("uses_pkg.m", (1, 15, 1, 21), "import", "uses_pkg"),
                ("uses_pkg.m", (2, 8, 2, 14), "identifier", "uses_pkg"),
            ],
        }
        rec_target = nav.bind_name_target("+pkg/target.m", "target")
        for (include_declaration, include_imports), expected_sites in expected_rec_sites.items():
            rec_res = nav.resolve_references(
                rec_target,
                include_declaration=include_declaration,
                include_imports=include_imports,
                include_body=True,
            )
            assert rec_res.coverage.status == "partial"
            assert rec_res.coverage.failed_files == ("broken.m",)
            assert rec_res.coverage.unresolved_owners == ()
            assert rec_res.coverage.unresolved_candidates == ()
            assert [
                (
                    occ.relative_path.replace("\\", "/"),
                    (occ.range.start.line, occ.range.start.character, occ.range.end.line, occ.range.end.character),
                    occ.role,
                    occ.owner.name if occ.owner is not None else None,
                )
                for occ in rec_res.occurrences
            ] == expected_sites
            for occ in rec_res.occurrences:
                assert not hasattr(occ, "source_kind")
                assert not hasattr(occ, "is_declaration")
                if occ.range.start.line == 2 and occ.relative_path.replace("\\", "/") == "+pkg/target.m":
                    assert occ.owner is not None and occ.owner.body is not None

        # 7. Legacy unbound request shape on matlab/referencesWithStatus is rejected with InvalidParams
        with pytest.raises(SolidLSPException) as legacy_exc:
            ls.server.send_request(
                "matlab/referencesWithStatus",
                {
                    "textDocument": {"uri": callee_file.as_uri()},
                    "position": {"line": 0, "character": 13},
                    "context": {"includeDeclaration": False},
                },
            )
        assert isinstance(legacy_exc.value.cause, LSPError)
        assert legacy_exc.value.cause.code == ErrorCodes.InvalidParams
    finally:
        ls.stop()

    assert not ls.server.is_running()
    stats = json.loads(stats_path.read_text(encoding="utf-8"))
    # Zero preflight catalog or documentSymbol calls; all lookups went directly through matlab/referencesWithStatus
    assert stats["rpcCounts"].get("matlab/querySymbols", 0) == 0
    assert stats["rpcCounts"].get("textDocument/documentSymbol", 0) == 0
    # 8 requests from the original scenarios + 4 flag combinations for recursive_and_imports
    assert stats["rpcCounts"]["matlab/referencesWithStatus"] == 12

    # Excluding uses_pkg.m by project rules drops 1 site without imports and 2 sites with imports,
    # keeping both entry points partial while retaining the recursive call.
    ignored_ls, _ = _launch_paired_navigation_server(
        tmp_path / "references_contract_ignored_uses_pkg",
        repo_root=repo_root,
        fixture_payload=fixture_payload,
        stdio_harness=stdio_harness,
        server_package_json=server_package_json,
        ignored_paths=["ignored_dir", "uses_pkg.m"],
    )
    try:
        ignored_ls.start()
        refs = _make_navigation_api(ignored_ls).find_referencing_symbols("target", "+pkg/target.m")
        assert refs.result.coverage.status == "partial"
        assert [drop.reason for drop in refs.result.coverage.dropped_locations] == ["ignored_path"]
        assert [((r.get_relative_path() or "").replace("\\", "/"), r.symbol.name, r.line, r.character) for r in refs.references] == [
            ("+pkg/target.m", "target", 2, 12)
        ]

        locs = ignored_ls.request_references_with_status("+pkg/target.m", 0, 15)
        assert locs.coverage.status == "partial"
        assert [drop.reason for drop in locs.coverage.dropped_locations] == ["ignored_path", "ignored_path"]
        assert [
            (PathUtils.uri_to_path(loc["uri"]).replace("\\", "/"), loc["range"]["start"]["line"], loc["range"]["start"]["character"])
            for loc in locs.locations
        ] == [(str(rec_file).replace("\\", "/"), 2, 12)]
    finally:
        ignored_ls.stop()


def test_runtime_matlab_navigation_input_revision(tmp_path: pathlib.Path) -> None:
    """
    Paired input-revision contract over real framed stdio:
    - Disk byte mutation replacing `alpha` with `beta_` at the exact same coordinate fails with ContentModified (never returns beta_)
    - Open version mismatch, same-version text digest mismatch, and open-vs-closed lifecycle mismatch fail with ContentModified
    - In-flight bound-input disk change during resolution fails terminally with ContentModified (0 retries, 1 wire RPC)
    - Stale post-response disk mutation causes SymbolSourceVerifier to fail closed with StaleSymbolSourceError
    """
    server_repo, stdio_harness, server_package_json = _resolve_server_repo_and_harness()
    fixtures = MatlabContractFixture.NAVIGATION.load(server_repo)["fixtures"]
    stale_fix = fixtures["stale_replacement"]

    scenario_dir = tmp_path / "input_revision"
    repo_root = scenario_dir / "repo"
    repo_root.mkdir(parents=True)

    caller_rel = stale_fix["callerBefore"]["relativePath"]
    caller_file = repo_root / caller_rel
    alpha_file = repo_root / stale_fix["alpha"]["relativePath"]
    beta_file = repo_root / stale_fix["beta_"]["relativePath"]
    inflight_file = repo_root / "inflight_caller.m"

    alpha_src = stale_fix["alpha"]["source"]
    beta_src = stale_fix["beta_"]["source"]
    inflight_v1 = "function y = inflight_caller(x)\n    y = alpha(x);\nend\n"
    inflight_v2 = "function y = inflight_caller(x)\n    y = beta_(x);\nend\n"

    caller_file.write_bytes(stale_fix["callerBefore"]["source"].encode("utf-8"))
    alpha_file.write_bytes(alpha_src.encode("utf-8"))
    beta_file.write_bytes(beta_src.encode("utf-8"))
    inflight_file.write_bytes(inflight_v1.encode("utf-8"))

    fixture_payload = {
        "workspaceRootUri": repo_root.as_uri(),
        "indexWorkspace": True,
        "files": [
            {"uri": caller_file.as_uri(), "source": stale_fix["callerBefore"]["source"], "lifecycleState": "closed"},
            {"uri": alpha_file.as_uri(), "source": alpha_src, "lifecycleState": "closed"},
            {"uri": beta_file.as_uri(), "source": beta_src, "lifecycleState": "closed"},
            {"uri": inflight_file.as_uri(), "source": inflight_v1, "lifecycleState": "closed"},
        ],
        "pathMap": {
            "alpha": alpha_file.as_uri(),
            "beta_": beta_file.as_uri(),
        },
        "mutations": [
            # On the 2nd resolvePath call (triggered by inflight_caller.m), mutate inflight_caller.m on disk mid-request!
            {
                "trigger": "resolvePath",
                "onCall": 2,
                "kind": "bound_input_disk",
                "uri": inflight_file.as_uri(),
                "source": inflight_v2,
            }
        ],
    }

    ls, stats_path = _launch_paired_navigation_server(
        scenario_dir,
        repo_root=repo_root,
        fixture_payload=fixture_payload,
        stdio_harness=stdio_harness,
        server_package_json=server_package_json,
    )

    try:
        ls.start()
        nav = ls.get_authoritative_navigation()

        # 1. Baseline closed bound lookup succeeds (resolvePath call #1)
        snap_before, _ = nav.capture_source_view(caller_rel)
        ok_res = nav.resolve_definition(
            BoundPositionTarget(source=snap_before, position=NavigationPosition(line=1, character=10)),
            include_body=True,
        )
        assert ok_res.status == "resolved"
        assert ok_res.primary_declaration is not None
        assert ok_res.primary_declaration.name == "alpha"
        alpha_snapshot = ok_res.primary_declaration.source_snapshot

        # 2. Disk byte change replacing `alpha` with `beta_` at the exact same coordinate [1, 10]:
        #    reusing `snap_before` MUST fail with ContentModified and NEVER resolve `beta_`!
        caller_file.write_bytes(stale_fix["callerAfter"]["source"].encode("utf-8"))
        with pytest.raises(SolidLSPException) as stale_disk_exc:
            nav.resolve_definition(
                BoundPositionTarget(source=snap_before, position=NavigationPosition(line=1, character=10)),
                include_body=False,
            )
        assert isinstance(stale_disk_exc.value.cause, LSPError)
        assert stale_disk_exc.value.cause.code == LSPErrorCodes.ContentModified

        # 3. Lifecycle mismatch: closed snapshot while file is now open -> ContentModified
        with ls.open_file(caller_rel) as open_buf:
            snap_after_open, _ = nav.capture_source_view(caller_rel)
            assert isinstance(snap_after_open.evidence, OpenSourceEvidence)

            # Closed evidence while document is open -> ContentModified
            with pytest.raises(SolidLSPException) as lc_exc:
                nav.resolve_definition(
                    BoundPositionTarget(source=snap_before, position=NavigationPosition(line=1, character=10)),
                    include_body=False,
                )
            assert isinstance(lc_exc.value.cause, LSPError)
            assert lc_exc.value.cause.code == LSPErrorCodes.ContentModified

            # Open version mismatch -> ContentModified
            bad_ver_snap = snap_after_open.__class__(
                uri=snap_after_open.uri,
                absolute_path=snap_after_open.absolute_path,
                relative_path=snap_after_open.relative_path,
                evidence=OpenSourceEvidence(
                    open_version=open_buf.version + 99,
                    text_utf8_sha256=snap_after_open.evidence.text_utf8_sha256,
                ),
            )
            with pytest.raises(SolidLSPException) as ver_exc:
                nav.resolve_definition(
                    BoundPositionTarget(source=bad_ver_snap, position=NavigationPosition(line=1, character=10)),
                    include_body=False,
                )
            assert isinstance(ver_exc.value.cause, LSPError)
            assert ver_exc.value.cause.code == LSPErrorCodes.ContentModified

            # Same-version text digest mismatch -> ContentModified
            bad_hash_snap = snap_after_open.__class__(
                uri=snap_after_open.uri,
                absolute_path=snap_after_open.absolute_path,
                relative_path=snap_after_open.relative_path,
                evidence=OpenSourceEvidence(
                    open_version=open_buf.version,
                    text_utf8_sha256="0" * 64,
                ),
            )
            with pytest.raises(SolidLSPException) as hash_exc:
                nav.resolve_definition(
                    BoundPositionTarget(source=bad_hash_snap, position=NavigationPosition(line=1, character=10)),
                    include_body=False,
                )
            assert isinstance(hash_exc.value.cause, LSPError)
            assert hash_exc.value.cause.code == LSPErrorCodes.ContentModified

        # Open evidence after document closed -> ContentModified
        with pytest.raises(SolidLSPException) as closed_exc:
            nav.resolve_definition(
                BoundPositionTarget(source=snap_after_open, position=NavigationPosition(line=1, character=10)),
                include_body=False,
            )
        assert isinstance(closed_exc.value.cause, LSPError)
        assert closed_exc.value.cause.code == LSPErrorCodes.ContentModified

        # 4. In-flight bound-input disk mutation during resolvePath call #2 -> terminal ContentModified with 0 retries!
        snap_inflight, _ = nav.capture_source_view("inflight_caller.m")
        with pytest.raises(SolidLSPException) as inflight_exc:
            nav.resolve_definition(
                BoundPositionTarget(source=snap_inflight, position=NavigationPosition(line=1, character=10)),
                include_body=False,
            )
        assert isinstance(inflight_exc.value.cause, LSPError)
        assert inflight_exc.value.cause.code == LSPErrorCodes.ContentModified

        # 5. Post-response source mutation -> SymbolSourceVerifier fails closed on later verified read
        alpha_file.write_bytes(b"function y = alpha(x)\n    y = x + 999;\nend\n")
        with pytest.raises(StaleSymbolSourceError):
            SymbolSourceVerifier.read_verified_source(alpha_snapshot, open_buffer=None)
    finally:
        ls.stop()

    assert not ls.server.is_running()
    stats = json.loads(stats_path.read_text(encoding="utf-8"))
    # resolvePath ran once for step 1 and ONCE (zero retries!) for step 4's in-flight bound-input change
    assert stats["resolvePathCalls"] == 2
    assert stats["rpcCounts"]["matlab/definitionWithStatus"] == 7


def test_runtime_matlab_navigation_attempt_budget(tmp_path: pathlib.Path) -> None:
    """
    Paired attempt-budget contract over real framed stdio:
    - 1 wire RPC per migrated operation (zero hidden client replay on ContentModified)
    - 1 dependency change during attempt 1 -> discarded and attempt 2 returns fresh range and digest
    - 2 consecutive dependency changes then stability -> terminal ContentModified after 2 server attempts (1 wire RPC)
    - MATLAB established-session disconnect/reconnect change during attempt 1 -> retries and succeeds on attempt 2
    - Non-retryable PathResolver error -> preserves InternalError cause without consuming a consistency retry
    """
    server_repo, stdio_harness, server_package_json = _resolve_server_repo_and_harness()

    # Scenario A: 1 dependency change -> fresh attempt 2 succeeds (1 wire RPC, 2 resolvePath calls)
    sc_a = tmp_path / "budget_retry_ok"
    repo_a = sc_a / "repo"
    repo_a.mkdir(parents=True)
    caller_a = repo_a / "caller.m"
    callee_a = repo_a / "callee.m"
    caller_src = "function y = caller(x)\n    y = callee(x);\nend\n"
    callee_v1 = "function y = callee(x)\n    y = x + 1;\nend\n"
    callee_v2 = "% updated header\nfunction y = callee(x)\n    y = x + 2;\nend\n"
    caller_a.write_bytes(caller_src.encode("utf-8"))
    callee_a.write_bytes(callee_v1.encode("utf-8"))

    ls_a, stats_a_path = _launch_paired_navigation_server(
        sc_a,
        repo_root=repo_a,
        fixture_payload={
            "workspaceRootUri": repo_a.as_uri(),
            "indexWorkspace": True,
            "files": [
                {"uri": caller_a.as_uri(), "source": caller_src, "lifecycleState": "closed"},
                {"uri": callee_a.as_uri(), "source": callee_v1, "lifecycleState": "closed"},
            ],
            "pathMap": {"callee": callee_a.as_uri()},
            "mutations": [
                {"trigger": "resolvePath", "onCall": 1, "kind": "path_epoch"},
                {"trigger": "resolvePath", "onCall": 1, "kind": "disk_file", "uri": callee_a.as_uri(), "source": callee_v2},
            ],
        },
        stdio_harness=stdio_harness,
        server_package_json=server_package_json,
    )
    try:
        ls_a.start()
        nav_a = ls_a.get_authoritative_navigation()
        snap_a, _ = nav_a.capture_source_view("caller.m")
        res_a = nav_a.resolve_definition(
            BoundPositionTarget(source=snap_a, position=NavigationPosition(line=1, character=10)),
            include_body=True,
        )
        assert res_a.status == "resolved"
        assert res_a.primary_declaration is not None
        assert res_a.primary_declaration.selection_range.start.line == 1
        assert res_a.primary_declaration.body is not None
        assert "x + 2" in res_a.primary_declaration.body.get_text()
    finally:
        ls_a.stop()
    stats_a = json.loads(stats_a_path.read_text(encoding="utf-8"))
    assert stats_a["rpcCounts"]["matlab/definitionWithStatus"] == 1
    assert stats_a["resolvePathCalls"] == 2

    # Scenario B: 2 consecutive changes then stability -> terminal ContentModified, 1 wire RPC (NO client replay!), 2 server attempts
    sc_b = tmp_path / "budget_two_changes"
    repo_b = sc_b / "repo"
    repo_b.mkdir(parents=True)
    caller_b = repo_b / "caller.m"
    callee_b = repo_b / "callee.m"
    caller_b.write_bytes(caller_src.encode("utf-8"))
    callee_b.write_bytes(callee_v1.encode("utf-8"))

    ls_b, stats_b_path = _launch_paired_navigation_server(
        sc_b,
        repo_root=repo_b,
        fixture_payload={
            "workspaceRootUri": repo_b.as_uri(),
            "indexWorkspace": True,
            "files": [
                {"uri": caller_b.as_uri(), "source": caller_src, "lifecycleState": "closed"},
                {"uri": callee_b.as_uri(), "source": callee_v1, "lifecycleState": "closed"},
            ],
            "pathMap": {"callee": callee_b.as_uri()},
            "mutations": [
                {"trigger": "resolvePath", "onCall": 1, "kind": "path_epoch"},
                {"trigger": "resolvePath", "onCall": 2, "kind": "path_epoch"},
            ],
        },
        stdio_harness=stdio_harness,
        server_package_json=server_package_json,
    )
    try:
        ls_b.start()
        nav_b = ls_b.get_authoritative_navigation()
        snap_b, _ = nav_b.capture_source_view("caller.m")
        with pytest.raises(SolidLSPException) as cm_exc:
            nav_b.resolve_definition(
                BoundPositionTarget(source=snap_b, position=NavigationPosition(line=1, character=10)),
                include_body=False,
            )
        assert isinstance(cm_exc.value.cause, LSPError)
        assert cm_exc.value.cause.code == LSPErrorCodes.ContentModified
    finally:
        ls_b.stop()
    stats_b = json.loads(stats_b_path.read_text(encoding="utf-8"))
    assert stats_b["rpcCounts"]["matlab/definitionWithStatus"] == 1, "Client must never silently replay ContentModified"
    assert stats_b["resolvePathCalls"] == 2, "Server must stop after exactly 2 consistency attempts"

    # Scenario C: Session disconnect/reconnect change on attempt 1 -> retries and succeeds;
    #             then non-retryable PathResolver error -> immediate InternalError (1 call, 0 retries)
    sc_c = tmp_path / "budget_session_and_nonretryable"
    repo_c = sc_c / "repo"
    repo_c.mkdir(parents=True)
    caller_c = repo_c / "caller.m"
    callee_c = repo_c / "callee.m"
    caller_c.write_bytes(caller_src.encode("utf-8"))
    callee_c.write_bytes(callee_v1.encode("utf-8"))

    ls_c, stats_c_path = _launch_paired_navigation_server(
        sc_c,
        repo_root=repo_c,
        fixture_payload={
            "workspaceRootUri": repo_c.as_uri(),
            "indexWorkspace": True,
            "files": [
                {"uri": caller_c.as_uri(), "source": caller_src, "lifecycleState": "closed"},
                {"uri": callee_c.as_uri(), "source": callee_v1, "lifecycleState": "closed"},
            ],
            "pathMap": {"callee": callee_c.as_uri()},
            "mutations": [
                {"trigger": "resolvePath", "onCall": 1, "kind": "session_change"},
                {"trigger": "resolvePath", "onCall": 3, "kind": "path_error", "message": "MVM eval failed"},
            ],
        },
        stdio_harness=stdio_harness,
        server_package_json=server_package_json,
    )
    try:
        ls_c.start()
        nav_c = ls_c.get_authoritative_navigation()
        snap_c, _ = nav_c.capture_source_view("caller.m")

        # Call #1: session_change invalidates attempt 1 -> attempt 2 (resolvePath #2) succeeds
        res_c = nav_c.resolve_definition(
            BoundPositionTarget(source=snap_c, position=NavigationPosition(line=1, character=10)),
            include_body=False,
        )
        assert res_c.status == "resolved"

        # Call #2: resolvePath #3 returns path_error -> immediate InternalError without retry
        with pytest.raises(SolidLSPException) as err_exc:
            nav_c.resolve_definition(
                BoundPositionTarget(source=snap_c, position=NavigationPosition(line=1, character=10)),
                include_body=False,
            )
        assert isinstance(err_exc.value.cause, LSPError)
        assert err_exc.value.cause.code == ErrorCodes.InternalError
        assert "MVM eval failed" in str(err_exc.value.cause)
    finally:
        ls_c.stop()
    stats_c = json.loads(stats_c_path.read_text(encoding="utf-8"))
    assert stats_c["rpcCounts"]["matlab/definitionWithStatus"] == 2
    assert stats_c["resolvePathCalls"] == 3, "Non-retryable PathResolver error must not consume a consistency retry"


def test_runtime_matlab_implementations_contract(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Paired implementation lookup contract over real framed stdio:
    - Single matlab/resolveImplementations RPC for 1-subclass and multi-subclass hierarchies (0 querySymbols / 0 documentSymbol)
    - Closed files remain closed (zero didOpen)
    - Diamond inheritance, Abstract properties, Access = {?FriendChild}, Sealed class/method, Constructor, @Class prototype -> impl
    - External superclass (CustomTestBase), unresolved external base (FlakyExt preserving subclass URI/name), direct outside-workspace
      open file (CustomExtBase.m), and ignored workspace base (refused with ValueError)
    - Inheritance cycles, excluded implementations and a cross-drive additional workspace folder
    - index_workspace=False returns unsupported with 0 wire RPCs
    - Structured target_not_found / target_ambiguous / target_incomplete errors, InvalidParams on bare request, MethodNotFound on legacy
    - REPL LspApi and MCP FindImplementationsTool output/warning parity
    """
    server_repo, stdio_harness, server_package_json = _resolve_server_repo_and_harness()
    fixtures = MatlabContractFixture.NAVIGATION.load(server_repo)["fixtures"]
    hier = fixtures["implementations_hierarchy"]

    # ------------------------------------------------------------------
    # Scenario A: Complete OOP hierarchy, external targets, admission, REPL/MCP parity
    # ------------------------------------------------------------------
    sc_a = tmp_path / "impl_contract_main"
    repo_a = sc_a / "repo"
    repo_a.mkdir(parents=True)
    outside_dir = sc_a / "outside"
    outside_dir.mkdir(parents=True)

    written: dict[str, pathlib.Path] = {}
    for key in ("base", "left", "right", "diamond", "friendChild", "nonFriendChild", "sealedBase", "protoClass", "protoImpl"):
        entry = hier[key]
        p = repo_a / entry["relativePath"]
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(entry["source"].encode("utf-8"))
        written[key] = p

    simple_base = repo_a / "SimpleBase.m"
    simple_child = repo_a / "SimpleChild.m"
    ignored_child = repo_a / "ignored" / "IgnoredChild.m"
    ignored_base = repo_a / "ignored" / "IgnoredBase.m"
    ignored_sub = repo_a / "IgnoredSub.m"
    ext_sub = repo_a / "ExtSub.m"
    ext_open_base = outside_dir / "CustomExtBase.m"
    ext_child = repo_a / "ExtChild.m"
    ambig_file = repo_a / "Ambig.m"
    broken_file = repo_a / "Broken.m"

    ignored_child.parent.mkdir(parents=True, exist_ok=True)

    simple_base_src = "classdef SimpleBase\n    methods\n        function y = act(obj)\n            y = 0;\n        end\n    end\nend\n"
    simple_child_src = (
        "classdef SimpleChild < SimpleBase\n    methods\n        function y = act(obj)\n            y = 1;\n        end\n    end\nend\n"
    )
    ignored_child_src = (
        "classdef IgnoredChild < SimpleBase\n    methods\n        function y = act(obj)\n            y = 2;\n        end\n    end\nend\n"
    )
    ignored_base_src = "classdef IgnoredBase\nend\n"
    ignored_sub_src = "classdef IgnoredSub < IgnoredBase\nend\n"
    ext_sub_src = "classdef ExtSub < CustomTestBase\nend\n"
    ext_open_base_src = "classdef CustomExtBase\nend\n"
    ext_child_src = "classdef ExtChild < CustomExtBase\nend\n"
    ambig_src = "%% Dup\nx = 1;\n%% Dup\ny = 2;\n"
    broken_src = "classdef Broken\n"

    for p, src in (
        (simple_base, simple_base_src),
        (simple_child, simple_child_src),
        (ignored_child, ignored_child_src),
        (ignored_base, ignored_base_src),
        (ignored_sub, ignored_sub_src),
        (ext_sub, ext_sub_src),
        (ext_open_base, ext_open_base_src),
        (ext_child, ext_child_src),
        (ambig_file, ambig_src),
        (broken_file, broken_src),
    ):
        p.write_bytes(src.encode("utf-8"))

    proto_dir = repo_a / "@ProtoBase"
    fixture_a = {
        "workspaceRootUri": repo_a.as_uri(),
        "indexWorkspace": True,
        "files": [
            {"uri": written["base"].as_uri(), "source": hier["base"]["source"], "lifecycleState": "closed"},
            {"uri": written["left"].as_uri(), "source": hier["left"]["source"], "lifecycleState": "closed"},
            {"uri": written["right"].as_uri(), "source": hier["right"]["source"], "lifecycleState": "closed"},
            {"uri": written["diamond"].as_uri(), "source": hier["diamond"]["source"], "lifecycleState": "closed"},
            {"uri": written["friendChild"].as_uri(), "source": hier["friendChild"]["source"], "lifecycleState": "closed"},
            {"uri": written["nonFriendChild"].as_uri(), "source": hier["nonFriendChild"]["source"], "lifecycleState": "closed"},
            {"uri": written["sealedBase"].as_uri(), "source": hier["sealedBase"]["source"], "lifecycleState": "closed"},
            {
                "uri": written["protoClass"].as_uri(),
                "source": hier["protoClass"]["source"],
                "classDefFolder": proto_dir.as_uri(),
                "lifecycleState": "closed",
            },
            {
                "uri": written["protoImpl"].as_uri(),
                "source": hier["protoImpl"]["source"],
                "classDefFolder": proto_dir.as_uri(),
                "isExternalClassMethod": True,
                "lifecycleState": "closed",
            },
            {"uri": simple_base.as_uri(), "source": simple_base_src, "lifecycleState": "closed"},
            {"uri": simple_child.as_uri(), "source": simple_child_src, "lifecycleState": "closed"},
            {"uri": ignored_child.as_uri(), "source": ignored_child_src, "lifecycleState": "closed"},
            {
                "uri": ignored_base.as_uri(),
                "source": ignored_base_src,
                "lifecycleState": "closed",
                "includeInEligible": False,
            },
            {"uri": ignored_sub.as_uri(), "source": ignored_sub_src, "lifecycleState": "closed"},
            {"uri": ext_sub.as_uri(), "source": ext_sub_src, "lifecycleState": "closed"},
            {
                "uri": ext_open_base.as_uri(),
                "source": ext_open_base_src,
                "lifecycleState": "open",
                "openVersion": 1,
                "includeInEligible": False,
            },
            {"uri": ext_child.as_uri(), "source": ext_child_src, "lifecycleState": "closed"},
            {"uri": ambig_file.as_uri(), "source": ambig_src, "lifecycleState": "closed"},
            {
                "uri": broken_file.as_uri(),
                "source": broken_src,
                "lifecycleState": "closed",
                "markFailed": "Syntax error",
                "includeInEligible": False,
            },
        ],
        "pathMap": {
            "Base": written["base"].as_uri(),
            "Left": written["left"].as_uri(),
            "Right": written["right"].as_uri(),
            "Diamond": written["diamond"].as_uri(),
            "FriendChild": written["friendChild"].as_uri(),
            "NonFriendChild": written["nonFriendChild"].as_uri(),
            "SealedBase": written["sealedBase"].as_uri(),
            "ProtoBase": written["protoClass"].as_uri(),
            "SimpleBase": simple_base.as_uri(),
            "SimpleChild": simple_child.as_uri(),
            "IgnoredBase": ignored_base.as_uri(),
        },
        "externalMetadata": {
            "CustomTestBase": {
                "status": "ok",
                "metadata": {
                    "name": "CustomTestBase",
                    "isAbstract": True,
                    "isSealed": False,
                    "restrictsSubclassing": False,
                    "directSuperclasses": [],
                    "transitiveSuperclasses": [],
                    "abstractMethods": [],
                    "abstractProperties": [],
                    "methods": [],
                    "properties": [],
                },
            },
            "CustomExtBase": {
                "status": "ok",
                "metadata": {
                    "name": "CustomExtBase",
                    "isAbstract": False,
                    "isSealed": False,
                    "restrictsSubclassing": False,
                    "directSuperclasses": [],
                    "transitiveSuperclasses": [],
                    "abstractMethods": [],
                    "abstractProperties": [],
                    "methods": [],
                    "properties": [],
                },
            },
        },
    }

    ls_a, stats_a_path = _launch_paired_navigation_server(
        sc_a,
        repo_root=repo_a,
        fixture_payload=fixture_a,
        stdio_harness=stdio_harness,
        server_package_json=server_package_json,
        ignored_paths=["ignored/**"],
    )

    try:
        ls_a.start()
        nav_a = ls_a.get_authoritative_navigation()
        retriever_a = _make_retriever_for_ls(ls_a)

        # 1. Diamond Abstract method (many subclasses) -> single RPC, closed files stay closed, verified bodies
        run_res = retriever_a.find_implementing_symbols_with_status("Base/run", "Base.m", include_body=True)
        assert run_res.coverage.status == "complete"
        assert sorted(s.relative_path for s in run_res.symbols) == ["Diamond.m", "Left.m", "Right.m"]
        assert all(isinstance(s.source_snapshot, SymbolSourceSnapshot) for s in run_res.symbols)
        assert all(s.body is not None and "function y = run" in s.body for s in run_res.symbols)
        assert not ls_a.open_file_buffers

        # 2. Abstract property Base/Mode
        prop_res = retriever_a.find_implementing_symbols_with_status("Base/Mode", "Base.m")
        assert prop_res.coverage.status == "complete"
        assert sorted(s.relative_path for s in prop_res.symbols) == ["Diamond.m", "FriendChild.m", "Left.m", "Right.m"]
        assert all(s.symbol_kind == SymbolKind.Property for s in prop_res.symbols)

        # 3. Access = {?FriendChild} excludes NonFriendChild
        helper_res = retriever_a.find_implementing_symbols_with_status("Base/helper", "Base.m")
        assert helper_res.coverage.status == "complete"
        assert [s.relative_path for s in helper_res.symbols] == ["FriendChild.m"]

        # 4. Sealed method, Sealed class, and Constructor -> complete empty
        locked_res = retriever_a.find_implementing_symbols_with_status("Base/locked", "Base.m")
        assert locked_res.coverage.status == "complete" and locked_res.symbols == []

        sealed_res = retriever_a.find_implementing_symbols_with_status("SealedBase", "SealedBase.m")
        assert sealed_res.coverage.status == "complete" and sealed_res.symbols == []

        ctor_res = retriever_a.find_implementing_symbols_with_status("Base/Base", "Base.m")
        assert ctor_res.coverage.status == "complete" and ctor_res.symbols == []

        # 5. @ProtoBase prototype -> physical @ProtoBase/compute.m with declaration_role == "implementation"
        proto_auth = nav_a.resolve_implementations(
            nav_a.bind_name_target("@ProtoBase/ProtoBase.m", "ProtoBase/compute"),
            include_body=True,
        )
        assert proto_auth.coverage.status == "complete"
        assert isinstance(proto_auth.target, NavigationEntity)
        assert proto_auth.target.declaration_role == "prototype"
        assert len(proto_auth.implementations) == 1
        proto_impl_ent = proto_auth.implementations[0]
        assert proto_impl_ent.relative_path.replace("\\", "/") == "@ProtoBase/compute.m"
        assert proto_impl_ent.declaration_role == "implementation"
        assert proto_impl_ent.body is not None and "x * 2" in proto_impl_ent.body.get_text()

        # 6. External superclass CustomTestBase -> target is ExternalNavigationTarget, local ExtSub returned
        ext_snap, _ = nav_a.capture_source_view("ExtSub.m")
        ext_res = nav_a.resolve_implementations(
            BoundPositionTarget(source=ext_snap, position=NavigationPosition(line=0, character=20)),
            include_body=False,
        )
        assert ext_res.coverage.status == "complete"
        assert isinstance(ext_res.target, ExternalNavigationTarget)
        assert ext_res.target.qualified_name == "CustomTestBase"
        assert [e.relative_path for e in ext_res.implementations] == ["ExtSub.m"]

        # 7. Direct external open file outside workspace (CustomExtBase.m) -> server emits target.kind == "external" + local ExtChild
        import hashlib

        raw_direct_ext = ls_a.server.send_request(
            "matlab/resolveImplementations",
            {
                "target": {
                    "kind": "position",
                    "source": {
                        "uri": ext_open_base.as_uri(),
                        "lifecycleState": "open",
                        "openVersion": 1,
                        "textUtf8Sha256": hashlib.sha256(ext_open_base_src.encode("utf-8")).hexdigest(),
                    },
                    "position": {"line": 0, "character": 9},
                }
            },
        )
        assert isinstance(raw_direct_ext, dict)
        assert raw_direct_ext["outcome"] == "analyzed"
        assert raw_direct_ext["limitations"] == []
        assert raw_direct_ext["failedFiles"] == []
        assert raw_direct_ext["skippedFiles"] == []
        assert raw_direct_ext["unresolvedSuperclasses"] == []
        assert raw_direct_ext["cycles"] == []
        assert raw_direct_ext["target"]["kind"] == "external"
        assert raw_direct_ext["target"]["externalTarget"]["qualifiedName"] == "CustomExtBase"
        assert "entities" not in raw_direct_ext and "sources" not in raw_direct_ext
        assert len(raw_direct_ext["files"]) == 1
        direct_group = raw_direct_ext["files"][0]
        assert len(direct_group["entities"]) == 1
        assert "uri" not in direct_group["entities"][0]
        assert raw_direct_ext["implementationIds"] == [direct_group["entities"][0]["id"]]
        assert pathlib.Path(PathUtils.uri_to_path(direct_group["revision"]["uri"])).resolve() == ext_child.resolve()

        # 8. Ignored workspace base referenced from admitted IgnoredSub.m -> server keeps local entity -> Serena refuses with ValueError
        ign_sub_snap, _ = nav_a.capture_source_view("IgnoredSub.m")
        with pytest.raises(ValueError, match="ignored_path"):
            nav_a.resolve_implementations(
                BoundPositionTarget(source=ign_sub_snap, position=NavigationPosition(line=0, character=24)),
                include_body=False,
            )

        # 9. retain SimpleChild when project rules exclude another implementation
        simple_res = retriever_a.find_implementing_symbols_with_status("SimpleBase/act", "SimpleBase.m")
        assert simple_res.coverage.status == "partial"
        assert [s.relative_path for s in simple_res.symbols] == ["SimpleChild.m"]
        assert len(simple_res.coverage.dropped_locations) == 1
        assert simple_res.coverage.dropped_locations[0].reason == "ignored_path"

        # 10. Structured target_not_found, target_ambiguous, target_incomplete -> ValueError
        with pytest.raises(ValueError, match="No matching symbol"):
            retriever_a.find_implementing_symbols_with_status("Base/noSuchMethod", "Base.m")
        with pytest.raises(ValueError, match="Multiple symbols"):
            retriever_a.find_implementing_symbols_with_status("Dup", "Ambig.m")
        with pytest.raises(ValueError) as incomplete:
            retriever_a.find_implementing_symbols_with_status("Broken", "Broken.m")
        assert isinstance(incomplete.value.__cause__, SolidLSPException)
        assert isinstance(incomplete.value.__cause__.cause, LSPError)
        assert incomplete.value.__cause__.cause.code == LSPErrorCodes.RequestFailed
        assert incomplete.value.__cause__.cause.data["reason"] == "target_incomplete"

        # 11. Bare textDocument/position rejected with InvalidParams; legacy matlab/implementationsWithStatus rejected with MethodNotFound
        with pytest.raises(SolidLSPException) as bare_exc:
            ls_a.server.send_request(
                "matlab/resolveImplementations",
                {"textDocument": {"uri": written["base"].as_uri()}, "position": {"line": 0, "character": 9}},
            )
        assert isinstance(bare_exc.value.cause, LSPError)
        assert bare_exc.value.cause.code == ErrorCodes.InvalidParams

        with pytest.raises(SolidLSPException) as legacy_exc:
            ls_a.server.send_request(
                "matlab/implementationsWithStatus",
                {"textDocument": {"uri": written["base"].as_uri()}, "position": {"line": 0, "character": 9}},
            )
        assert isinstance(legacy_exc.value.cause, LSPError)
        assert legacy_exc.value.cause.code == ErrorCodes.MethodNotFound

        # 12. REPL LspApi and MCP FindImplementationsTool output & warning parity
        agent = Mock()
        agent.serena_config.default_max_tool_answer_chars = 10_000
        agent.get_language_backend.return_value.is_lsp.return_value = True
        project = Mock()
        project.project_root = str(repo_a)
        project.validate_relative_path = Mock()
        project.ls_sync_file_system_changes = Mock()
        agent.get_active_project_or_raise.return_value = project
        api = LspApi(agent)
        monkeypatch.setattr(api, "_create_symbol_retriever", lambda: retriever_a)
        tool = object.__new__(FindImplementationsTool)
        tool.agent = agent
        monkeypatch.setattr(tool, "_api", lambda: api)

        repl_complete = api.find_implementations("Base/run", "Base.m")
        mcp_complete = tool.apply("Base/run", "Base.m")
        assert repl_complete.completeness_warning is None
        assert repl_complete.represent() == mcp_complete

        repl_partial = api.find_implementations("SimpleBase/act", "SimpleBase.m")
        mcp_partial = tool.apply("SimpleBase/act", "SimpleBase.m")
        assert repl_partial.completeness_warning is not None
        assert "WARNING: Implementation results are partial" in repl_partial.completeness_warning
        assert "dropped_locations=1" in repl_partial.completeness_warning
        assert repl_partial.represent() == mcp_partial
    finally:
        ls_a.stop()

    stats_a = json.loads(stats_a_path.read_text(encoding="utf-8"))
    assert stats_a["rpcCounts"].get("matlab/querySymbols", 0) == 0
    assert stats_a["rpcCounts"].get("textDocument/documentSymbol", 0) == 0
    assert stats_a["didOpenUris"] == [], "Closed files must remain closed throughout implementation lookups"

    # ------------------------------------------------------------------
    # Scenario B: FlakyExt unresolved external base, inheritance cycle, cross-drive workspace folder
    # ------------------------------------------------------------------
    sc_b = tmp_path / "impl_contract_diagnostics"
    repo_b = sc_b / "repo"
    extra_root = sc_b / "extra_drive_root"
    repo_b.mkdir(parents=True)
    extra_root.mkdir(parents=True)

    flaky_sub = repo_b / "FlakySub.m"
    cycle_a = repo_b / "CycleA.m"
    cycle_b = repo_b / "CycleB.m"
    base_b = repo_b / "BaseB.m"
    extra_child = extra_root / "ExtraChild.m"
    extra_gen = extra_root / "generated" / "IgnoredExtra.m"
    extra_gen.parent.mkdir(parents=True)

    flaky_sub_src = "classdef FlakySub < FlakyExt\nend\n"
    cycle_a_src = "classdef CycleA < CycleB\nend\n"
    cycle_b_src = "classdef CycleB < CycleA\nend\n"
    base_b_src = "classdef BaseB\nend\n"
    extra_child_src = "classdef ExtraChild < BaseB\nend\n"
    extra_gen_src = "classdef IgnoredExtra < BaseB\nend\n"

    for p, src in (
        (flaky_sub, flaky_sub_src),
        (cycle_a, cycle_a_src),
        (cycle_b, cycle_b_src),
        (base_b, base_b_src),
        (extra_child, extra_child_src),
        (extra_gen, extra_gen_src),
    ):
        p.write_bytes(src.encode("utf-8"))

    ls_b, _stats_b_path = _launch_paired_navigation_server(
        sc_b,
        repo_root=repo_b,
        fixture_payload={
            "workspaceRootUri": repo_b.as_uri(),
            "workspaceFolderUris": [repo_b.as_uri(), extra_root.as_uri()],
            "indexWorkspace": True,
            "files": [
                {"uri": flaky_sub.as_uri(), "source": flaky_sub_src, "lifecycleState": "closed"},
                {"uri": cycle_a.as_uri(), "source": cycle_a_src, "lifecycleState": "closed"},
                {"uri": cycle_b.as_uri(), "source": cycle_b_src, "lifecycleState": "closed"},
                {"uri": base_b.as_uri(), "source": base_b_src, "lifecycleState": "closed"},
                {"uri": extra_child.as_uri(), "source": extra_child_src, "lifecycleState": "closed"},
                {"uri": extra_gen.as_uri(), "source": extra_gen_src, "lifecycleState": "closed"},
            ],
            "pathMap": {
                "CycleA": cycle_a.as_uri(),
                "CycleB": cycle_b.as_uri(),
                "BaseB": base_b.as_uri(),
            },
            "externalMetadata": {
                "FlakyExt": {
                    "status": "error",
                    "className": "FlakyExt",
                    "message": "MVM metadata error for FlakyExt",
                }
            },
        },
        stdio_harness=stdio_harness,
        server_package_json=server_package_json,
        ignored_paths=["generated/**"],
    )

    try:
        ls_b.start()
        orig_rel = PathUtils.get_relative_path

        def _fake_cross_drive_rel(path: str, base_path: str) -> str | None:
            resolved = pathlib.Path(path).resolve()
            if resolved in (extra_child.resolve(), extra_gen.resolve()):
                return None
            return orig_rel(path, base_path)

        monkeypatch.setattr(PathUtils, "get_relative_path", staticmethod(_fake_cross_drive_rel))

        nav_b = ls_b.get_authoritative_navigation()
        # 1. Unresolved external superclass FlakyExt preserves FlakySub URI & name
        flaky_snap, _ = nav_b.capture_source_view("FlakySub.m")
        flaky_res = nav_b.resolve_implementations(
            BoundPositionTarget(source=flaky_snap, position=NavigationPosition(line=0, character=22)),
        )
        assert flaky_res.coverage.status == "partial"
        assert "unresolved_superclasses" in flaky_res.coverage.coverage_causes
        assert flaky_res.target is None
        assert flaky_res.implementations == ()
        assert len(flaky_res.coverage.unresolved_superclasses) == 1
        diagnostic = flaky_res.coverage.unresolved_superclasses[0]
        assert pathlib.Path(PathUtils.uri_to_path(diagnostic.subclass_uri)).resolve() == flaky_sub.resolve()
        assert (diagnostic.subclass_name, diagnostic.superclass_name, diagnostic.cause) == ("FlakySub", "FlakyExt", "metadata_error")
        assert diagnostic.reason.strip()

        # retain the admitted subclass path even when the lookup produces no symbols
        flaky_symbols = ls_b.request_implementing_symbols_with_status("FlakySub.m", 0, 22)
        assert flaky_symbols.symbols == []
        assert flaky_symbols.coverage == flaky_res.coverage
        assert flaky_symbols.coverage.unresolved_superclasses[0].subclass_relative_path == "FlakySub.m"

        # 2. Inheritance cycle reported cleanly
        cycle_res = nav_b.resolve_implementations(
            nav_b.bind_name_target("CycleA.m", "CycleA"),
        )
        assert cycle_res.coverage.status == "partial"
        assert len(cycle_res.coverage.cycles) == 1
        assert "CycleA" in cycle_res.coverage.cycles[0].classes and "CycleB" in cycle_res.coverage.cycles[0].classes

        # 3. Cross-drive additional workspace root: ExtraChild preserved, generated/IgnoredExtra dropped as ignored_path
        cross_res = nav_b.resolve_implementations(
            nav_b.bind_name_target("BaseB.m", "BaseB"),
        )
        assert cross_res.coverage.status == "partial"
        assert [pathlib.Path(e.absolute_path).resolve() for e in cross_res.implementations] == [extra_child.resolve()]
        assert any(d.reason == "ignored_path" for d in cross_res.coverage.dropped_locations)
    finally:
        ls_b.stop()

    # ------------------------------------------------------------------
    # Scenario C: index_workspace=False -> unsupported with 0 wire RPCs
    # ------------------------------------------------------------------
    sc_c = tmp_path / "impl_contract_disabled"
    repo_c = sc_c / "repo"
    repo_c.mkdir(parents=True)
    (repo_c / "Base.m").write_bytes(hier["base"]["source"].encode("utf-8"))

    ls_c, stats_c_path = _launch_paired_navigation_server(
        sc_c,
        repo_root=repo_c,
        fixture_payload={
            "workspaceRootUri": repo_c.as_uri(),
            "indexWorkspace": False,
            "files": [{"uri": (repo_c / "Base.m").as_uri(), "source": hier["base"]["source"], "lifecycleState": "closed"}],
        },
        stdio_harness=stdio_harness,
        server_package_json=server_package_json,
        index_workspace=False,
    )
    try:
        ls_c.start()
        retriever_c = _make_retriever_for_ls(ls_c)
        disabled_res = retriever_c.find_implementing_symbols_with_status("Base/run", "Base.m")
        assert disabled_res.coverage.status == "unsupported"
        assert disabled_res.symbols == []
        assert "index_workspace" in (disabled_res.coverage.reason or "")
    finally:
        ls_c.stop()

    stats_c = json.loads(stats_c_path.read_text(encoding="utf-8"))
    assert stats_c["totalCustomRpcCount"] == 0
    assert stats_c["implementationAttempts"] == 0


def test_runtime_matlab_implementations_consistency_and_attempt_budget(tmp_path: pathlib.Path) -> None:
    """
    Paired implementation lookup consistency, race prevention, and attempt-budget contract over real stdio:
    - Race 1A: Bound position Base.run -> Base.log mid-request fails terminally on attempt 1 with ContentModified (0 retries, never returns Child.log)
    - Race 1B: An open named target that changes during analysis fails with ContentModified on the first attempt.
    - Race 2: Single dependency mutation -> 1 RPC, 2 server attempts, complete; double mutation -> 1 RPC, 2 server attempts, terminal ContentModified
    - Race 3: Client result-replacement (Child.run replaced on disk with Child.log at same coordinates) -> returned symbol stays Child/run,
      body verification fails StaleSymbolSourceError, optional hover is omitted with 0 hover/didOpen RPCs, while fresh files still hover
    """
    server_repo, stdio_harness, server_package_json = _resolve_server_repo_and_harness()
    fixtures = MatlabContractFixture.NAVIGATION.load(server_repo)["fixtures"]
    race = fixtures["implementations_replacement_race"]

    base_before_src = race["baseBefore"]["source"]
    base_after_src = race["baseAfter"]["source"]
    child_before_src = race["childBefore"]["source"]
    child_after_src = race["childAfter"]["source"]
    child_both_src = race["childBoth"]["source"]

    # ------------------------------------------------------------------
    # Race 1A: Bound position Base.run -> Base.log rejects on attempt 1 with 0 retries
    # ------------------------------------------------------------------
    sc_1a = tmp_path / "race_1a_bound_position"
    repo_1a = sc_1a / "repo"
    repo_1a.mkdir(parents=True)
    base_1a = repo_1a / "Base.m"
    child_1a = repo_1a / "Child.m"
    base_1a.write_bytes(base_before_src.encode("utf-8"))
    child_1a.write_bytes(child_both_src.encode("utf-8"))

    ls_1a, stats_1a_path = _launch_paired_navigation_server(
        sc_1a,
        repo_root=repo_1a,
        fixture_payload={
            "workspaceRootUri": repo_1a.as_uri(),
            "indexWorkspace": True,
            "files": [
                {"uri": base_1a.as_uri(), "source": base_before_src, "lifecycleState": "closed"},
                {"uri": child_1a.as_uri(), "source": child_both_src, "lifecycleState": "closed"},
            ],
            "pathMap": {"Base": base_1a.as_uri()},
            "mutations": [
                {
                    "trigger": "resolvePath",
                    "onCall": 1,
                    "kind": "open_document",
                    "uri": base_1a.as_uri(),
                    "source": base_after_src,
                    "version": 2,
                }
            ],
        },
        stdio_harness=stdio_harness,
        server_package_json=server_package_json,
    )
    try:
        ls_1a.start()
        nav_1a = ls_1a.get_authoritative_navigation()
        with ls_1a.open_file("Base.m"):
            snap_1a, _ = nav_1a.capture_source_view("Base.m")
            assert isinstance(snap_1a.evidence, OpenSourceEvidence)
            with pytest.raises(SolidLSPException) as exc_1a:
                nav_1a.resolve_implementations(
                    BoundPositionTarget(
                        source=snap_1a,
                        position=NavigationPosition(
                            line=race["baseBefore"]["methodPosition"][0],
                            character=race["baseBefore"]["methodPosition"][1],
                        ),
                    ),
                )
            assert isinstance(exc_1a.value.cause, LSPError)
            assert exc_1a.value.cause.code == LSPErrorCodes.ContentModified
    finally:
        ls_1a.stop()
    stats_1a = json.loads(stats_1a_path.read_text(encoding="utf-8"))
    assert stats_1a["rpcCounts"]["matlab/resolveImplementations"] == 1
    assert stats_1a["implementationAttempts"] == 1, "Bound input replacement must reject on attempt 1 with 0 retries"

    # ------------------------------------------------------------------
    # Race 1B: Replace the selected open method during analysis.
    # ------------------------------------------------------------------
    sc_1b = tmp_path / "race_1b_named_target"
    repo_1b = sc_1b / "repo"
    repo_1b.mkdir(parents=True)
    base_1b = repo_1b / "Base.m"
    child_1b = repo_1b / "Child.m"
    base_1b.write_bytes(base_before_src.encode("utf-8"))
    child_1b.write_bytes(child_both_src.encode("utf-8"))

    ls_1b, stats_1b_path = _launch_paired_navigation_server(
        sc_1b,
        repo_root=repo_1b,
        fixture_payload={
            "workspaceRootUri": repo_1b.as_uri(),
            "indexWorkspace": True,
            "files": [
                {"uri": base_1b.as_uri(), "source": base_before_src, "lifecycleState": "closed"},
                {"uri": child_1b.as_uri(), "source": child_both_src, "lifecycleState": "closed"},
            ],
            "pathMap": {"Base": base_1b.as_uri()},
            "mutations": [
                {
                    "trigger": "resolvePath",
                    "onCall": 1,
                    "kind": "open_document",
                    "uri": base_1b.as_uri(),
                    "source": base_after_src,
                    "version": 2,
                }
            ],
        },
        stdio_harness=stdio_harness,
        server_package_json=server_package_json,
    )
    try:
        ls_1b.start()
        retriever_1b = _make_retriever_for_ls(ls_1b)
        with ls_1b.open_file("Base.m"):
            with pytest.raises(SolidLSPException) as exc_1b:
                retriever_1b.find_implementing_symbols_with_status("Base/run", "Base.m")
            assert isinstance(exc_1b.value.cause, LSPError)
            assert exc_1b.value.cause.code == LSPErrorCodes.ContentModified
    finally:
        ls_1b.stop()
    stats_1b = json.loads(stats_1b_path.read_text(encoding="utf-8"))
    assert stats_1b["rpcCounts"]["matlab/resolveImplementations"] == 1
    assert stats_1b["implementationAttempts"] == 1

    # ------------------------------------------------------------------
    # Race 2A: Single benign dependency mutation -> 1 RPC, 2 attempts, complete
    # ------------------------------------------------------------------
    sc_2a = tmp_path / "race_2a_single_dep"
    repo_2a = sc_2a / "repo"
    repo_2a.mkdir(parents=True)
    base_2a = repo_2a / "Base.m"
    child_2a = repo_2a / "Child.m"
    base_2a.write_bytes(base_before_src.encode("utf-8"))
    child_2a.write_bytes(child_before_src.encode("utf-8"))

    ls_2a, stats_2a_path = _launch_paired_navigation_server(
        sc_2a,
        repo_root=repo_2a,
        fixture_payload={
            "workspaceRootUri": repo_2a.as_uri(),
            "indexWorkspace": True,
            "files": [
                {"uri": base_2a.as_uri(), "source": base_before_src, "lifecycleState": "closed"},
                {"uri": child_2a.as_uri(), "source": child_before_src, "lifecycleState": "closed"},
            ],
            "pathMap": {"Base": base_2a.as_uri()},
            "mutations": [{"trigger": "resolvePath", "onCall": 1, "kind": "workspace_mutation_epoch"}],
        },
        stdio_harness=stdio_harness,
        server_package_json=server_package_json,
    )
    try:
        ls_2a.start()
        retriever_2a = _make_retriever_for_ls(ls_2a)
        res_2a = retriever_2a.find_implementing_symbols_with_status("Base/run", "Base.m", include_body=True)
        assert res_2a.coverage.status == "complete"
        assert [s.get_name_path() for s in res_2a.symbols] == ["Child/run"]
    finally:
        ls_2a.stop()
    stats_2a = json.loads(stats_2a_path.read_text(encoding="utf-8"))
    assert stats_2a["rpcCounts"]["matlab/resolveImplementations"] == 1
    assert stats_2a["implementationAttempts"] == 2

    # ------------------------------------------------------------------
    # Race 2B: Repeated dependency mutation -> 1 RPC (0 client replay), 2 attempts, terminal ContentModified
    # ------------------------------------------------------------------
    sc_2b = tmp_path / "race_2b_double_dep"
    repo_2b = sc_2b / "repo"
    repo_2b.mkdir(parents=True)
    base_2b = repo_2b / "Base.m"
    child_2b = repo_2b / "Child.m"
    base_2b.write_bytes(base_before_src.encode("utf-8"))
    child_2b.write_bytes(child_before_src.encode("utf-8"))

    ls_2b, stats_2b_path = _launch_paired_navigation_server(
        sc_2b,
        repo_root=repo_2b,
        fixture_payload={
            "workspaceRootUri": repo_2b.as_uri(),
            "indexWorkspace": True,
            "files": [
                {"uri": base_2b.as_uri(), "source": base_before_src, "lifecycleState": "closed"},
                {"uri": child_2b.as_uri(), "source": child_before_src, "lifecycleState": "closed"},
            ],
            "pathMap": {"Base": base_2b.as_uri()},
            "mutations": [
                {"trigger": "resolvePath", "onCall": 1, "kind": "workspace_mutation_epoch"},
                {"trigger": "resolvePath", "onCall": 2, "kind": "workspace_mutation_epoch"},
            ],
        },
        stdio_harness=stdio_harness,
        server_package_json=server_package_json,
    )
    try:
        ls_2b.start()
        retriever_2b = _make_retriever_for_ls(ls_2b)
        with pytest.raises(SolidLSPException) as exc_2b:
            retriever_2b.find_implementing_symbols_with_status("Base/run", "Base.m")
        assert isinstance(exc_2b.value.cause, LSPError)
        assert exc_2b.value.cause.code == LSPErrorCodes.ContentModified
    finally:
        ls_2b.stop()
    stats_2b = json.loads(stats_2b_path.read_text(encoding="utf-8"))
    assert stats_2b["rpcCounts"]["matlab/resolveImplementations"] == 1, "Client must never silently replay ContentModified"
    assert stats_2b["implementationAttempts"] == 2

    # ------------------------------------------------------------------
    # Race 3: Client result-replacement (Child.run -> Child.log on disk at same coordinates)
    # ------------------------------------------------------------------
    sc_3 = tmp_path / "race_3_client_result_replacement"
    repo_3 = sc_3 / "repo"
    repo_3.mkdir(parents=True)
    base_3 = repo_3 / "Base.m"
    child_3 = repo_3 / "Child.m"
    fresh_child_3 = repo_3 / "FreshChild.m"
    fresh_child_src = (
        "classdef FreshChild < Base\n    methods\n        function y = run(obj)\n            y = 30;\n        end\n    end\nend\n"
    )
    base_3.write_bytes(base_before_src.encode("utf-8"))
    child_3.write_bytes(child_before_src.encode("utf-8"))
    fresh_child_3.write_bytes(fresh_child_src.encode("utf-8"))

    ls_3, stats_3_path = _launch_paired_navigation_server(
        sc_3,
        repo_root=repo_3,
        fixture_payload={
            "workspaceRootUri": repo_3.as_uri(),
            "indexWorkspace": True,
            "files": [
                {"uri": base_3.as_uri(), "source": base_before_src, "lifecycleState": "closed"},
                {"uri": child_3.as_uri(), "source": child_before_src, "lifecycleState": "closed"},
                {"uri": fresh_child_3.as_uri(), "source": fresh_child_src, "lifecycleState": "closed"},
            ],
            "pathMap": {"Base": base_3.as_uri()},
        },
        stdio_harness=stdio_harness,
        server_package_json=server_package_json,
    )
    try:
        ls_3.start()
        retriever_3 = _make_retriever_for_ls(ls_3)
        res_3 = retriever_3.find_implementing_symbols_with_status("Base/run", "Base.m", include_body=False)
        assert res_3.coverage.status == "complete"
        by_file = {s.relative_path: s for s in res_3.symbols}
        child_sym = by_file["Child.m"]
        fresh_sym = by_file["FreshChild.m"]
        assert child_sym.name == "run" and child_sym.get_name_path() == "Child/run"
        assert isinstance(child_sym.source_snapshot, SymbolSourceSnapshot)
        assert isinstance(fresh_sym.source_snapshot, SymbolSourceSnapshot)

        # Replace Child.m on disk so Child.log occupies the exact same coordinates as Child.run
        child_3.write_bytes(child_after_src.encode("utf-8"))

        # 1. Symbol identity remains Child/run; body read against committed snapshot fails StaleSymbolSourceError
        assert child_sym.get_name_path() == "Child/run"
        with pytest.raises(StaleSymbolSourceError):
            SymbolSourceVerifier.read_verified_source(child_sym.source_snapshot, open_buffer=None)

        # 2. Optional hover for stale Child.m is omitted WITHOUT sending didOpen or textDocument/hover
        assert retriever_3.request_info_for_symbol(child_sym) is None
        batch_stale = retriever_3.request_info_for_symbol_batch([child_sym])
        assert batch_stale == {child_sym: None}

        stats_mid = json.loads(stats_3_path.read_text(encoding="utf-8"))
        assert stats_mid["rpcCounts"].get("textDocument/hover", 0) == 0
        assert stats_mid["didOpenUris"] == []

        # 3. Unmodified FreshChild.m still receives verified hover info
        batch_fresh = retriever_3.request_info_for_symbol_batch([fresh_sym])
        assert batch_fresh[fresh_sym] is not None
        assert "function y = run" in batch_fresh[fresh_sym]
    finally:
        ls_3.stop()

    stats_3 = json.loads(stats_3_path.read_text(encoding="utf-8"))
    assert stats_3["rpcCounts"].get("textDocument/documentSymbol", 0) == 0
    assert stats_3["rpcCounts"].get("matlab/querySymbols", 0) == 0
    assert stats_3["rpcCounts"]["matlab/resolveImplementations"] == 1
    assert stats_3["rpcCounts"]["textDocument/hover"] == 1


def _make_raw_ident(line: int, col: int, dotted_name: str) -> dict[str, Any]:
    parts = dotted_name.split(".")
    components: list[dict[str, Any]] = []
    cursor = col
    for part in parts:
        components.append({"name": part, "range": [line, cursor, line, cursor + len(part)]})
        cursor += len(part) + 1
    return {
        "name": dotted_name,
        "range": [line, col, line, col + len(dotted_name)],
        "components": components,
    }


def _make_script_code_info(
    unbound_refs: list[dict[str, Any]],
    *,
    var_defs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "package": "",
        "sections": [],
        "classReferences": [],
        "conditionalBlocks": [],
        "hasClassInfo": False,
        "globalScope": {
            "variableDefinitions": var_defs or [],
            "variableReferences": [],
            "functionOrUnboundReferences": unbound_refs,
            "globals": [],
            "functionScopes": [],
        },
    }


def _make_main_fn_code_info() -> dict[str, Any]:
    return {
        "package": "",
        "sections": [],
        "classReferences": [],
        "conditionalBlocks": [],
        "hasClassInfo": False,
        "globalScope": {
            "variableDefinitions": [],
            "variableReferences": [],
            "functionOrUnboundReferences": [],
            "globals": [],
            "functionScopes": [
                {
                    "declarationNameId": {"name": "mainFn", "range": [0, 13, 0, 19]},
                    "range": [0, 0, 10, 3],
                    "isPublic": True,
                    "isPrototype": False,
                    "isConstructor": False,
                    "isStaticMethod": False,
                    "variableDefinitions": [
                        _make_raw_ident(1, 4, "p1"),
                        _make_raw_ident(2, 4, "p2"),
                        _make_raw_ident(3, 4, "y"),
                        _make_raw_ident(4, 4, "fn"),
                        _make_raw_ident(5, 4, "z"),
                        _make_raw_ident(6, 4, "g"),
                    ],
                    "variableReferences": [
                        _make_raw_ident(1, 22, "a"),
                        _make_raw_ident(2, 22, "a"),
                        _make_raw_ident(3, 20, "p1"),
                        _make_raw_ident(3, 25, "p2"),
                        _make_raw_ident(5, 21, "y"),
                    ],
                    "functionOrUnboundReferences": [
                        _make_raw_ident(1, 9, "aa.dbToPower"),
                        _make_raw_ident(2, 9, "aa.dbToPower"),
                        _make_raw_ident(3, 8, "localHelper"),
                        _make_raw_ident(4, 10, "localHelper"),
                        _make_raw_ident(5, 8, "nestedHelper"),
                        _make_raw_ident(6, 13, "localHelper"),
                    ],
                    "globals": [],
                    "nestedScopes": [
                        {
                            "declarationNameId": {"name": "nestedHelper", "range": [7, 17, 7, 29]},
                            "range": [7, 4, 9, 7],
                            "isPublic": False,
                            "isPrototype": False,
                            "isConstructor": False,
                            "isStaticMethod": False,
                            "variableDefinitions": [_make_raw_ident(8, 8, "r")],
                            "variableReferences": [_make_raw_ident(8, 21, "v")],
                            "functionOrUnboundReferences": [_make_raw_ident(8, 12, "zeros")],
                            "globals": [],
                            "nestedScopes": [],
                            "inputArgs": ["v"],
                            "outputArgs": ["r"],
                            "argumentsBlocks": [],
                        }
                    ],
                    "inputArgs": ["a"],
                    "outputArgs": ["y"],
                    "argumentsBlocks": [],
                },
                {
                    "declarationNameId": {"name": "localHelper", "range": [11, 15, 11, 26]},
                    "range": [11, 0, 13, 3],
                    "isPublic": False,
                    "isPrototype": False,
                    "isConstructor": False,
                    "isStaticMethod": False,
                    "variableDefinitions": [_make_raw_ident(12, 4, "out")],
                    "variableReferences": [_make_raw_ident(12, 10, "x")],
                    "functionOrUnboundReferences": [],
                    "globals": [],
                    "nestedScopes": [],
                    "inputArgs": ["x"],
                    "outputArgs": ["out"],
                    "argumentsBlocks": [],
                },
            ],
        },
    }


def _make_non_bmp_caller_code_info() -> dict[str, Any]:
    return {
        "package": "",
        "sections": [],
        "classReferences": [],
        "conditionalBlocks": [],
        "hasClassInfo": False,
        "globalScope": {
            "variableDefinitions": [],
            "variableReferences": [],
            "functionOrUnboundReferences": [],
            "globals": [],
            "functionScopes": [
                {
                    "declarationNameId": {"name": "nonBmpCaller", "range": [0, 13, 0, 25]},
                    "range": [0, 0, 2, 3],
                    "isPublic": True,
                    "isPrototype": False,
                    "isConstructor": False,
                    "isStaticMethod": False,
                    "variableDefinitions": [_make_raw_ident(1, 4, "s"), _make_raw_ident(1, 14, "y")],
                    "variableReferences": [_make_raw_ident(1, 25, "x")],
                    "functionOrUnboundReferences": [_make_raw_ident(1, 18, "helper")],
                    "globals": [],
                    "nestedScopes": [],
                    "inputArgs": ["x"],
                    "outputArgs": ["y"],
                    "argumentsBlocks": [],
                }
            ],
        },
    }


def _query_outgoing_calls(
    tmp_path: pathlib.Path,
    sources: dict[pathlib.Path, str],
    path_map: dict[str, pathlib.Path],
    ignored_paths: list[str],
    budget: int,
) -> LspOutgoingCalls:
    """Run one outgoing request with dependencies in a second workspace."""
    _, harness, package = _resolve_server_repo_and_harness()
    root = tmp_path / "repo"
    extra = tmp_path / "extra"
    for path, text in sources.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))

    # apply the project policy to the same server evidence
    ls, stats_path = _launch_paired_navigation_server(
        tmp_path,
        repo_root=root,
        fixture_payload={
            "workspaceRootUri": root.as_uri(),
            "workspaceFolderUris": [root.as_uri(), extra.as_uri()],
            "indexWorkspace": True,
            "files": [{"uri": path.as_uri(), "source": text, "lifecycleState": "closed"} for path, text in sources.items()],
            "pathMap": {name: path.as_uri() for name, path in path_map.items()},
        },
        stdio_harness=harness,
        server_package_json=package,
        ignored_paths=ignored_paths,
    )
    try:
        ls.start()
        answer = _make_navigation_api(ls).find_outgoing_calls("main.m", "name", "/main", max_answer_chars=budget)
    finally:
        ls.stop()

    stats = json.loads(stats_path.read_text(encoding="utf-8"))
    assert stats["totalCustomRpcCount"] == 1
    assert stats["outcomes"] == [{"method": "matlab/resolveOutgoingCalls", "kind": "result", "outcome": "analyzed"}]
    return answer


@pytest.mark.parametrize("ignored", [False, True], ids=["admitted", "ignored"])
@pytest.mark.parametrize("missing", [False, True], ids=["resolved", "missing"])
def test_runtime_matlab_outgoing_coverage(tmp_path: pathlib.Path, missing: bool, ignored: bool) -> None:
    """Report unresolved calls and excluded targets once after project filtering."""
    # resolve a helper in a second workspace, with an optional independent missing call
    root = tmp_path / "repo"
    extra = tmp_path / "extra"
    helper = extra / "ignored" / "helper.m"
    second_call = "    z = MetaOnly();\n" if missing else ""
    sources = {
        root / "main.m": f"function y = main(x)\n    y = helper(x);\n{second_call}end\n",
        helper: "function y = helper(x)\n    y = x + 1;\nend\n",
    }
    answer = _query_outgoing_calls(tmp_path, sources, {"helper": helper}, ["ignored/**"] if ignored else [], budget=60)
    result = answer.result
    issues = (["filtered_target"] if ignored else []) + (["not_found"] if missing else [])
    assert [s.issue for s in result.sites if isinstance(s, UnresolvedCallSite)] == issues
    assert [s.expression for s in result.sites if isinstance(s, ResolvedCallSite)] == ([] if ignored else ["helper"])
    assert [d.reason for d in result.dropped_locations] == (["ignored_path"] if ignored else [])
    warning = answer.completeness_warning
    rendered = answer.represent()
    assert len(rendered) <= 60
    if not issues:
        assert result.status == "complete" and warning is None
        assert "complete" in rendered
        return

    assert result.status == "partial" and warning is not None
    for summary in (warning, rendered):
        assert summary.startswith("WARNING:") and "partial" in summary
        assert summary.count(f"unresolved_sites={len(issues)}") == 1
        if ignored:
            assert summary.count("dropped_locations=1") == 1
    for issue in issues:
        assert warning.count(f"{issue}=1") == 1


@pytest.mark.parametrize("ignored", [False, True], ids=["admitted", "ignored"])
def test_runtime_matlab_outgoing_ambiguity(tmp_path: pathlib.Path, ignored: bool) -> None:
    """Keep the ambiguity without disclosing a rejected candidate in the reason."""
    root = tmp_path / "repo"
    first = root / "+pkgA" / "helper.m"
    second = tmp_path / "extra" / "+pkgB" / "helper.m"
    sources = {
        root / "main.m": "function y = main(x)\n    import pkgA.*\n    import pkgB.*\n    y = helper(x);\nend\n",
        first: "function y = helper(x)\n    y = x + 1;\nend\n",
        second: "function y = helper(x)\n    y = x + 2;\nend\n",
    }
    path_map = {"pkgA.helper": first, "pkgB.helper": second}
    answer = _query_outgoing_calls(tmp_path, sources, path_map, ["+pkgB/**"] if ignored else [], budget=10_000)
    result = answer.result
    assert result.status == "partial"
    assert [d.reason for d in result.dropped_locations] == (["ignored_path"] if ignored else [])
    (site,) = result.sites
    assert isinstance(site, UnresolvedCallSite) and site.issue == "ambiguous"
    assert all(isinstance(c, LocalDefinitionCandidate) for c in site.candidates)
    labels = ["pkgA.helper"] if ignored else list(path_map)
    assert [c.label for c in site.candidates] == labels

    rendered = answer.represent()
    assert tmp_path.name not in rendered
    if ignored:
        assert "pkgB" not in rendered
    (detail,) = json.loads(rendered.split("\n", 1)[1])["unresolved_sites"]
    assert detail["candidates"] == labels
    assert detail["issue"] == "ambiguous" and detail["reason"] == site.reason


def test_runtime_matlab_outgoing_shared_issues(tmp_path: pathlib.Path) -> None:
    """Share each wire issue across physical calls while preserving public per-site evidence."""
    root = tmp_path / "repo"
    extra = tmp_path / "extra"
    first = root / "+pkgA" / "helper.m"
    second = extra / "+pkgB" / "helper.m"
    plain = root / "plain.m"
    sources = {
        root / "main.m": (
            "function y = main(x)\n"
            "    import pkgA.*\n"
            "    import pkgB.*\n"
            "    y = helper(x);\n"
            "    y = plain(y);\n"
            "    z = MetaOnly();\n"
            "    y = helper(y);\n"
            "end\n"
        ),
        first: "function y = helper(x)\n    y = x + 1;\nend\n",
        second: "function y = helper(x)\n    y = x + 2;\nend\n",
        plain: "function y = plain(x)\n    y = x;\nend\n",
    }
    answer = _query_outgoing_calls(
        tmp_path,
        sources,
        {"pkgA.helper": first, "pkgB.helper": second, "plain": plain},
        ["+pkgB/**"],
        budget=10_000,
    )

    stats = json.loads((tmp_path / "stats.json").read_text(encoding="utf-8"))
    (wire,) = stats["outgoingResults"]
    assert len(wire["issues"]) == 2
    assert [site.get("issueId") for site in wire["sites"]] == [0, None, 1, 0]
    assert all("kind" not in site for site in wire["sites"])
    assert wire["issues"][0]["issue"] == "ambiguous"
    assert wire["issues"][0]["ambiguityCodes"] == ["wildcard_import"]
    assert [candidate["label"] for candidate in wire["issues"][0]["candidates"]] == ["pkgA.helper", "pkgB.helper"]
    assert wire["issues"][1]["issue"] == "not_found"
    assert wire["issues"][1]["reason"]
    assert wire["issues"][1]["candidates"] == []
    assert len(wire["callees"]) == 1
    assert wire["sites"][1]["edges"] == [{"calleeId": 0, "edgeKind": "direct_call", "isVirtualDispatch": False}]

    result = answer.result
    assert result.status == "partial"
    assert len(result.sites) == 4
    assert [drop.reason for drop in result.dropped_locations] == ["ignored_path", "ignored_path"]
    unresolved = [site for site in result.sites if isinstance(site, UnresolvedCallSite)]
    assert [site.issue for site in unresolved] == ["ambiguous", "not_found", "ambiguous"]
    assert [site.expression for site in unresolved] == ["helper", "MetaOnly", "helper"]
    assert unresolved[0].candidates and unresolved[0].candidates == unresolved[2].candidates
    assert [candidate.label for candidate in unresolved[0].candidates] == ["pkgA.helper"]
    assert unresolved[1].candidates == ()
    assert unresolved[1].reason == wire["issues"][1]["reason"]
    resolved = [site for site in result.sites if isinstance(site, ResolvedCallSite)]
    assert len(resolved) == 1 and resolved[0].expression == "plain"

    warning = answer.completeness_warning
    assert warning is not None
    assert "unresolved_sites=3" in warning
    assert "ambiguous=2" in warning and "not_found=1" in warning
    assert "dropped_locations=2" in warning
    rendered = answer.represent()
    assert "pkgB" not in rendered and "pkgB" not in warning


@pytest.mark.parametrize("case", ["exact", "wildcard-external", "receiver-visible", "receiver-mixed", "receiver-hidden"])
def test_runtime_matlab_ambiguity(tmp_path: pathlib.Path, case: str) -> None:
    """Keep structured ambiguity and candidate-free evidence across definition and outgoing projections."""
    _, harness, package = _resolve_server_repo_and_harness()
    root = tmp_path / "repo"

    if case == "exact":
        caller_name = "caller.m"
        caller_path = root / caller_name
        pkg_a = root / "+pkgA" / "x.m"
        pkg_b = root / "+pkgB" / "x.m"
        sources = {
            caller_path: "function caller()\n    import pkgA.x\n    import pkgB.x\n    x();\nend\n",
            pkg_a: "function x()\nend\n",
            pkg_b: "function x()\nend\n",
        }
        path_map = {"pkgA.x": pkg_a, "pkgB.x": pkg_b}
        ignored_paths: list[str] = []
        regex = r"\b(x)\(\);"
        expected_codes = ("import_scope",)
        expected_labels: list[str] = []
        expected_drops = 0
        expected_outgoing_sites = 1
    elif case == "wildcard-external":
        # one imported function belongs to the project and one belongs to the MATLAB path
        caller_name = "main.m"
        caller_path = root / caller_name
        pkg_a = root / "+pkgA" / "helper.m"
        pkg_b = tmp_path / "toolbox" / "+pkgB" / "helper.m"
        pkg_b.parent.mkdir(parents=True)
        pkg_b.write_bytes(b"function helper()\nend\n")
        sources = {
            caller_path: "function main()\n    import pkgA.*\n    import pkgB.*\n    helper();\nend\n",
            pkg_a: "function helper()\nend\n",
        }
        path_map = {"pkgA.helper": pkg_a, "pkgB.helper": pkg_b}
        ignored_paths = []
        regex = r"\b(helper)\(\);"
        expected_codes = ("wildcard_import",)
        expected_labels = list(path_map)
        expected_drops = 0
        expected_outgoing_sites = 1
    else:
        caller_name = "main.m"
        caller_path = root / caller_name
        pkg_a = root / "+pkgA" / "Widget.m"
        pkg_b = root / "+pkgB" / "Widget.m"
        widget_source = "classdef Widget\n    methods\n        function run(obj)\n        end\n    end\nend\n"
        sources = {
            caller_path: "function main()\n    import pkgA.*\n    import pkgB.*\n    obj = Widget();\n    obj.run();\nend\n",
            pkg_a: widget_source,
            pkg_b: widget_source,
        }
        path_map = {"pkgA.Widget": pkg_a, "pkgB.Widget": pkg_b}
        ignored_paths = ["+pkgA/**", "+pkgB/**"] if case == "receiver-hidden" else (["+pkgB/**"] if case == "receiver-mixed" else [])
        regex = r"obj\.(run)\(\);"
        expected_codes = ("wildcard_import",)
        expected_labels = (
            [] if case == "receiver-hidden" else (["pkgA.Widget"] if case == "receiver-mixed" else ["pkgA.Widget", "pkgB.Widget"])
        )
        expected_drops = 2 if case == "receiver-hidden" else (1 if case == "receiver-mixed" else 0)
        expected_outgoing_sites = 2

    for path, text in sources.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))

    ls, stats_path = _launch_paired_navigation_server(
        tmp_path,
        repo_root=root,
        fixture_payload={
            "workspaceRootUri": root.as_uri(),
            "indexWorkspace": True,
            "files": [{"uri": path.as_uri(), "source": text, "lifecycleState": "closed"} for path, text in sources.items()],
            "pathMap": {name: path.as_uri() for name, path in path_map.items()},
        },
        stdio_harness=harness,
        server_package_json=package,
        ignored_paths=ignored_paths,
    )

    captured: list[Any] = []
    try:
        ls.start()
        nav = ls.get_authoritative_navigation()
        original_resolve = nav.resolve_definition

        def capture_definition(target: BoundPositionTarget, *, include_body: bool = False) -> Any:
            result = original_resolve(target, include_body=include_body)
            captured.append(result)
            return result

        nav.resolve_definition = capture_definition  # type: ignore[method-assign]
        api = _make_navigation_api(ls)
        with pytest.raises(ValueError) as declaration_error:
            api.find_declaration(caller_name, regex)

        (definition,) = captured
        assert definition.status == "ambiguous"
        assert definition.ambiguity_codes == expected_codes
        assert [candidate.label for candidate in definition.candidates] == expected_labels
        assert [drop.reason for drop in definition.dropped_locations] == ["ignored_path"] * expected_drops
        expected_reason = (
            "The imports in this scope do not identify one declaration."
            if case == "exact"
            else "More than one wildcard import matches this name."
        )
        assert definition.reason == expected_reason
        declaration_text = str(declaration_error.value)
        assert expected_reason in declaration_text
        for label in expected_labels:
            assert label in declaration_text
        if case == "receiver-mixed":
            assert "The visible candidate is `pkgA.Widget`." in declaration_text
            assert "Project rules hide one other candidate." in declaration_text
        elif case == "receiver-hidden":
            assert "visible candidate" not in declaration_text
            assert "Project rules hide 2 other candidates." in declaration_text
        elif case == "wildcard-external":
            local, external = definition.candidates
            assert isinstance(local, LocalDefinitionCandidate)
            assert isinstance(external, ExternalDefinitionCandidate)
            assert isinstance(external.target, FileExternalTarget)
            assert pathlib.Path(PathUtils.uri_to_path(external.target.uri)) == pkg_b
        elif case == "receiver-visible":
            assert "Project rules hide" not in declaration_text
        else:
            assert "visible candidate" not in declaration_text
            assert "Project rules hide" not in declaration_text

        answer = api.find_outgoing_calls(caller_name, "name", f"/{caller_path.stem}")
        assert answer.result.status == "partial"
        assert len(answer.result.dropped_locations) == expected_drops * expected_outgoing_sites
        unresolved = [site for site in answer.result.sites if isinstance(site, UnresolvedCallSite)]
        assert len(unresolved) == expected_outgoing_sites
        for site in unresolved:
            assert site.issue == "ambiguous"
            assert site.ambiguity_codes == expected_codes
            assert site.reason == expected_reason
            assert [candidate.label for candidate in site.candidates] == expected_labels

            # each response assigns its own IDs to local declarations
            for actual, expected in zip(site.candidates, definition.candidates, strict=True):
                if isinstance(expected, LocalDefinitionCandidate):
                    assert isinstance(actual, LocalDefinitionCandidate)
                    assert actual.entity.uri == expected.entity.uri
                    assert actual.entity.selection_range == expected.entity.selection_range
                else:
                    assert actual == expected

        rendered = answer.represent()
        warning = answer.completeness_warning
        assert warning is not None and f"unresolved_sites={expected_outgoing_sites}" in warning
        assert f"ambiguous={expected_outgoing_sites}" in warning
        if expected_drops:
            assert f"dropped_locations={expected_drops * expected_outgoing_sites}" in warning
        for hidden_name in {"pkgA", "pkgB"} - {label.split(".")[0] for label in expected_labels}:
            assert hidden_name not in declaration_text
            assert hidden_name not in rendered
            assert hidden_name not in warning
    finally:
        ls.stop()

    stats = json.loads(stats_path.read_text(encoding="utf-8"))
    assert stats["rpcCounts"] == {"matlab/definitionWithStatus": 1, "matlab/resolveOutgoingCalls": 1}
    assert stats["totalCustomRpcCount"] == 2


def test_runtime_matlab_outgoing_calls_contract(tmp_path: pathlib.Path) -> None:
    """
    Paired outgoing-calls contract over real framed stdio using the shared navigation vectors:
    - All six script caller/target combinations (bare, relative, subfolder, missing absolute; first-col, space, comment)
    - Named selection, repeated sites, mixed direct/handle/anonymous edges, nested body exclusion
    - Open version 0 script evidence, closed BOM+CRLF UTF-16 ranges, non-BMP UTF-16 offsets
    - Linked @ProtoCls prototype -> concrete body ranges
    - Legitimate external builtin + partial unresolved site, unsupported classdef / script-on-function
    - On-demand lazy resolution with index_workspace=False
    """
    server_repo, stdio_harness, server_package_json = _resolve_server_repo_and_harness()
    fixtures = MatlabContractFixture.NAVIGATION.load(server_repo)["fixtures"]
    outgoing_scripts = fixtures["outgoing_scripts"]
    outgoing_sites = fixtures["outgoing_sites"]

    # 1. All 6 script caller/target baseline cases (each in a fresh harness + directory)
    script_cases = [
        ("bare_first_col", "bare_name", "first_column", False),
        ("bare_one_space", "bare_name", "one_space", False),
        ("bare_comment", "bare_name", "comment", False),
        ("rel_first_col", "relative_name", "first_column", False),
        ("sub_comment", "subfolder_name", "comment", True),
        ("missing_abs", "missing_absolute", "first_column", False),
    ]
    for case_name, caller_key, target_key, is_subfolder in script_cases:
        sc_dir = tmp_path / f"script_{case_name}"
        repo = sc_dir / "repo"
        repo.mkdir(parents=True)
        caller_spec = outgoing_scripts["callers"][caller_key]
        target_spec = outgoing_scripts["variants"][target_key]

        target_rel = "sub/setup.m" if is_subfolder else target_spec["relativePath"]
        target_file = repo / target_rel
        target_file.parent.mkdir(parents=True, exist_ok=True)
        target_file.write_bytes(target_spec["source"].encode("utf-8"))

        if caller_key == "missing_absolute":
            missing_abs = str((repo / "no_such_setup.m").resolve()).replace("\\", "/")
            caller_src = caller_spec["callTemplate"].replace("{MISSING_ABS}", missing_abs)
        else:
            caller_src = caller_spec["source"]
        caller_file = repo / caller_spec["relativePath"]
        caller_file.write_bytes(caller_src.encode("utf-8"))

        files_cfg: list[dict[str, Any]] = [
            {
                "uri": caller_file.as_uri(),
                "source": caller_src,
                "codeInfo": _make_script_code_info([_make_raw_ident(0, 0, "run")]),
                "lifecycleState": "closed",
            },
            {
                "uri": target_file.as_uri(),
                "source": target_spec["source"],
                "lifecycleState": "closed",
            },
        ]
        path_map = {"setup": target_file.as_uri()} if caller_key in ("bare_name", "relative_name") else {}
        ls, stats_path = _launch_paired_navigation_server(
            sc_dir,
            repo_root=repo,
            fixture_payload={
                "workspaceRootUri": repo.as_uri(),
                "indexWorkspace": True,
                "workingDirectory": str(repo),
                "files": files_cfg,
                "pathMap": path_map,
            },
            stdio_harness=stdio_harness,
            server_package_json=server_package_json,
        )
        try:
            ls.start()
            retriever = _make_retriever_for_ls(ls)
            res = retriever.find_outgoing_calls(relative_file_path=caller_spec["relativePath"], caller_kind="script")
            assert res.status == caller_spec["expectedStatus"], f"{case_name}: {res}"
            assert res.caller is not None and res.caller_kind == "script"
            assert res.caller.entity_kind == "file"
            assert res.caller.relative_path == caller_spec["relativePath"]
            assert isinstance(res.caller.source_snapshot.evidence, DiskSourceEvidence)
            if caller_key == "missing_absolute":
                assert len(res.sites) == 1
                assert isinstance(res.sites[0], UnresolvedCallSite)
                assert res.sites[0].issue == caller_spec["expectedIssue"]
            else:
                assert res.caller.source_snapshot.evidence.raw_byte_sha256 == caller_spec["sha256"]
                assert len(res.sites) == 1
                site = res.sites[0]
                assert isinstance(site, ResolvedCallSite)
                exp_r = caller_spec["expectedRange"]
                assert [site.range.start.line, site.range.start.character, site.range.end.line, site.range.end.character] == exp_r
                assert len(site.edges) == 1
                edge = site.edges[0]
                assert isinstance(edge.callee, WorkspaceCallee)
                assert edge.callee.kind == target_spec["expectedTargetKind"]
                assert edge.edge_kind == target_spec["expectedEdgeKind"]
                target_entity = edge.callee.entity
                assert target_entity.entity_kind == "file"
                assert target_entity.id != res.caller.id
                assert target_entity.relative_path.replace("\\", "/") == target_rel
                assert isinstance(target_entity.source_snapshot.evidence, DiskSourceEvidence)
                assert target_entity.source_snapshot.evidence.raw_byte_sha256 == target_spec["sha256"]
        finally:
            ls.stop()
        stats = json.loads(stats_path.read_text(encoding="utf-8"))
        assert stats["rpcCounts"]["matlab/resolveOutgoingCalls"] == 1
        assert stats["outgoingAttempts"] == 1
        assert stats["didOpenUris"] == [], f"Closed script caller {case_name} must never be opened"

    # 2. Named selection, repeated sites, open version 0, closed BOM+CRLF, non-BMP UTF-16,
    #    linked @ProtoCls body, legitimate external builtin + partial, unsupported callers, and index_workspace=False
    for idx_enabled in (True, False):
        sc_dir = tmp_path / f"sites_idx_{idx_enabled}"
        repo = sc_dir / "repo"
        repo.mkdir(parents=True)

        db_spec = outgoing_sites["dbToPower"]
        main_spec = outgoing_sites["mainFn"]
        helper_spec = outgoing_sites["helper"]
        non_bmp_spec = outgoing_sites["nonBmpCaller"]
        bom_spec = outgoing_sites["bomCrlfScript"]
        builtin_spec = outgoing_sites["builtinPartial"]
        proto_cls_spec = outgoing_sites["protoClassdef"]
        proto_body_spec = outgoing_sites["protoBody"]
        unsup_spec = outgoing_sites["unsupportedClass"]

        db_file = repo / db_spec["relativePath"]
        db_file.parent.mkdir(parents=True, exist_ok=True)
        db_file.write_bytes(db_spec["source"].encode("utf-8"))

        main_file = repo / main_spec["relativePath"]
        main_file.write_bytes(main_spec["source"].encode("utf-8"))

        helper_file = repo / helper_spec["relativePath"]
        helper_file.write_bytes(helper_spec["source"].encode("utf-8"))

        non_bmp_file = repo / non_bmp_spec["relativePath"]
        non_bmp_file.write_bytes(non_bmp_spec["source"].encode("utf-8"))

        bom_file = repo / bom_spec["relativePath"]
        bom_raw_bytes = base64.b64decode(bom_spec["rawBytesBase64"])
        bom_file.write_bytes(bom_raw_bytes)

        builtin_file = repo / builtin_spec["relativePath"]
        builtin_file.write_bytes(builtin_spec["source"].encode("utf-8"))

        proto_dir = repo / "@ProtoCls"
        proto_dir.mkdir(parents=True, exist_ok=True)
        proto_cls_file = repo / proto_cls_spec["relativePath"]
        proto_cls_file.write_bytes(proto_cls_spec["source"].encode("utf-8"))
        proto_body_file = repo / proto_body_spec["relativePath"]
        proto_body_file.write_bytes(proto_body_spec["source"].encode("utf-8"))

        unsup_file = repo / unsup_spec["relativePath"]
        unsup_file.write_bytes(unsup_spec["source"].encode("utf-8"))

        open_v0_script = repo / "openV0Script.m"
        open_v0_src = "y = helper(7);\n"
        open_v0_script.write_bytes(open_v0_src.encode("utf-8"))

        base_dir = repo / "@BaseCls"
        base_dir.mkdir(parents=True, exist_ok=True)
        base_file = base_dir / "BaseCls.m"
        base_src = (
            "classdef BaseCls\n    methods\n        function y = compute(obj, x)\n            y = x + 1;\n        end\n    end\nend\n"
        )
        base_file.write_bytes(base_src.encode("utf-8"))

        sub_dir = repo / "@SubCls"
        sub_dir.mkdir(parents=True, exist_ok=True)
        sub_file = sub_dir / "SubCls.m"
        sub_src = (
            "classdef SubCls < BaseCls\n"
            "    methods\n"
            "        function y = compute(obj, x)\n"
            "            y = obj.compute@BaseCls(x);\n"
            "            z = helper(y);\n"
            "            h = @helper;\n"
            "            w = helper(z);\n"
            "            obj.compute(w);\n"
            "            obj.compute(w + 1);\n"
            "            y = w;\n"
            "        end\n"
            "    end\n"
            "end\n"
        )
        sub_file.write_bytes(sub_src.encode("utf-8"))

        ls, stats_path = _launch_paired_navigation_server(
            sc_dir,
            repo_root=repo,
            index_workspace=idx_enabled,
            fixture_payload={
                "workspaceRootUri": repo.as_uri(),
                "indexWorkspace": idx_enabled,
                "builtins": [builtin_spec["expectedBuiltin"]],
                "files": [
                    {
                        "uri": db_file.as_uri(),
                        "source": db_spec["source"],
                        "pkg": db_spec["package"],
                        "lifecycleState": "closed",
                        "lazyOnly": not idx_enabled,
                    },
                    {
                        "uri": main_file.as_uri(),
                        "source": main_spec["source"],
                        "codeInfo": _make_main_fn_code_info(),
                        "lifecycleState": "closed",
                        "lazyOnly": not idx_enabled,
                    },
                    {
                        "uri": helper_file.as_uri(),
                        "source": helper_spec["source"],
                        "lifecycleState": "closed",
                        "lazyOnly": not idx_enabled,
                    },
                    {
                        "uri": non_bmp_file.as_uri(),
                        "source": non_bmp_spec["source"],
                        "codeInfo": _make_non_bmp_caller_code_info(),
                        "lifecycleState": "closed",
                        "lazyOnly": not idx_enabled,
                    },
                    {
                        "uri": bom_file.as_uri(),
                        "source": "y = helper(1);\n",
                        "rawBytesBase64": bom_spec["rawBytesBase64"],
                        "codeInfo": _make_script_code_info(
                            [_make_raw_ident(0, 4, "helper")],
                            var_defs=[_make_raw_ident(0, 0, "y")],
                        ),
                        "lifecycleState": "closed",
                        "lazyOnly": not idx_enabled,
                    },
                    {
                        "uri": builtin_file.as_uri(),
                        "source": builtin_spec["source"],
                        "lifecycleState": "closed",
                        "lazyOnly": not idx_enabled,
                    },
                    {
                        "uri": proto_cls_file.as_uri(),
                        "source": proto_cls_spec["source"],
                        "classDefFolder": proto_dir.as_uri(),
                        "lifecycleState": "closed",
                        "lazyOnly": not idx_enabled,
                    },
                    {
                        "uri": proto_body_file.as_uri(),
                        "source": proto_body_spec["source"],
                        "classDefFolder": proto_dir.as_uri(),
                        "isExternalClassMethod": True,
                        "lifecycleState": "closed",
                        "lazyOnly": not idx_enabled,
                    },
                    {
                        "uri": unsup_file.as_uri(),
                        "source": unsup_spec["source"],
                        "lifecycleState": "closed",
                        "lazyOnly": not idx_enabled,
                    },
                    {
                        "uri": base_file.as_uri(),
                        "source": base_src,
                        "classDefFolder": base_dir.as_uri(),
                        "lifecycleState": "closed",
                        "lazyOnly": not idx_enabled,
                    },
                    {
                        "uri": sub_file.as_uri(),
                        "source": sub_src,
                        "classDefFolder": sub_dir.as_uri(),
                        "lifecycleState": "closed",
                        "lazyOnly": not idx_enabled,
                    },
                    {
                        "uri": open_v0_script.as_uri(),
                        "source": open_v0_src,
                        "lifecycleState": "closed",
                        "lazyOnly": True,
                    },
                ],
                "pathMap": {
                    "aa.dbToPower": db_file.as_uri(),
                    "helper": helper_file.as_uri(),
                    "BaseCls": base_file.as_uri(),
                },
            },
            stdio_harness=stdio_harness,
            server_package_json=server_package_json,
        )
        try:
            ls.start()
            retriever = _make_retriever_for_ls(ls)

            # 2a. Named selection + repeated sites + 3-site localHelper oracle + nested exclusion
            main_res = retriever.find_outgoing_calls(
                relative_file_path=main_spec["relativePath"],
                caller_kind="name",
                name_path="/mainFn",
            )
            assert main_res.status == "complete", main_res
            assert main_res.caller is not None and main_res.caller.name == "mainFn" and main_res.caller.name_path == "mainFn"
            resolved_main = [s for s in main_res.sites if isinstance(s, ResolvedCallSite)]
            # Six sites in line order resolve to callee rows [0, 0, 1, 1, 2, 1]; repeated callees bind the same object.
            assert resolved_main[0].edges[0].callee is resolved_main[1].edges[0].callee
            assert resolved_main[2].edges[0].callee is resolved_main[3].edges[0].callee
            assert resolved_main[0].edges[0].callee is not resolved_main[2].edges[0].callee
            db_sites = [
                s for s in resolved_main if isinstance(s.edges[0].callee, WorkspaceCallee) and s.edges[0].callee.entity.name == "dbToPower"
            ]
            assert len(db_sites) == 2
            db_callee_0 = db_sites[0].edges[0].callee
            db_callee_1 = db_sites[1].edges[0].callee
            assert isinstance(db_callee_0, WorkspaceCallee) and db_callee_1 is db_callee_0
            assert db_callee_0.kind == "function"
            db_target_0 = db_callee_0.entity
            assert isinstance(db_target_0.source_snapshot.evidence, DiskSourceEvidence)
            assert db_target_0.source_snapshot.evidence.raw_byte_sha256 == db_spec["sha256"]

            local_sites = [
                s
                for s in resolved_main
                if isinstance(s.edges[0].callee, WorkspaceCallee) and s.edges[0].callee.entity.name == "localHelper"
            ]
            assert [(s.range.start.line, s.edges[0].edge_kind) for s in local_sites] == [
                (item["line"], item["edgeKind"]) for item in main_spec["expectedLocalHelperSites"]
            ]
            assert all(s.edges[0].callee is local_sites[0].edges[0].callee for s in local_sites)
            assert not any(
                (isinstance(e.callee, ExternalNavigationTarget) and e.callee.qualified_name == "zeros")
                or (isinstance(e.callee, WorkspaceCallee) and e.callee.entity.name == "zeros")
                for s in resolved_main
                for e in s.edges
            ), "Nested function body calls must not leak into outer caller"

            # 2b. Non-BMP UTF-16 offsets
            nb_res = retriever.find_outgoing_calls(
                relative_file_path=non_bmp_spec["relativePath"],
                caller_kind="name",
                name_path="/nonBmpCaller",
            )
            assert nb_res.status == "complete"
            assert len(nb_res.sites) == 1 and isinstance(nb_res.sites[0], ResolvedCallSite)
            nb_r = nb_res.sites[0].range
            assert [nb_r.start.line, nb_r.start.character, nb_r.end.line, nb_r.end.character] == non_bmp_spec["expectedHelperRange"]

            # 2c. Closed BOM+CRLF script
            bom_res = retriever.find_outgoing_calls(relative_file_path=bom_spec["relativePath"], caller_kind="script")
            assert bom_res.status == "complete"
            assert bom_res.caller is not None
            assert isinstance(bom_res.caller.source_snapshot.evidence, DiskSourceEvidence)
            assert bom_res.caller.source_snapshot.evidence.raw_byte_sha256 == bom_spec["rawByteSha256"]
            assert len(bom_res.sites) == 1 and isinstance(bom_res.sites[0], ResolvedCallSite)
            bom_r = bom_res.sites[0].range
            assert [bom_r.start.line, bom_r.start.character, bom_r.end.line, bom_r.end.character] == bom_spec["expectedHelperRange"]

            # 2d. Linked @ProtoCls prototype -> concrete body ranges
            proto_res = retriever.find_outgoing_calls(
                relative_file_path=proto_cls_spec["relativePath"],
                caller_kind="name",
                name_path="ProtoCls/compute",
            )
            assert proto_res.status == "complete", proto_res
            assert proto_res.caller is not None
            assert proto_res.caller.relative_path.replace("\\", "/") == proto_body_spec["relativePath"]
            assert proto_res.prototype is not None
            assert proto_res.prototype.relative_path.replace("\\", "/") == proto_cls_spec["relativePath"]
            assert len(proto_res.sites) == 1 and isinstance(proto_res.sites[0], ResolvedCallSite)
            pr = proto_res.sites[0].range
            assert [pr.start.line, pr.start.character, pr.end.line, pr.end.character] == proto_body_spec["expectedHelperRange"]

            # 2e. Legitimate external builtin + partial unresolved site
            bi_res = retriever.find_outgoing_calls(
                relative_file_path=builtin_spec["relativePath"],
                caller_kind="name",
                name_path="/checkBuiltins",
            )
            assert bi_res.status == builtin_spec["expectedStatus"]
            ext_targets = [
                e.callee
                for s in bi_res.sites
                if isinstance(s, ResolvedCallSite)
                for e in s.edges
                if isinstance(e.callee, ExternalNavigationTarget)
            ]
            assert any(t.qualified_name == builtin_spec["expectedBuiltin"] and t.kind == "builtin" for t in ext_targets)
            unres = [s for s in bi_res.sites if isinstance(s, UnresolvedCallSite)]
            assert any(u.expression == builtin_spec["expectedMissing"] and u.issue == "not_found" for u in unres)

            # 2f. Unsupported classdef and script-request-on-function-file
            cls_res = retriever.find_outgoing_calls(
                relative_file_path=unsup_spec["relativePath"],
                caller_kind="name",
                name_path="UnsupportedCls",
            )
            assert cls_res.status == "unsupported"
            assert cls_res.unsupported_reason and cls_res.unsupported_reason.strip()
            fn_as_script = retriever.find_outgoing_calls(
                relative_file_path=helper_spec["relativePath"],
                caller_kind="script",
            )
            assert fn_as_script.status == "unsupported"
            assert fn_as_script.unsupported_reason and fn_as_script.unsupported_reason.strip()

            # Verify no closed caller was opened before opening openV0Script.m
            stats_before_open = json.loads(stats_path.read_text(encoding="utf-8"))
            assert stats_before_open["didOpenUris"] == []

            # 2g. Open version 0 script evidence
            with ls.open_file("openV0Script.m") as fb:
                assert fb.version == 0
                open_res = retriever.find_outgoing_calls(relative_file_path="openV0Script.m", caller_kind="script")
                assert open_res.status == "complete"
                assert open_res.caller is not None
                assert isinstance(open_res.caller.source_snapshot.evidence, OpenSourceEvidence)
                assert open_res.caller.source_snapshot.evidence.open_version == 0
                assert len(open_res.sites) == 1 and isinstance(open_res.sites[0], ResolvedCallSite)
                open_callee = open_res.sites[0].edges[0].callee
                assert isinstance(open_callee, WorkspaceCallee)
                assert open_callee.entity.name == "helper"

            # 2h. Direct, function-handle, instance-dispatch and superclass_call modes share one row per callee
            sub_res = retriever.find_outgoing_calls(
                relative_file_path="@SubCls/SubCls.m",
                caller_kind="name",
                name_path="SubCls/compute",
            )
            assert sub_res.status == "complete", [s for s in sub_res.sites if isinstance(s, UnresolvedCallSite)]
            sub_sites = [s for s in sub_res.sites if isinstance(s, ResolvedCallSite)]
            (super_site,) = [s for s in sub_sites if s.edges[0].edge_kind == "superclass_call"]
            super_edge = super_site.edges[0]
            assert isinstance(super_edge.callee, WorkspaceCallee)
            assert super_edge.is_virtual_dispatch is False
            assert super_edge.callee.kind == "method"
            assert super_edge.callee.entity.name_path.endswith("BaseCls/compute")

            helper_direct_site, helper_handle_site, helper_repeat_site = [s for s in sub_sites if s.expression in ("helper", "@helper")]
            helper_direct, helper_handle, helper_repeat = (
                helper_direct_site.edges[0],
                helper_handle_site.edges[0],
                helper_repeat_site.edges[0],
            )
            assert isinstance(helper_direct.callee, WorkspaceCallee)
            assert helper_direct.callee is helper_handle.callee
            assert helper_direct.callee is helper_repeat.callee
            assert (helper_direct.edge_kind, helper_direct.is_virtual_dispatch) == ("direct_call", False)
            assert (helper_handle.edge_kind, helper_handle.is_virtual_dispatch) == ("function_handle", False)
            assert (helper_repeat.edge_kind, helper_repeat.is_virtual_dispatch) == ("direct_call", False)

            inst_1, inst_2 = [s.edges[0] for s in sub_sites if s.expression == "obj.compute"]
            assert isinstance(inst_1.callee, WorkspaceCallee)
            assert inst_1.callee is inst_2.callee
            assert inst_1.callee.kind == "method"
            assert (inst_1.edge_kind, inst_1.is_virtual_dispatch) == ("direct_call", True)
            assert (inst_2.edge_kind, inst_2.is_virtual_dispatch) == ("direct_call", True)
        finally:
            ls.stop()


def test_runtime_matlab_outgoing_calls_consistency_and_attempt_budget(tmp_path: pathlib.Path) -> None:
    """
    Paired outgoing-calls consistency and attempt-budget matrix over real framed stdio:
    - Locally rejected path: 0 RPCs, 0 attempts, local ValueError
    - Ordinary lookup & first lazy dependency load: 1 RPC, 1 attempt, correct result
    - Stale script digest, open-version change, lifecycle change: 1 RPC, 1 attempt, terminal ContentModified
    - Replacing a named caller on disk fails with ContentModified on the first attempt.
    - Dependency changes once across all 6 axes (file rev, class membership, path epoch, resolver cache,
      session rev, working directory): 1 RPC, 2 attempts, only fresh evidence survives
    - Dependency changes on both attempts across all 6 axes: 1 RPC (0 client replay), 2 attempts, terminal ContentModified
    - Bound input + dependency change together: 1 RPC, 1 attempt (bound failure takes priority)
    - Resolver error during attempt: 1 RPC, 1 attempt, original error/cause preserved
    """
    server_repo, stdio_harness, server_package_json = _resolve_server_repo_and_harness()
    fixtures = MatlabContractFixture.NAVIGATION.load(server_repo)["fixtures"]
    races = fixtures["outgoing_races"]
    sites_fx = fixtures["outgoing_sites"]

    caller_before = races["callerBefore"]
    caller_after = races["callerAfter"]
    helper_v1 = races["helperV1"]
    helper_v2 = races["helperV2"]
    script_before = races["scriptBefore"]
    script_after = races["scriptAfter"]
    setup_src = "x = 1;\n"

    # 1. Locally rejected path (ignored file) -> 0 RPCs, 0 attempts
    sc_ign = tmp_path / "row1_ignored"
    repo_ign = sc_ign / "repo"
    (repo_ign / "ignored").mkdir(parents=True)
    ign_file = repo_ign / "ignored" / "secret.m"
    ign_file.write_bytes(script_before["source"].encode("utf-8"))
    ls_ign, stats_ign_path = _launch_paired_navigation_server(
        sc_ign,
        repo_root=repo_ign,
        ignored_paths=["ignored"],
        fixture_payload={
            "workspaceRootUri": repo_ign.as_uri(),
            "indexWorkspace": True,
            "files": [{"uri": ign_file.as_uri(), "source": script_before["source"], "lifecycleState": "closed"}],
        },
        stdio_harness=stdio_harness,
        server_package_json=server_package_json,
    )
    try:
        ls_ign.start()
        nav_ign = ls_ign.get_authoritative_navigation()
        with pytest.raises(ValueError):
            nav_ign.resolve_outgoing_calls(nav_ign.bind_name_target("ignored/secret.m", "/secret"))
    finally:
        ls_ign.stop()
    stats_ign = json.loads(stats_ign_path.read_text(encoding="utf-8"))
    assert stats_ign["rpcCounts"].get("matlab/resolveOutgoingCalls", 0) == 0
    assert stats_ign["outgoingAttempts"] == 0

    # 2. Ordinary lookup & first lazy dependency load -> 1 RPC, 1 attempt each, closed caller never opened
    for lazy_mode in (False, True):
        sc_ok = tmp_path / f"row2_ok_lazy_{lazy_mode}"
        repo_ok = sc_ok / "repo"
        repo_ok.mkdir(parents=True)
        cf = repo_ok / caller_before["relativePath"]
        hf = repo_ok / helper_v1["relativePath"]
        cf.write_bytes(caller_before["source"].encode("utf-8"))
        hf.write_bytes(helper_v1["source"].encode("utf-8"))
        ls_ok, stats_ok_path = _launch_paired_navigation_server(
            sc_ok,
            repo_root=repo_ok,
            index_workspace=not lazy_mode,
            fixture_payload={
                "workspaceRootUri": repo_ok.as_uri(),
                "indexWorkspace": not lazy_mode,
                "files": [
                    {"uri": cf.as_uri(), "source": caller_before["source"], "lifecycleState": "closed", "lazyOnly": lazy_mode},
                    {"uri": hf.as_uri(), "source": helper_v1["source"], "lifecycleState": "closed", "lazyOnly": lazy_mode},
                ],
                "pathMap": {"helper": hf.as_uri()},
            },
            stdio_harness=stdio_harness,
            server_package_json=server_package_json,
        )
        try:
            ls_ok.start()
            res_ok = _make_retriever_for_ls(ls_ok).find_outgoing_calls(
                relative_file_path=caller_before["relativePath"],
                caller_kind="name",
                name_path=caller_before["selectorName"],
            )
            assert res_ok.status == "complete"
            assert len(res_ok.sites) == 1 and isinstance(res_ok.sites[0], ResolvedCallSite)
            res_ok_callee = res_ok.sites[0].edges[0].callee
            assert isinstance(res_ok_callee, WorkspaceCallee)
            assert res_ok_callee.entity.source_snapshot.evidence == DiskSourceEvidence(raw_byte_sha256=helper_v1["sha256"])
        finally:
            ls_ok.stop()
        stats_ok = json.loads(stats_ok_path.read_text(encoding="utf-8"))
        assert stats_ok["rpcCounts"]["matlab/resolveOutgoingCalls"] == 1
        assert stats_ok["outgoingAttempts"] == 1
        assert stats_ok["didOpenUris"] == []
        if lazy_mode:
            assert len(stats_ok["lazyIndexedUris"]) >= 1

    # 3a. Stale script digest (bound disk change during attempt) -> 1 RPC, 1 attempt, terminal ContentModified
    # 3b. Open-version change on open script -> 1 RPC, 1 attempt, terminal ContentModified
    # 3c. Lifecycle change (closed script opened mid-attempt) -> 1 RPC, 1 attempt, terminal ContentModified
    for bound_case in ("stale_digest", "open_version", "lifecycle_open"):
        sc_b = tmp_path / f"row3_{bound_case}"
        repo_b = sc_b / "repo"
        repo_b.mkdir(parents=True)
        sf = repo_b / script_before["relativePath"]
        tf = repo_b / "setup.m"
        sf.write_bytes(script_before["source"].encode("utf-8"))
        tf.write_bytes(setup_src.encode("utf-8"))

        if bound_case == "stale_digest":
            mut = {"trigger": "resolvePath", "onCall": 1, "kind": "bound_input_disk", "uri": sf.as_uri(), "source": script_after["source"]}
        elif bound_case == "open_version":
            mut = {
                "trigger": "resolvePath",
                "onCall": 1,
                "kind": "open_document",
                "uri": sf.as_uri(),
                "source": script_after["source"],
                "version": 1,
            }
        else:
            mut = {
                "trigger": "resolvePath",
                "onCall": 1,
                "kind": "lifecycle_open",
                "uri": sf.as_uri(),
                "source": script_before["source"],
                "version": 0,
            }

        ls_b, stats_b_path = _launch_paired_navigation_server(
            sc_b,
            repo_root=repo_b,
            fixture_payload={
                "workspaceRootUri": repo_b.as_uri(),
                "indexWorkspace": True,
                "files": [
                    {
                        "uri": sf.as_uri(),
                        "source": script_before["source"],
                        "codeInfo": _make_script_code_info([_make_raw_ident(0, 0, "run")]),
                        "lifecycleState": "closed",
                    },
                    {"uri": tf.as_uri(), "source": setup_src, "lifecycleState": "closed"},
                ],
                "pathMap": {"setup": tf.as_uri()},
                "mutations": [mut],
            },
            stdio_harness=stdio_harness,
            server_package_json=server_package_json,
        )
        try:
            ls_b.start()
            nav_b = ls_b.get_authoritative_navigation()
            if bound_case == "open_version":
                with ls_b.open_file(script_before["relativePath"]):
                    snap_b, _ = nav_b.capture_source_view(script_before["relativePath"])
                    with pytest.raises(SolidLSPException) as exc_b:
                        nav_b.resolve_outgoing_calls(ScriptTarget(source=snap_b))
            else:
                snap_b, _ = nav_b.capture_source_view(script_before["relativePath"])
                with pytest.raises(SolidLSPException) as exc_b:
                    nav_b.resolve_outgoing_calls(ScriptTarget(source=snap_b))
            assert isinstance(exc_b.value.cause, LSPError)
            assert exc_b.value.cause.code == LSPErrorCodes.ContentModified
        finally:
            ls_b.stop()
        stats_b = json.loads(stats_b_path.read_text(encoding="utf-8"))
        assert stats_b["rpcCounts"]["matlab/resolveOutgoingCalls"] == 1
        assert stats_b["outgoingAttempts"] == 1
        assert len(stats_b["mutationsApplied"]) == 1
        if bound_case != "open_version":
            assert stats_b["didOpenUris"] == []

    # 4. Replace the selected closed caller during analysis.
    sc_rep = tmp_path / "row4_named_replaced"
    repo_rep = sc_rep / "repo"
    repo_rep.mkdir(parents=True)
    cf_rep = repo_rep / caller_before["relativePath"]
    hf_rep = repo_rep / helper_v1["relativePath"]
    cf_rep.write_bytes(caller_before["source"].encode("utf-8"))
    hf_rep.write_bytes(helper_v1["source"].encode("utf-8"))
    ls_rep, stats_rep_path = _launch_paired_navigation_server(
        sc_rep,
        repo_root=repo_rep,
        fixture_payload={
            "workspaceRootUri": repo_rep.as_uri(),
            "indexWorkspace": True,
            "files": [
                {"uri": cf_rep.as_uri(), "source": caller_before["source"], "lifecycleState": "closed"},
                {"uri": hf_rep.as_uri(), "source": helper_v1["source"], "lifecycleState": "closed"},
            ],
            "pathMap": {"helper": hf_rep.as_uri()},
            "mutations": [
                {
                    "trigger": "resolvePath",
                    "onCall": 1,
                    "kind": "disk_file",
                    "uri": cf_rep.as_uri(),
                    "source": caller_after["source"],
                }
            ],
        },
        stdio_harness=stdio_harness,
        server_package_json=server_package_json,
    )
    try:
        ls_rep.start()
        with pytest.raises(SolidLSPException) as exc_rep:
            _make_retriever_for_ls(ls_rep).find_outgoing_calls(
                relative_file_path=caller_before["relativePath"],
                caller_kind="name",
                name_path=caller_before["selectorName"],
            )
        assert isinstance(exc_rep.value.cause, LSPError)
        assert exc_rep.value.cause.code == LSPErrorCodes.ContentModified
    finally:
        ls_rep.stop()
    stats_rep = json.loads(stats_rep_path.read_text(encoding="utf-8"))
    assert stats_rep["rpcCounts"]["matlab/resolveOutgoingCalls"] == 1
    assert stats_rep["outgoingAttempts"] == 1
    assert stats_rep["mutationsApplied"] == ["resolvePath#1:disk_file"]
    assert stats_rep["didOpenUris"] == []

    # 5 & 6. Dependency changes once (1 RPC, 2 attempts, fresh evidence) & twice (1 RPC, 2 attempts, ContentModified)
    #        across all 6 dependency axes: file_revision, class_membership, path_epoch, resolver_cache_epoch,
    #        session_revision, and working_directory (for subfolder run)
    dep_axes = ("file_revision", "class_membership", "path_epoch", "resolver_cache_epoch", "session_revision", "working_directory")
    for repeat_both in (False, True):
        for axis in dep_axes:
            sc_d = tmp_path / f"row{'6' if repeat_both else '5'}_{axis}"
            repo_d = sc_d / "repo"
            repo_d.mkdir(parents=True)

            if axis == "working_directory":
                alt1 = repo_d / "alt_cwd_1"
                alt2 = repo_d / "alt_cwd_2"
                (repo_d / "sub").mkdir(parents=True)
                (alt1 / "sub").mkdir(parents=True)
                (alt2 / "sub").mkdir(parents=True)
                sub_v1 = repo_d / "sub" / "setup.m"
                sub_v2 = alt1 / "sub" / "setup.m"
                sub_v3 = alt2 / "sub" / "setup.m"
                sub_v1_src = "x = 1;\n"
                sub_v2_src = "x = 2;\n"
                sub_v3_src = "x = 3;\n"
                sub_v1.write_bytes(sub_v1_src.encode("utf-8"))
                sub_v2.write_bytes(sub_v2_src.encode("utf-8"))
                sub_v3.write_bytes(sub_v3_src.encode("utf-8"))
                caller_d = repo_d / "caller.m"
                caller_d_src = "run('sub/setup.m')\n"
                caller_d.write_bytes(caller_d_src.encode("utf-8"))
                muts = [{"trigger": "indexFile", "onCall": 1, "kind": "working_directory", "workingDirectory": str(alt1)}]
                if repeat_both:
                    muts.append({"trigger": "indexFile", "onCall": 2, "kind": "working_directory", "workingDirectory": str(alt2)})
                ls_d, stats_d_path = _launch_paired_navigation_server(
                    sc_d,
                    repo_root=repo_d,
                    fixture_payload={
                        "workspaceRootUri": repo_d.as_uri(),
                        "indexWorkspace": True,
                        "workingDirectory": str(repo_d),
                        "files": [
                            {
                                "uri": caller_d.as_uri(),
                                "source": caller_d_src,
                                "codeInfo": _make_script_code_info([_make_raw_ident(0, 0, "run")]),
                                "lifecycleState": "closed",
                            },
                            {"uri": sub_v1.as_uri(), "source": sub_v1_src, "lifecycleState": "closed", "lazyOnly": True},
                            {"uri": sub_v2.as_uri(), "source": sub_v2_src, "lifecycleState": "closed", "lazyOnly": True},
                            {"uri": sub_v3.as_uri(), "source": sub_v3_src, "lifecycleState": "closed", "lazyOnly": True},
                        ],
                        "mutations": muts,
                    },
                    stdio_harness=stdio_harness,
                    server_package_json=server_package_json,
                )
                try:
                    ls_d.start()
                    nav_d = ls_d.get_authoritative_navigation()
                    snap_d, _ = nav_d.capture_source_view("caller.m")
                    if repeat_both:
                        with pytest.raises(SolidLSPException) as exc_d:
                            nav_d.resolve_outgoing_calls(ScriptTarget(source=snap_d))
                        assert isinstance(exc_d.value.cause, LSPError)
                        assert exc_d.value.cause.code == LSPErrorCodes.ContentModified
                    else:
                        res_d = nav_d.resolve_outgoing_calls(ScriptTarget(source=snap_d))
                        assert res_d.status == "complete", res_d
                        assert len(res_d.sites) == 1 and isinstance(res_d.sites[0], ResolvedCallSite)
                        edge_callee = res_d.sites[0].edges[0].callee
                        assert isinstance(edge_callee, WorkspaceCallee)
                        assert edge_callee.entity.relative_path.replace("\\", "/") == "alt_cwd_1/sub/setup.m"
                        assert edge_callee.entity.source_snapshot.evidence == DiskSourceEvidence(
                            raw_byte_sha256=hashlib.sha256(sub_v2_src.encode("utf-8")).hexdigest()
                        )
                finally:
                    ls_d.stop()
                stats_d = json.loads(stats_d_path.read_text(encoding="utf-8"))
                assert stats_d["rpcCounts"]["matlab/resolveOutgoingCalls"] == 1
                assert stats_d["outgoingAttempts"] == 2
                assert len(stats_d["mutationsApplied"]) == (2 if repeat_both else 1)
                assert stats_d["didOpenUris"] == []
                continue

            if axis == "class_membership":
                proto_dir = repo_d / "@ProtoCls"
                proto_dir.mkdir(parents=True)
                p_cls = repo_d / sites_fx["protoClassdef"]["relativePath"]
                p_body = repo_d / sites_fx["protoBody"]["relativePath"]
                p_extra = proto_dir / "extra.m"
                p_extra2 = proto_dir / "extra2.m"
                hf_d = repo_d / helper_v1["relativePath"]
                p_cls.write_bytes(sites_fx["protoClassdef"]["source"].encode("utf-8"))
                p_body.write_bytes(sites_fx["protoBody"]["source"].encode("utf-8"))
                hf_d.write_bytes(helper_v1["source"].encode("utf-8"))
                extra_src = "function extra(obj)\nend\n"
                muts = [
                    {
                        "trigger": "resolvePath",
                        "onCall": 1,
                        "kind": "disk_file",
                        "uri": p_extra.as_uri(),
                        "source": extra_src,
                        "classDefFolder": proto_dir.as_uri(),
                        "isExternalClassMethod": True,
                    }
                ]
                if repeat_both:
                    muts.append(
                        {
                            "trigger": "resolvePath",
                            "onCall": 2,
                            "kind": "disk_file",
                            "uri": p_extra2.as_uri(),
                            "source": extra_src,
                            "classDefFolder": proto_dir.as_uri(),
                            "isExternalClassMethod": True,
                        }
                    )
                ls_d, stats_d_path = _launch_paired_navigation_server(
                    sc_d,
                    repo_root=repo_d,
                    fixture_payload={
                        "workspaceRootUri": repo_d.as_uri(),
                        "indexWorkspace": True,
                        "files": [
                            {
                                "uri": p_cls.as_uri(),
                                "source": sites_fx["protoClassdef"]["source"],
                                "classDefFolder": proto_dir.as_uri(),
                                "lifecycleState": "closed",
                            },
                            {
                                "uri": p_body.as_uri(),
                                "source": sites_fx["protoBody"]["source"],
                                "classDefFolder": proto_dir.as_uri(),
                                "isExternalClassMethod": True,
                                "lifecycleState": "closed",
                            },
                            {"uri": hf_d.as_uri(), "source": helper_v1["source"], "lifecycleState": "closed"},
                        ],
                        "pathMap": {"helper": hf_d.as_uri()},
                        "mutations": muts,
                    },
                    stdio_harness=stdio_harness,
                    server_package_json=server_package_json,
                )
                try:
                    ls_d.start()
                    ret_d = _make_retriever_for_ls(ls_d)
                    if repeat_both:
                        with pytest.raises(SolidLSPException) as exc_d:
                            ret_d.find_outgoing_calls(
                                relative_file_path=sites_fx["protoClassdef"]["relativePath"],
                                caller_kind="name",
                                name_path="ProtoCls/compute",
                            )
                        assert isinstance(exc_d.value.cause, LSPError)
                        assert exc_d.value.cause.code == LSPErrorCodes.ContentModified
                    else:
                        res_d = ret_d.find_outgoing_calls(
                            relative_file_path=sites_fx["protoClassdef"]["relativePath"],
                            caller_kind="name",
                            name_path="ProtoCls/compute",
                        )
                        assert res_d.status == "complete"
                finally:
                    ls_d.stop()
                stats_d = json.loads(stats_d_path.read_text(encoding="utf-8"))
                assert stats_d["rpcCounts"]["matlab/resolveOutgoingCalls"] == 1
                assert stats_d["outgoingAttempts"] == 2
                assert len(stats_d["mutationsApplied"]) == (2 if repeat_both else 1)
                assert stats_d["didOpenUris"] == []
                continue

            # Standard caller -> helper setup for file_revision, path_epoch, resolver_cache_epoch, session_revision
            cf_d = repo_d / caller_before["relativePath"]
            hf_d = repo_d / helper_v1["relativePath"]
            hf_d.write_bytes(helper_v1["source"].encode("utf-8"))

            if axis == "file_revision":
                # Mutate helper.m AFTER it has been read & pinned on resolvePath#1 (during resolvePath#2 for helper2)
                two_call_src = "function y = origFn(x)\n    y = helper(x) + helper2(x);\nend\n"
                helper2_src = "function z = helper2(a)\n    z = a * 2;\nend\n"
                cf_d.write_bytes(two_call_src.encode("utf-8"))
                hf2_d = repo_d / "helper2.m"
                hf2_d.write_bytes(helper2_src.encode("utf-8"))
                mut1: dict[str, Any] = {
                    "trigger": "resolvePath",
                    "onCall": 2,
                    "kind": "disk_file",
                    "uri": hf_d.as_uri(),
                    "source": helper_v2["source"],
                }
                mut2: dict[str, Any] = {
                    "trigger": "resolvePath",
                    "onCall": 4,
                    "kind": "disk_file",
                    "uri": hf_d.as_uri(),
                    "source": "function z = helper(a)\n    z = a + 3;\nend\n",
                }
                files_d = [
                    {"uri": cf_d.as_uri(), "source": two_call_src, "lifecycleState": "closed"},
                    {"uri": hf_d.as_uri(), "source": helper_v1["source"], "lifecycleState": "closed"},
                    {"uri": hf2_d.as_uri(), "source": helper2_src, "lifecycleState": "closed"},
                ]
                path_map_d = {"helper": hf_d.as_uri(), "helper2": hf2_d.as_uri()}
            else:
                cf_d.write_bytes(caller_before["source"].encode("utf-8"))
                files_d = [
                    {"uri": cf_d.as_uri(), "source": caller_before["source"], "lifecycleState": "closed"},
                    {"uri": hf_d.as_uri(), "source": helper_v1["source"], "lifecycleState": "closed"},
                ]
                path_map_d = {"helper": hf_d.as_uri()}
                if axis == "path_epoch":
                    mut1 = {"trigger": "resolvePath", "onCall": 1, "kind": "path_epoch"}
                    mut2 = {"trigger": "resolvePath", "onCall": 2, "kind": "path_epoch"}
                elif axis == "resolver_cache_epoch":
                    mut1 = {"trigger": "resolvePath", "onCall": 1, "kind": "resolver_cache_epoch"}
                    mut2 = {"trigger": "resolvePath", "onCall": 2, "kind": "resolver_cache_epoch"}
                else:
                    mut1 = {"trigger": "resolvePath", "onCall": 1, "kind": "session_change"}
                    mut2 = {"trigger": "resolvePath", "onCall": 2, "kind": "session_change"}

            ls_d, stats_d_path = _launch_paired_navigation_server(
                sc_d,
                repo_root=repo_d,
                fixture_payload={
                    "workspaceRootUri": repo_d.as_uri(),
                    "indexWorkspace": True,
                    "files": files_d,
                    "pathMap": path_map_d,
                    "mutations": [mut1, mut2] if repeat_both else [mut1],
                },
                stdio_harness=stdio_harness,
                server_package_json=server_package_json,
            )
            try:
                ls_d.start()
                ret_d = _make_retriever_for_ls(ls_d)
                if repeat_both:
                    with pytest.raises(SolidLSPException) as exc_d:
                        ret_d.find_outgoing_calls(
                            relative_file_path=caller_before["relativePath"],
                            caller_kind="name",
                            name_path=caller_before["selectorName"],
                        )
                    assert isinstance(exc_d.value.cause, LSPError)
                    assert exc_d.value.cause.code == LSPErrorCodes.ContentModified
                else:
                    res_d = ret_d.find_outgoing_calls(
                        relative_file_path=caller_before["relativePath"],
                        caller_kind="name",
                        name_path=caller_before["selectorName"],
                    )
                    assert res_d.status == "complete"
                    helper_edges = [
                        e
                        for s in res_d.sites
                        if isinstance(s, ResolvedCallSite)
                        for e in s.edges
                        if isinstance(e.callee, WorkspaceCallee) and e.callee.entity.name == "helper"
                    ]
                    assert len(helper_edges) == 1
                    helper_callee = helper_edges[0].callee
                    assert isinstance(helper_callee, WorkspaceCallee)
                    expected_sha = helper_v2["sha256"] if axis == "file_revision" else helper_v1["sha256"]
                    assert helper_callee.entity.source_snapshot.evidence == DiskSourceEvidence(raw_byte_sha256=expected_sha)
            finally:
                ls_d.stop()
            stats_d = json.loads(stats_d_path.read_text(encoding="utf-8"))
            assert stats_d["rpcCounts"]["matlab/resolveOutgoingCalls"] == 1
            assert stats_d["outgoingAttempts"] == 2
            assert len(stats_d["mutationsApplied"]) == (2 if repeat_both else 1)
            assert stats_d["didOpenUris"] == []

    # 7. Bound input and dependency change together -> 1 RPC, 1 attempt (bound failure takes priority)
    sc_both = tmp_path / "row7_bound_plus_dep"
    repo_both = sc_both / "repo"
    repo_both.mkdir(parents=True)
    sf_both = repo_both / script_before["relativePath"]
    tf_both = repo_both / "setup.m"
    sf_both.write_bytes(script_before["source"].encode("utf-8"))
    tf_both.write_bytes(setup_src.encode("utf-8"))
    ls_both, stats_both_path = _launch_paired_navigation_server(
        sc_both,
        repo_root=repo_both,
        fixture_payload={
            "workspaceRootUri": repo_both.as_uri(),
            "indexWorkspace": True,
            "files": [
                {
                    "uri": sf_both.as_uri(),
                    "source": script_before["source"],
                    "codeInfo": _make_script_code_info([_make_raw_ident(0, 0, "run")]),
                    "lifecycleState": "closed",
                },
                {"uri": tf_both.as_uri(), "source": setup_src, "lifecycleState": "closed"},
            ],
            "pathMap": {"setup": tf_both.as_uri()},
            "mutations": [
                {"trigger": "resolvePath", "onCall": 1, "kind": "path_epoch"},
                {
                    "trigger": "resolvePath",
                    "onCall": 1,
                    "kind": "bound_input_disk",
                    "uri": sf_both.as_uri(),
                    "source": script_after["source"],
                },
            ],
        },
        stdio_harness=stdio_harness,
        server_package_json=server_package_json,
    )
    try:
        ls_both.start()
        nav_both = ls_both.get_authoritative_navigation()
        snap_both, _ = nav_both.capture_source_view(script_before["relativePath"])
        with pytest.raises(SolidLSPException) as exc_both:
            nav_both.resolve_outgoing_calls(ScriptTarget(source=snap_both))
        assert isinstance(exc_both.value.cause, LSPError)
        assert exc_both.value.cause.code == LSPErrorCodes.ContentModified
    finally:
        ls_both.stop()
    stats_both = json.loads(stats_both_path.read_text(encoding="utf-8"))
    assert stats_both["rpcCounts"]["matlab/resolveOutgoingCalls"] == 1
    assert stats_both["outgoingAttempts"] == 1, "Bound input drift must terminate immediately without retrying"
    assert len(stats_both["mutationsApplied"]) == 2
    assert stats_both["didOpenUris"] == []

    # 8. Resolver error during attempt -> 1 RPC, 1 attempt, original error and cause preserved
    sc_err = tmp_path / "row8_resolver_error"
    repo_err = sc_err / "repo"
    repo_err.mkdir(parents=True)
    cf_err = repo_err / caller_before["relativePath"]
    hf_err = repo_err / helper_v1["relativePath"]
    cf_err.write_bytes(caller_before["source"].encode("utf-8"))
    hf_err.write_bytes(helper_v1["source"].encode("utf-8"))
    ls_err, stats_err_path = _launch_paired_navigation_server(
        sc_err,
        repo_root=repo_err,
        fixture_payload={
            "workspaceRootUri": repo_err.as_uri(),
            "indexWorkspace": True,
            "files": [
                {"uri": cf_err.as_uri(), "source": caller_before["source"], "lifecycleState": "closed"},
                {"uri": hf_err.as_uri(), "source": helper_v1["source"], "lifecycleState": "closed"},
            ],
            "pathMap": {"helper": hf_err.as_uri()},
            "mutations": [{"trigger": "resolvePath", "onCall": 1, "kind": "path_error", "message": "synthetic resolver boom"}],
        },
        stdio_harness=stdio_harness,
        server_package_json=server_package_json,
    )
    try:
        ls_err.start()
        with pytest.raises(SolidLSPException) as exc_err:
            _make_retriever_for_ls(ls_err).find_outgoing_calls(
                relative_file_path=caller_before["relativePath"],
                caller_kind="name",
                name_path=caller_before["selectorName"],
            )
        assert isinstance(exc_err.value.cause, LSPError)
        assert exc_err.value.cause.code != LSPErrorCodes.ContentModified
        assert "synthetic resolver boom" in str(exc_err.value)
    finally:
        ls_err.stop()
    stats_err = json.loads(stats_err_path.read_text(encoding="utf-8"))
    assert stats_err["rpcCounts"]["matlab/resolveOutgoingCalls"] == 1
    assert stats_err["outgoingAttempts"] == 1
    assert stats_err["mutationsApplied"] == ["resolvePath#1:path_error"]
    assert stats_err["didOpenUris"] == []


@pytest.mark.parametrize(
    ("method", "call"),
    [
        (
            "matlab/definitionWithStatus",
            lambda ls: ls.get_authoritative_navigation().resolve_definition(
                BoundPositionTarget(
                    source=ls.get_authoritative_navigation().capture_source_view("caller.m")[0],
                    position=NavigationPosition(line=1, character=8),
                )
            ),
        ),
        (
            "matlab/referencesWithStatus",
            lambda ls: ls.get_authoritative_navigation().resolve_references(
                BoundNameTarget(
                    source=ls.get_authoritative_navigation().capture_source_view("callee.m")[0],
                    selector=ls.get_authoritative_navigation().parse_named_selector("/callee"),
                )
            ),
        ),
        (
            "matlab/resolveImplementations",
            lambda ls: ls.get_authoritative_navigation().resolve_implementations(
                BoundNameTarget(
                    source=ls.get_authoritative_navigation().capture_source_view("Base.m")[0],
                    selector=ls.get_authoritative_navigation().parse_named_selector("/Base"),
                )
            ),
        ),
        (
            "matlab/resolveOutgoingCalls",
            lambda ls: ls.get_authoritative_navigation().resolve_outgoing_calls(
                BoundNameTarget(
                    source=ls.get_authoritative_navigation().capture_source_view("caller.m")[0],
                    selector=ls.get_authoritative_navigation().parse_named_selector("/caller"),
                )
            ),
        ),
    ],
)
def test_matlab_v36_peer_and_flat_responses_fail_at_protocol_boundary(tmp_path: pathlib.Path, method: str, call: Any) -> None:
    """Reject v36 handshakes, flat v36 entity/source tables, and URI-bearing v37 entities before admission."""
    from solidlsp.language_servers.matlab_language_server import MATLAB_ANALYSIS_PROTOCOL_VERSION, MatlabLanguageServer
    from test.solidlsp.matlab.test_matlab_adapter import (
        _setup_refs_with_status_server,
        _v6_closed_source,
        _v6_symbol_entity,
        _valid_protocol_capabilities,
    )

    ls, server, root = _setup_refs_with_status_server(tmp_path)
    for name, text in (
        ("callee.m", "function y = callee()\n    y = 1;\nend\n"),
        ("caller.m", "function caller()\n    callee();\nend\n"),
        ("Base.m", "classdef Base\nend\n"),
    ):
        (root / name).write_bytes(text.encode("utf-8"))

    def_ent = _v6_symbol_entity("e_def", root / "callee.m", "callee")
    caller_ent = _v6_symbol_entity(
        "e_caller",
        root / "caller.m",
        "caller",
        rng={"start": {"line": 0, "character": 0}, "end": {"line": 2, "character": 3}},
    )
    base_ent = _v6_symbol_entity("e_base", root / "Base.m", "Base", kind=5)
    base_ent["qualifiedName"] = "Base"
    base_ent["declarationRole"] = "definition"

    valid_files: dict[str, list[dict[str, Any]]] = {
        "matlab/definitionWithStatus": [{"revision": _v6_closed_source(root / "callee.m"), "entities": [def_ent]}],
        "matlab/referencesWithStatus": [
            {"revision": _v6_closed_source(root / "callee.m"), "entities": [def_ent], "sites": []},
            {
                "revision": _v6_closed_source(root / "caller.m"),
                "entities": [caller_ent],
                "sites": [
                    {
                        "span": {"start": {"line": 1, "character": 4}, "end": {"line": 1, "character": 10}},
                        "role": "identifier",
                        "ownerId": "e_caller",
                    }
                ],
            },
        ],
        "matlab/resolveImplementations": [{"revision": _v6_closed_source(root / "Base.m"), "entities": [base_ent]}],
        "matlab/resolveOutgoingCalls": [
            {"revision": _v6_closed_source(root / "caller.m"), "entities": [caller_ent]},
            {"revision": _v6_closed_source(root / "callee.m"), "entities": [def_ent]},
        ],
    }
    valid_response: dict[str, dict[str, Any]] = {
        "matlab/definitionWithStatus": {"status": "resolved", "declarationIds": ["e_def"]},
        "matlab/referencesWithStatus": {
            "outcome": "analyzed",
            "limitations": [],
            "targetEntityId": "e_def",
            "symbolScope": "workspace",
            "failedFiles": [],
            "skippedFiles": [],
            "unresolvedCandidates": [],
        },
        "matlab/resolveImplementations": {
            "outcome": "analyzed",
            "limitations": [],
            "target": {"kind": "entity", "entityId": "e_base"},
            "implementationIds": [],
            "failedFiles": [],
            "skippedFiles": [],
            "unresolvedSuperclasses": [],
            "cycles": [],
        },
        "matlab/resolveOutgoingCalls": {
            "outcome": "analyzed",
            "callerId": "e_caller",
            "callerKind": "function",
            "issues": [],
            "callees": [{"kind": "entity", "entityId": "e_def", "targetKind": "function"}],
            "sites": [
                {
                    "range": {"start": {"line": 1, "character": 4}, "end": {"line": 1, "character": 10}},
                    "expression": "callee",
                    "edges": [
                        {
                            "calleeId": 0,
                            "edgeKind": "direct_call",
                            "isVirtualDispatch": False,
                        }
                    ],
                }
            ],
        },
    }

    files = valid_files[method]
    server.send_request.return_value = {**valid_response[method], "files": files}
    call(ls)

    # 1. Exact v36 wire responses and hybrid v36/v37 responses are rejected.
    flat_entities = [{**entity, "uri": group["revision"]["uri"]} for group in files for entity in group["entities"]]
    if method == "matlab/referencesWithStatus":
        v36_payload = {
            **valid_response[method],
            "entities": flat_entities,
            "files": [{"revision": group["revision"], "sites": group["sites"]} for group in files],
        }
    else:
        v36_payload = {
            **valid_response[method],
            "entities": flat_entities,
            "sources": [group["revision"] for group in files],
        }
    for bad_payload in (v36_payload, {**v36_payload, "files": files}):
        server.send_request.return_value = bad_payload
        with pytest.raises(SolidLSPException, match=f"Invalid {method} response"):
            call(ls)

    # 2. A local entity repeating its owning group's URI is rejected under exact v37 keys.
    tainted_files = [
        {
            **group,
            "entities": [{**entity, "uri": group["revision"]["uri"]} for entity in group["entities"]],
        }
        for group in files
    ]
    server.send_request.return_value = {**valid_response[method], "files": tainted_files}
    with pytest.raises(SolidLSPException, match=f"Invalid {method} response: .*disallowed keys \\['uri'\\]"):
        call(ls)

    # 3. v39, mixed, and missing-role site records (even in an ignored file) and duplicate ranges are rejected.
    if method == "matlab/referencesWithStatus":
        ignored_caller = root / "ignored" / "caller.m"
        ignored_caller.parent.mkdir()
        ignored_caller.write_bytes((root / "caller.m").read_bytes())
        ignored_group = {
            "revision": _v6_closed_source(ignored_caller),
            "entities": [caller_ent],
            "sites": files[1]["sites"],
        }
        caller_site = files[1]["sites"][0]
        legacy_site = {**caller_site, "source": "identifier", "isDeclaration": False}
        del legacy_site["role"]
        missing_role_site = {k: v for k, v in caller_site.items() if k != "role"}
        for bad_sites in (
            [legacy_site],
            [{**caller_site, "source": "identifier", "isDeclaration": False}],
            [{**caller_site, "isDeclaration": False}],
            [missing_role_site],
            [caller_site, caller_site],
        ):
            bad_files = [files[0], {**ignored_group, "sites": bad_sites}]
            server.send_request.return_value = {**valid_response[method], "files": bad_files}
            with pytest.raises(SolidLSPException, match=f"Invalid {method} response"):
                call(ls)

    # 4. Legacy candidate records and v50 server prose fail before admission, even for an ignored caller.
    if method == "matlab/referencesWithStatus":
        ignored_caller = root / "ignored" / "candidate.m"
        ignored_caller.parent.mkdir(exist_ok=True)
        ignored_caller.write_bytes(b"function ignoredCandidate()\n    callee();\nend\n")
        cand_range = {"start": {"line": 1, "character": 4}, "end": {"line": 1, "character": 10}}
        for bad_cand in (
            {
                "uri": ignored_caller.as_uri(),
                "range": cand_range,
                "expression": "callee",
                "causeCode": "unverified_reference",
                "reason": "server prose retired in v51",
            },
            {"uri": ignored_caller.as_uri(), "range": cand_range, "expression": "callee"},
            {
                "uri": ignored_caller.as_uri(),
                "range": cand_range,
                "expression": "callee",
                "causeCode": "script_execution",
            },
            {
                "uri": ignored_caller.as_uri(),
                "range": cand_range,
                "expression": "callee",
                "cause": "unverified_reference",
                "causeCode": "unverified_reference",
            },
        ):
            server.send_request.return_value = {
                **valid_response[method],
                "files": files,
                "unresolvedCandidates": [bad_cand],
            }
            with pytest.raises(SolidLSPException, match=f"Invalid {method} response"):
                call(ls)

    # 5. v45 through v55 peers are rejected in both directions; only exact v56 is accepted.
    assert MATLAB_ANALYSIS_PROTOCOL_VERSION == 56
    client_caps = object.__new__(MatlabLanguageServer)._create_base_initialize_params()["capabilities"]
    assert client_caps["experimental"] == {
        "matlabAnalysisProtocol": {"version": 56},
        "matlabReferenceRuns": True,
        "matlabReadLeases": os.name == "nt",
        "matlabReferenceDeltas": os.name == "nt",
    }
    for retired_version in (45, 46, 47, 48, 49, 50, 51, 52, 53, 54, 55):
        with pytest.raises(SolidLSPException, match="expected exact version 56"):
            MatlabLanguageServer._MatlabAnalysisProtocolSession.from_initialize_response(
                {"capabilities": _valid_protocol_capabilities(experimental={"matlabAnalysisProtocol": {"version": retired_version}})},
                index_workspace=True,
            )
    session = MatlabLanguageServer._MatlabAnalysisProtocolSession.from_initialize_response(
        {"capabilities": _valid_protocol_capabilities(experimental={"matlabAnalysisProtocol": {"version": 56}})},
        index_workspace=True,
    )
    assert session.version == 56
    assert not session.reference_runs


def test_matlab_both_hidden_ambiguity_reports_two_hidden_candidates(tmp_path: pathlib.Path) -> None:
    """Keep two excluded local candidates as dropped evidence without exposing their paths or labels."""
    from serena.repl.api.lsp_api import LspApi
    from serena.symbol import DefiningLanguageServerSymbolResult
    from test.solidlsp.matlab.test_matlab_adapter import (
        _start_mock_matlab_server,
        _v6_closed_source,
        _v6_symbol_entity,
    )

    ls, server, _handlers = _start_mock_matlab_server(tmp_path)
    ls.is_ignored_path = lambda rel_path, **_kwargs: str(rel_path).replace("\\", "/").startswith("ignored/")  # type: ignore[method-assign]
    root = tmp_path / "repo"
    hidden_a = root / "ignored" / "pkgA" / "Widget.m"
    hidden_b = root / "ignored" / "pkgB" / "Widget.m"
    hidden_a.parent.mkdir(parents=True)
    hidden_b.parent.mkdir(parents=True)
    hidden_a.write_bytes(b"classdef Widget\nend\n")
    hidden_b.write_bytes(b"classdef Widget\nend\n")
    (root / "main.m").write_bytes(b"classdef main\nend\n")

    server.send_request.return_value = {
        "status": "ambiguous",
        "ambiguityCodes": ["wildcard_import"],
        "candidates": [
            {"kind": "local", "label": "pkgA.Widget", "entityId": "e_a"},
            {"kind": "local", "label": "pkgB.Widget", "entityId": "e_b"},
        ],
        "files": [
            {"revision": _v6_closed_source(hidden_a), "entities": [_v6_symbol_entity("e_a", hidden_a, "Widget", kind=5)]},
            {"revision": _v6_closed_source(hidden_b), "entities": [_v6_symbol_entity("e_b", hidden_b, "Widget", kind=5)]},
        ],
    }
    nav = ls.get_authoritative_navigation()
    snap, _ = nav.capture_source_view("main.m")
    result = nav.resolve_definition(BoundPositionTarget(source=snap, position=NavigationPosition(line=0, character=9)))
    assert result.status == "ambiguous"
    assert result.candidates == ()
    assert [drop.reason for drop in result.dropped_locations] == ["ignored_path", "ignored_path"]

    message = LspApi._format_unresolved_declaration_error(
        DefiningLanguageServerSymbolResult(
            symbol=None,
            status=result.status,
            reason=result.reason,
            candidates=[],
            dropped_locations=list(result.dropped_locations),
        ),
        "main.m",
        0,
        9,
    )
    assert "Project rules hide 2 other candidates." in message
    assert "visible candidate" not in message
    assert "pkgA" not in message and "pkgB" not in message
