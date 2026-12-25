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

PAIRED_HARNESS_DIR_ENV = "SERENA_TEST_MATLAB_PAIRED_HARNESS_DIR"

_SOURCE_HARNESS_SPECS: dict[PairedStdioHarness, tuple[str, str]] = {
    "field": ("fieldAnalysisStdioHarness.ts", "startFieldAnalysisStdioHarness"),
    "navigation": ("navigationStdioHarness.ts", "startNavigationStdioHarness"),
    "symbols": ("querySymbolsStdioHarness.ts", "startQuerySymbolsStdioHarness"),
}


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
    """Server checkout and harness entrypoint resolved from the paired-test environment."""

    harness: PairedStdioHarness
    repo: pathlib.Path
    package_json: pathlib.Path
    entrypoint: pathlib.Path

    @property
    def prebuilt(self) -> bool:
        """Whether ``entrypoint`` is a prebuilt CommonJS harness bundle."""
        return self.entrypoint.suffix.lower() == ".cjs"

    @property
    def export_symbol(self) -> str:
        """Exported startup symbol expected from ``entrypoint``."""
        return "startPairedStdioHarness" if self.prebuilt else _SOURCE_HARNESS_SPECS[self.harness][1]

    def write_launcher(self, scenario_dir: pathlib.Path, fixture_payload: dict[str, Any]) -> PairedMatlabLauncher:
        """Write one fixture and its isolated Node launcher for the selected harness."""
        fake_matlab_dir = scenario_dir / "fake_matlab"
        fake_matlab_dir.mkdir(parents=True, exist_ok=True)
        fixture_path = scenario_dir / "fixture.json"
        stats_path = scenario_dir / "stats.json"
        fixture_path.write_text(json.dumps(fixture_payload), encoding="utf-8")

        launcher_path = scenario_dir / f"launch_{self.harness}_stdio_harness.cjs"
        if self.prebuilt:
            launcher_source = (
                "'use strict';\n"
                f"const {{ {self.export_symbol} }} = require({json.dumps(str(self.entrypoint))});\n"
                f"{self.export_symbol}({{\n"
                f"  fixturePath: {json.dumps(str(fixture_path))},\n"
                f"  statsPath: {json.dumps(str(stats_path))},\n"
                "});\n"
            )
        else:
            launcher_source = (
                "'use strict';\n"
                "const { createRequire } = require('node:module');\n"
                f"const serverRequire = createRequire({json.dumps(str(self.package_json))});\n"
                "serverRequire('tsx/cjs');\n"
                f"const {{ {self.export_symbol} }} = serverRequire({json.dumps(str(self.entrypoint))});\n"
                f"{self.export_symbol}({{\n"
                f"  fixturePath: {json.dumps(str(fixture_path))},\n"
                f"  statsPath: {json.dumps(str(stats_path))},\n"
                "});\n"
            )
        launcher_path.write_text(launcher_source, encoding="utf-8")
        return PairedMatlabLauncher(launcher_path=launcher_path, stats_path=stats_path, fake_matlab_dir=fake_matlab_dir)


def resolve_paired_stdio_server(harness: PairedStdioHarness) -> PairedMatlabServer:
    """Resolve the server checkout and focused entrypoint for one paired harness family."""
    script_env = os.environ.get("SERENA_TEST_MATLAB_SERVER_SCRIPT")
    if script_env is None:
        pytest.skip("SERENA_TEST_MATLAB_SERVER_SCRIPT is not set")
    assert script_env.strip() and os.path.isfile(script_env), f"SERENA_TEST_MATLAB_SERVER_SCRIPT does not exist: {script_env!r}"

    server_repo = pathlib.Path(script_env).resolve().parent.parent
    package_json = server_repo / "package.json"
    assert package_json.is_file(), f"Paired MATLAB-language-server package.json missing at {package_json}"
    assert shutil.which("node") is not None, "Node.js must be installed on PATH for paired MATLAB-language-server contract tests"

    # require the matching prebuilt bundle when the gate supplies a harness directory
    prebuilt_dir_env = os.environ.get(PAIRED_HARNESS_DIR_ENV)
    if prebuilt_dir_env is not None:
        assert prebuilt_dir_env.strip(), f"{PAIRED_HARNESS_DIR_ENV} is set but blank: {prebuilt_dir_env!r}"
        bundle_path = pathlib.Path(prebuilt_dir_env).resolve() / f"{harness}.cjs"
        assert bundle_path.is_file(), f"Prebuilt paired MATLAB stdio harness missing at {bundle_path}"
        return PairedMatlabServer(
            harness=harness,
            repo=server_repo,
            package_json=package_json,
            entrypoint=bundle_path,
        )

    # fall back to the focused TypeScript harness directly for ad-hoc pytest runs
    filename, _export_symbol = _SOURCE_HARNESS_SPECS[harness]
    entrypoint = server_repo / "tests" / "helpers" / filename
    if not entrypoint.is_file():
        pytest.skip(f"Paired MATLAB-language-server stdio entry point not found at {entrypoint}")
    return PairedMatlabServer(
        harness=harness,
        repo=server_repo,
        package_json=package_json,
        entrypoint=entrypoint,
    )
