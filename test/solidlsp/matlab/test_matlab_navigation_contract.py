"""Paired cross-repository MATLAB navigation v6 contract tests over real framed JSON-RPC stdio."""

from __future__ import annotations

import json
import os
import pathlib
import shutil
from typing import Any
from unittest.mock import Mock

import pytest

from serena.symbol import LanguageServerSymbolRetriever
from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer
from solidlsp.ls_config import LanguageServerConfig, LanguageServerId
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.lsp_protocol_handler.lsp_types import ErrorCodes, LSPErrorCodes, SymbolKind
from solidlsp.lsp_protocol_handler.server import LSPError
from solidlsp.navigation import BoundPositionTarget, NamedReferenceTarget, NavigationPosition
from solidlsp.settings import SolidLSPSettings
from solidlsp.symbol_source import DiskSourceEvidence, OpenSourceEvidence, StaleSymbolSourceError, SymbolSourceVerifier


def _resolve_server_repo_and_harness() -> tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
    script_env = os.environ.get("SERENA_TEST_MATLAB_SERVER_SCRIPT")
    if script_env is None:
        pytest.skip("SERENA_TEST_MATLAB_SERVER_SCRIPT is not set")
    assert script_env.strip() and os.path.isfile(script_env), f"SERENA_TEST_MATLAB_SERVER_SCRIPT does not exist: {script_env!r}"

    server_repo = pathlib.Path(script_env).resolve().parent.parent
    stdio_harness = server_repo / "tests" / "helpers" / "navigationStdioHarness.ts"
    assert stdio_harness.is_file(), f"Paired navigation stdio harness missing at {stdio_harness}"
    server_package_json = server_repo / "package.json"
    assert server_package_json.is_file(), f"Paired server package.json missing at {server_package_json}"
    assert shutil.which("node") is not None, "Node.js must be installed on PATH for paired navigation contract tests"
    return server_repo, stdio_harness, server_package_json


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
    fake_matlab_dir = scenario_dir / "fake_matlab"
    fake_matlab_dir.mkdir(parents=True, exist_ok=True)
    fixture_path = scenario_dir / "fixture.json"
    stats_path = scenario_dir / "stats.json"
    fixture_path.write_text(json.dumps(fixture_payload), encoding="utf-8")

    launcher_path = scenario_dir / "launch_navigation_stdio_harness.cjs"
    launcher_source = (
        "'use strict';\n"
        "const { createRequire } = require('node:module');\n"
        f"const serverRequire = createRequire({json.dumps(str(server_package_json))});\n"
        "serverRequire('tsx/cjs');\n"
        f"const {{ startNavigationStdioHarness }} = serverRequire({json.dumps(str(stdio_harness))});\n"
        "startNavigationStdioHarness({\n"
        f"  fixturePath: {json.dumps(str(fixture_path))},\n"
        f"  statsPath: {json.dumps(str(stats_path))},\n"
        "});\n"
    )
    launcher_path.write_text(launcher_source, encoding="utf-8")

    ls = MatlabLanguageServer(
        LanguageServerConfig(ls_id=LanguageServerId.MATLAB, ignored_paths=ignored_paths or []),
        str(repo_root),
        SolidLSPSettings(
            ls_specific_settings={
                LanguageServerId.MATLAB: {
                    "server_script": str(launcher_path),
                    "matlab_path": str(fake_matlab_dir),
                    "index_workspace": index_workspace,
                }
            }
        ),
    )
    return ls, stats_path


def test_runtime_matlab_declaration_contract(tmp_path: pathlib.Path) -> None:
    """
    Paired declaration v6 contract over real framed stdio:
    - Real TS producer -> Python materializer with physical entity identity and open/closed evidence
    - Multiple valid struct-field writes survive wire contract and raw-location projection
    - Script file entity with full verified range and body
    - External @Class method preserves physical URI/range and implementation-over-prototype preference
    - Former unbound textDocument/position request shape is strictly rejected with InvalidParams
    """
    server_repo, stdio_harness, server_package_json = _resolve_server_repo_and_harness()
    v6_fixture = json.loads((server_repo / "tests" / "fixtures" / "matlab-navigation-v6.json").read_text(encoding="utf-8"))
    fixtures = v6_fixture["fixtures"]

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
    project.get_language_server_manager_or_raise.return_value = ls_manager
    return LanguageServerSymbolRetriever(project)


def test_runtime_matlab_referencing_symbols_contract(tmp_path: pathlib.Path) -> None:
    """
    Paired referencing-symbols v6 contract over real framed stdio:
    - Named selection executes inside the single matlab/referencesWithStatus RPC (zero querySymbols/documentSymbol preflights)
    - Structured exact/suffix tiebreak, target_not_found, target_ambiguous, and target_incomplete outcomes
    - Selected-target admission refusal raises ValueError (never target_not_found or targetless partial)
    - Target/owner closure, function/section/file owners, recursive self-call with body, and import provenance filtering
    - Unresolved physical owner remains explicit & partial (mapped to UnresolvedReferenceCandidate, never synthetic File)
    - Kind filtering removing all visible references preserves partial status and diagnostic metadata
    - Former unbound textDocument/position/context request shape is rejected with InvalidParams
    """
    server_repo, stdio_harness, server_package_json = _resolve_server_repo_and_harness()
    v6_fixture = json.loads((server_repo / "tests" / "fixtures" / "matlab-navigation-v6.json").read_text(encoding="utf-8"))
    fixtures = v6_fixture["fixtures"]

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
            {"uri": imp_file.as_uri(), "source": rec_imp["usesPkg"]["source"], "lifecycleState": "closed"},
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
        # Because straddle_owner.m has an unresolved physical owner, overall result MUST be partial
        assert refs_res.status == "partial"
        assert refs_res.symbol_scope == "workspace"
        owner_summary = {(r.symbol.name, r.symbol.symbol_kind, r.line) for r in refs_res.references}
        assert ("caller", SymbolKind.Function, 1) in owner_summary
        assert ("Analysis Section", SymbolKind.Module, 2) in owner_summary
        assert ("run_demo", SymbolKind.File, 0) in owner_summary
        # Unresolved owner MUST NOT become a synthetic File ReferenceInSymbol; must appear in unresolved_candidates
        assert all(r.get_relative_path() != "straddle_owner.m" for r in refs_res.references)
        assert any(c.relative_path == "straddle_owner.m" and c.range["start"]["line"] == 1 for c in refs_res.unresolved_candidates)
        # Every confirmed reference retains its committed source snapshot and verified owner body
        for ref in refs_res.references:
            assert ref.source_snapshot is not None
            assert isinstance(ref.source_snapshot.evidence, DiskSourceEvidence)
            assert ref.symbol.symbol_root.get("body") is not None

        # 2. Kind filtering removing ALL visible references MUST still preserve partial status and diagnostics
        filtered_res = retriever.find_referencing_symbols_with_status(
            "callee", "callee.m", include_body=False, include_kinds=[SymbolKind.Class]
        )
        assert filtered_res.references == []
        assert filtered_res.status == "partial"
        assert filtered_res.reason is not None
        assert any(c.relative_path == "straddle_owner.m" for c in filtered_res.unresolved_candidates)

        # 3. Structured exact/suffix tiebreak: suffix "tiebreak" matches outer + nested, exact tiebreak picks outer uniquely
        tb_res = retriever.find_referencing_symbols_with_status("tiebreak", "tiebreak.m", include_body=False)
        assert tb_res.status == "partial" or tb_res.status == "complete"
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

        # 6. Recursive call + import provenance:
        #    include_declaration=False keeps recursive call (with body even when owner == target)
        #    include_imports=False excludes import-only occurrence, include_imports=True includes it with source_kind="import"
        rec_no_imp = nav.resolve_references(
            NamedReferenceTarget(relative_path="+pkg/target.m", selector=nav.parse_named_selector("target")),
            include_declaration=False,
            include_imports=False,
            include_body=True,
        )
        assert any(
            occ.relative_path.replace("\\", "/") == "+pkg/target.m"
            and occ.range.start.line == 2
            and not occ.is_declaration
            and occ.owner is not None
            and occ.owner.name == "target"
            and occ.owner.body is not None
            for occ in rec_no_imp.occurrences
        )
        assert not any(occ.source_kind == "import" for occ in rec_no_imp.occurrences)

        rec_with_imp = nav.resolve_references(
            NamedReferenceTarget(relative_path="+pkg/target.m", selector=nav.parse_named_selector("target")),
            include_declaration=False,
            include_imports=True,
            include_body=False,
        )
        assert any(occ.source_kind == "import" and occ.relative_path == "uses_pkg.m" for occ in rec_with_imp.occurrences)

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
    assert stats["rpcCounts"]["matlab/referencesWithStatus"] == 9


def test_runtime_matlab_navigation_input_revision(tmp_path: pathlib.Path) -> None:
    """
    Paired input-revision v6 contract over real framed stdio:
    - Disk byte mutation replacing `alpha` with `beta_` at the exact same coordinate fails with ContentModified (never returns beta_)
    - Open version mismatch, same-version text digest mismatch, and open-vs-closed lifecycle mismatch fail with ContentModified
    - In-flight bound-input disk change during resolution fails terminally with ContentModified (0 retries, 1 wire RPC)
    - Stale post-response disk mutation causes SymbolSourceVerifier to fail closed with StaleSymbolSourceError
    """
    server_repo, stdio_harness, server_package_json = _resolve_server_repo_and_harness()
    v6_fixture = json.loads((server_repo / "tests" / "fixtures" / "matlab-navigation-v6.json").read_text(encoding="utf-8"))
    stale_fix = v6_fixture["fixtures"]["stale_replacement"]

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
    Paired attempt-budget v6 contract over real framed stdio:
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
