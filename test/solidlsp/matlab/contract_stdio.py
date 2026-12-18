"""Shared launch support for paired MATLAB stdio contract tests."""

# SPDX-License-Identifier: MIT

from __future__ import annotations

import json
import os
import pathlib
import shutil
from dataclasses import dataclass
from typing import Any, Literal

import pytest

from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer
from solidlsp.ls_config import LanguageServerConfig, LanguageServerId
from solidlsp.settings import SolidLSPSettings

PairedStdioHarness = Literal["field", "navigation", "symbols"]


@dataclass(frozen=True, kw_only=True)
class PairedMatlabLauncher:
    """Paths for one isolated harness process."""

    launcher_path: pathlib.Path
    stats_path: pathlib.Path
    fake_matlab_dir: pathlib.Path

    def create_language_server(
        self,
        repo_root: pathlib.Path,
        *,
        index_workspace: bool = True,
        ignored_paths: list[str] | None = None,
        additional_workspace_folders: list[str] | None = None,
        is_project_trusted: bool = True,
    ) -> MatlabLanguageServer:
        """Create the production adapter with the selected test launcher."""
        return MatlabLanguageServer(
            LanguageServerConfig(
                ls_id=LanguageServerId.MATLAB,
                ignored_paths=ignored_paths or [],
                additional_workspace_folders=additional_workspace_folders or [],
                is_project_trusted=is_project_trusted,
            ),
            str(repo_root),
            SolidLSPSettings(
                ls_specific_settings={
                    LanguageServerId.MATLAB: {
                        "server_script": str(self.launcher_path),
                        "matlab_path": str(self.fake_matlab_dir),
                        "index_workspace": index_workspace,
                    }
                }
            ),
        )


@dataclass(frozen=True, kw_only=True)
class PairedMatlabServer:
    """Server checkout and harness choice resolved from the paired-test environment."""

    harness: PairedStdioHarness
    repo: pathlib.Path
    package_json: pathlib.Path
    entrypoint: pathlib.Path

    def write_launcher(self, scenario_dir: pathlib.Path, fixture_payload: dict[str, Any]) -> PairedMatlabLauncher:
        """Write one fixture and its common Node launcher without changing harness-specific data."""
        fake_matlab_dir = scenario_dir / "fake_matlab"
        fake_matlab_dir.mkdir(parents=True, exist_ok=True)
        fixture_path = scenario_dir / "fixture.json"
        stats_path = scenario_dir / "stats.json"
        fixture_path.write_text(json.dumps(fixture_payload), encoding="utf-8")

        launcher_path = scenario_dir / f"launch_{self.harness}_stdio_harness.cjs"
        launcher_source = (
            "'use strict';\n"
            "const { createRequire } = require('node:module');\n"
            f"const serverRequire = createRequire({json.dumps(str(self.package_json))});\n"
            "serverRequire('tsx/cjs');\n"
            f"const {{ startPairedStdioHarness }} = serverRequire({json.dumps(str(self.entrypoint))});\n"
            "startPairedStdioHarness({\n"
            f"  harness: {json.dumps(self.harness)},\n"
            f"  fixturePath: {json.dumps(str(fixture_path))},\n"
            f"  statsPath: {json.dumps(str(stats_path))},\n"
            "});\n"
        )
        launcher_path.write_text(launcher_source, encoding="utf-8")
        return PairedMatlabLauncher(launcher_path=launcher_path, stats_path=stats_path, fake_matlab_dir=fake_matlab_dir)


def resolve_paired_stdio_server(harness: PairedStdioHarness) -> PairedMatlabServer:
    """Resolve the server checkout and shared entrypoint for one paired harness family."""
    script_env = os.environ.get("SERENA_TEST_MATLAB_SERVER_SCRIPT")
    if script_env is None:
        pytest.skip("SERENA_TEST_MATLAB_SERVER_SCRIPT is not set")
    assert script_env.strip() and os.path.isfile(script_env), f"SERENA_TEST_MATLAB_SERVER_SCRIPT does not exist: {script_env!r}"

    server_repo = pathlib.Path(script_env).resolve().parent.parent
    entrypoint = server_repo / "tests" / "helpers" / "pairedStdioHarness.ts"
    if not entrypoint.is_file():
        pytest.skip(f"Paired MATLAB-language-server stdio entry point not found at {entrypoint}")
    package_json = server_repo / "package.json"
    assert package_json.is_file(), f"Paired MATLAB-language-server package.json missing at {package_json}"
    assert shutil.which("node") is not None, "Node.js must be installed on PATH for paired MATLAB-language-server contract tests"
    return PairedMatlabServer(harness=harness, repo=server_repo, package_json=package_json, entrypoint=entrypoint)
