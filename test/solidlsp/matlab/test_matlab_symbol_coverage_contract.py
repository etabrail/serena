"""Paired MATLAB symbol queries with diagnostics in multiple workspace folders."""

# SPDX-License-Identifier: MIT

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from collections import Counter
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from serena.repl.api.lsp_api import LspApi, LspSymbolCollection
from solidlsp.language_servers.matlab_language_server import MATLAB_ANALYSIS_PROTOCOL_VERSION, MatlabLanguageServer
from solidlsp.ls import SymbolQuery, SymbolQueryAllSelector
from solidlsp.ls_config import LanguageServerConfig, LanguageServerId
from solidlsp.ls_utils import PathUtils
from solidlsp.settings import SolidLSPSettings
from test.solidlsp.matlab.contract_stdio import resolve_paired_stdio_server
from test.solidlsp.matlab.test_matlab_navigation_contract import _make_script_code_info


def _find_symbol(root: Path, extra: Path, fixture: dict[str, Any]) -> LspSymbolCollection:
    """Run the workspace query through the server catalog and Serena's public symbol API."""
    script = os.environ.get("SERENA_TEST_MATLAB_SERVER_SCRIPT")
    if script is None:
        pytest.skip("SERENA_TEST_MATLAB_SERVER_SCRIPT is not set")
    server_repo = Path(script).resolve().parent.parent
    harness = server_repo / "tests" / "helpers" / "querySymbolsHarness.ts"
    tsx = server_repo / "node_modules" / "tsx" / "dist" / "cli.mjs"

    # route the adapter's request to the catalog with a controlled workspace index
    def send_request(method: str, params: dict[str, Any]) -> dict[str, Any]:
        assert method == "matlab/querySymbols"
        query = {"op": "query", "params": params}
        process = subprocess.run(
            ["node", str(tsx), str(harness)],
            input=f"{json.dumps(fixture)}\n{json.dumps(query)}\n",
            cwd=server_repo,
            capture_output=True,
            encoding="utf-8",
            timeout=30,
            check=True,
        )
        init, answer = map(json.loads, process.stdout.splitlines())
        assert init["ok"], init
        assert answer["ok"], answer
        return answer["result"]

    # the nested workspace shares the repository root for anchored ignore rules
    ls = MatlabLanguageServer(
        LanguageServerConfig(
            ls_id=LanguageServerId.MATLAB,
            workspace_folders=["src", "."],
            ignored_paths=["/generated/**"],
            additional_workspace_folders=[str(extra)],
        ),
        str(root),
        SolidLSPSettings(
            solidlsp_dir=str(root.parent / "solidlsp"),
            project_data_path=str(root.parent / "data"),
            ls_specific_settings={LanguageServerId.MATLAB: {"server_script": script, "matlab_path": str(root.parent)}},
        ),
    )
    ls.server_started = True
    ls._protocol_session = ls._MatlabAnalysisProtocolSession(version=MATLAB_ANALYSIS_PROTOCOL_VERSION, index_workspace=True)
    ls.server = Mock()
    ls.server.send_request.side_effect = send_request
    agent = Mock()
    project = agent.get_active_project_or_raise.return_value
    project.project_root = str(root)
    project.get_language_server_manager_or_raise.return_value.iter_language_servers.return_value = [ls]
    agent.serena_config.default_max_tool_answer_chars = 10_000
    return LspApi(agent).find_symbol("Healthy")


@pytest.mark.parametrize(
    ("failed", "skipped", "discovery"),
    [
        pytest.param(("deps/hiddenA.m", "deps/hiddenB.m"), (), False, id="failed"),
        pytest.param((), ("deps/hiddenA.m", "deps/hiddenB.m"), False, id="skipped"),
        pytest.param(
            ("repo/local.m", "deps/hiddenA.m"), ("repo/src/generated/large.m", "deps/hiddenB.m", "deps/hiddenC.m"), True, id="mixed"
        ),
        pytest.param((), (), True, id="discovery"),
    ],
)
def test_runtime_matlab_symbol_coverage(tmp_path: Path, failed: tuple[str, ...], skipped: tuple[str, ...], discovery: bool) -> None:
    """Count all affected files once and retain a healthy match without disclosing rejected paths."""
    # index one verified script section alongside the diagnostics
    root = tmp_path / "repo"
    extra = tmp_path / "deps"
    (root / "src" / "generated").mkdir(parents=True)
    extra.mkdir()
    source = "%% Healthy\nx = 1;\n"
    script = root / "example.m"
    script.write_bytes(source.encode())
    code_info = _make_script_code_info([])
    code_info["sections"] = [{"name": "Healthy", "range": [0, 0, 1, 6], "isExplicit": True}]
    for name in (*failed, *skipped):
        (tmp_path / name).write_bytes(b"x = 1;\n")
    fixture = {
        "op": "init",
        "workspaceFolderUris": [(root / "src").as_uri(), root.as_uri(), extra.as_uri()],
        "files": [
            {
                "uri": script.as_uri(),
                "codeInfo": code_info,
                "normalizedSourceText": source,
                "rawByteSha256": hashlib.sha256(source.encode()).hexdigest(),
            }
        ],
        "failedFiles": [(tmp_path / name).as_uri() for name in failed],
        "skippedFiles": [(tmp_path / name).as_uri() for name in skipped],
    }
    if discovery:
        fixture["discoveryError"] = f"Skipped symbolic link {extra / 'hiddenLink'} during MATLAB workspace discovery"
    result = _find_symbol(root, extra, fixture)

    # check the admitted symbols, paths and path-free diagnostic counts after aggregation
    assert [(symbol.name, symbol.relative_path) for symbol in result.symbols] == [("Healthy", "example.m")]
    assert result.query_result is not None
    coverage = result.query_result.coverage
    assert coverage.status == "partial"
    assert coverage.limitations == (("workspace_discovery",) if discovery else ())
    assert (coverage.failed_count, coverage.skipped_count) == (len(failed), len(skipped))
    assert coverage.failed_files == tuple(str(Path(name).relative_to("repo")) for name in failed if name.startswith("repo/"))
    assert coverage.skipped_files == tuple(str(Path(name).relative_to("repo")) for name in skipped if name.startswith("repo/"))
    excluded = Counter(
        category for category, names in (("failed_files", failed), ("skipped_files", skipped)) for name in names if name.startswith("deps/")
    )
    assert Counter(item.kind for item in coverage.dropped_diagnostics) == excluded
    assert all(item.reason == "outside_repository" for item in coverage.dropped_diagnostics)

    # check the warning as displayed to the caller
    rendered = result.represent()
    assert "Healthy" in rendered
    assert "hidden" not in rendered
    assert rendered.count("WARNING: Symbol results are partial") == 1
    assert rendered.count("Workspace discovery was incomplete.") == int(discovery)
    assert rendered.lower().count("failed") == int(bool(failed))
    assert rendered.lower().count("skipped") == int(bool(skipped))
    for label, total in (("failed_files", len(failed)), ("skipped_files", len(skipped)), ("excluded_diagnostics", sum(excluded.values()))):
        assert rendered.count(f"{label}=") == int(total > 0)
        if total:
            assert f"{label}={total}" in rendered


def test_matlab_workspace_preserves_file_and_exclusion_order(tmp_path: Path) -> None:
    """Keep wire order across mixed results and apply project ignore rules."""
    root = tmp_path / "repo"
    root.mkdir()
    (tmp_path / "index.js").touch()
    ls = MatlabLanguageServer(
        LanguageServerConfig(ls_id=LanguageServerId.MATLAB, ignored_paths=["skip*.m"]),
        str(root),
        SolidLSPSettings(
            solidlsp_dir=str(tmp_path / "solidlsp"),
            project_data_path=str(tmp_path / "data"),
            ls_specific_settings={LanguageServerId.MATLAB: {"server_script": str(tmp_path / "index.js"), "matlab_path": str(tmp_path)}},
        ),
    )
    ls.server_started = True
    ls._protocol_session = ls._MatlabAnalysisProtocolSession(version=MATLAB_ANALYSIS_PROTOCOL_VERSION, index_workspace=True)
    ls.server = Mock()

    # interleave ignored and admitted files in reverse lexical order
    span = {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 3}}
    files: list[dict[str, Any]] = []
    for i in reversed(range(67)):
        name = f"skip{i}" if i % 3 == 0 else f"keep{i}"
        path = root / f"{name}.m"
        path.write_text("%% Section", encoding="utf-8")
        revision = {"uri": path.as_uri(), "lifecycleState": "open", "openVersion": 1, "textUtf8Sha256": "a" * 64}
        symbol = {"name": name, "namePath": name, "id": name, "kind": 2, "containerName": "", "range": span, "selectionRange": span}
        files.append({"revision": revision, "symbols": [symbol]})
    ids = [file["symbols"][0]["id"] for file in files]
    ls.server.send_request.return_value = {
        "outcome": "analyzed",
        "scopeKind": "workspace",
        "view": "logical",
        "matchedRootIds": ids,
        "files": files,
        "failedFiles": [],
        "skippedFiles": [],
        "limitations": [],
    }

    result = ls.request_symbol_query(SymbolQuery(scope_kind="workspace", selector=SymbolQueryAllSelector()))
    expected = [name for name in ids if name.startswith("keep")]
    assert result.matched_root_ids == expected
    assert [file.snapshot.relative_path for file in result.files] == [f"{name}.m" for name in expected]
    assert [(drop.path, drop.reason) for drop in result.coverage.dropped_locations] == [
        (f"{name}.m", "ignored_path") for name in ids if name.startswith("skip")
    ]


def test_runtime_matlab_non_m_file_query_unsupported(tmp_path: Path) -> None:
    """Reject .mlx and .mlapp file overviews over framed stdio without disk indexing or degrading .m queries."""
    paired_server = resolve_paired_stdio_server("symbols")

    root = tmp_path / "repo"
    root.mkdir()
    source = "%% Healthy\nx = 1;\n"
    m_file = root / "healthy.m"
    m_file.write_bytes(source.encode("utf-8"))
    (root / "notebook.mlx").write_bytes(b"PK\x03\x04fake-mlx-payload")
    (root / "designer.mlapp").write_bytes(b"PK\x03\x04fake-mlapp-payload")

    digest = hashlib.sha256(source.encode("utf-8")).hexdigest()
    code_info = _make_script_code_info([])
    code_info["sections"] = [{"name": "Healthy", "range": [0, 0, 1, 6], "isExplicit": True}]
    snapshot = {"codeInfo": code_info, "normalizedSourceText": source, "rawByteSha256": digest}
    launcher = paired_server.write_launcher(
        tmp_path,
        {
            "workspaceRootUri": root.as_uri(),
            "indexWorkspace": False,
            "file": {"uri": m_file.as_uri(), "initial": snapshot, "current": snapshot},
            "indexResults": ["ok"],
            "defaultIndexResult": "ok",
        },
    )
    ls = launcher.create_language_server(root, index_workspace=False)

    agent = Mock()
    project = agent.get_active_project_or_raise.return_value
    project.project_root = str(root)
    ls_manager = project.get_language_server_manager_or_raise.return_value
    ls_manager.get_language_server.return_value = ls
    ls_manager.iter_language_servers.return_value = [ls]
    agent.serena_config.default_max_tool_answer_chars = 10_000
    api = LspApi(agent)

    try:
        ls.start()

        # query both non-.m files on one persistent server without triggering disk indexing
        for rel_path in ("notebook.mlx", "designer.mlapp"):
            overview = api.get_symbols_overview(rel_path)
            assert overview.symbols == []
            assert overview.query_result is not None
            assert overview.query_result.coverage.status == "unsupported"
            assert overview.query_result.coverage.unsupported_codes == ("not_indexed",)
            assert "The requested file is not in the index." in overview.represent()

        mid_stats = json.loads(launcher.stats_path.read_text(encoding="utf-8"))
        assert mid_stats["queryRequestCount"] == 2
        assert mid_stats["indexRefreshes"] == []

        # verify the same live server still serves a subsequent .m file overview cleanly
        healthy = api.get_symbols_overview("healthy.m")
        assert healthy.query_result is not None
        assert healthy.query_result.coverage.status == "complete"
        assert [symbol.name for symbol in healthy.symbols] == ["Healthy"]

        final_stats = json.loads(launcher.stats_path.read_text(encoding="utf-8"))
        assert final_stats["queryRequestCount"] == 3
        assert len(final_stats["indexRefreshes"]) == 1
        assert final_stats["indexRefreshes"][0]["status"] == "ok"
        assert Path(PathUtils.uri_to_path(final_stats["indexRefreshes"][0]["uri"])).resolve() == m_file.resolve()
    finally:
        ls.stop()
