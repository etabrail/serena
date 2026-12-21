"""Release checks that do not require MATLAB or a desktop installation."""

# SPDX-License-Identifier: MIT

import asyncio
import json
from dataclasses import asdict
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from mcp.types import CallToolResult, TextContent

from scripts import stage_matlab_pair as pair
from scripts.probe_matlab_pair import (
    CACHE,
    GROUP,
    INDOOR,
    MULTIPATH_FIXTURE,
    RELEASE_CHECKS,
    SCENARIO_IDENTITY,
    JamDaInventory,
    Probe,
    check_launch,
    complete_field_answer,
    expected_rename,
    explain_failure,
)
from scripts.qualify_matlab_pair import active_profile


def candidate(store: Path, name: str) -> pair.Profile:
    dest = store / "releases" / name
    dest.mkdir(parents=True)
    profile = pair.Profile(
        name,
        str(dest),
        "client",
        "server",
        "serena.exe",
        str(dest / "out/index.js"),
        "node",
        "matlab",
        "R2026b",
        54,
        str(dest / "paired.json"),
    )
    pair.write_json(dest / "profile.json", asdict(profile))
    pair.write_json(
        dest / "paired.json",
        {
            "protocol_version": 54,
            "status": "passed",
            "serena": {"path": str(dest / "serena"), "head_after": "client"},
            "server": {"path": str(dest / "MATLAB-language-server"), "head_after": "server"},
        },
    )
    pair.write_json(dest / "live.json", {"profile": asdict(profile), "status": "passed", "suite": "release"})
    return profile


def test_select_and_rollback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pair, "revision", lambda root: "client" if root.name == "serena" else "server")
    monkeypatch.setattr(pair.subprocess, "check_output", lambda *args, **kwargs: b"")
    candidate(tmp_path, "first")
    second = candidate(tmp_path, "second")
    pair.select(tmp_path, "first")
    pair.select(tmp_path, "second")
    pair.select(tmp_path, "second")
    monkeypatch.setattr(pair.sys, "argv", ["launch.py", "--store", str(tmp_path), "rollback"])
    assert pair.main() == 0
    active = tmp_path / "active.json"
    assert json.loads(active.read_text()) == {"active": "first", "previous": "second"}
    pair.write_json(second.directory / "live.json", {"status": "failed"})
    with pytest.raises(RuntimeError, match="rename trials"):
        pair.select(tmp_path, "second")
    assert json.loads(active.read_text())["active"] == "first"


def test_reject_unverified_revision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    candidate(tmp_path, "trial")
    monkeypatch.setattr(pair, "revision", lambda root: "different")
    with pytest.raises(RuntimeError, match="verified serena"):
        pair.select(tmp_path, "trial")
    assert not (tmp_path / "active.json").exists()


def test_active_profile_follows_the_shared_selector(tmp_path: Path) -> None:
    profiles = [candidate(tmp_path, name) for name in ("previous", "selected")]
    for selected in profiles:
        pair.write_json(tmp_path / "active.json", {"active": selected.name})
        assert active_profile(tmp_path) == selected


def test_release_inventory_matches_current_qualification(tmp_path: Path) -> None:
    for marker, refs, tests in [(None, 13, 58), (MULTIPATH_FIXTURE, 42, 82), (INDOOR, 84, 111)]:
        if marker:
            path = tmp_path / marker
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        inventory = JamDaInventory.for_project(tmp_path)
        assert sum(inventory.references.values()) == refs
        assert inventory.tests == tests

    (tmp_path / GROUP).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / RELEASE_CHECKS).touch()
    for helper, tests, sites in [("", 116, 20), ("function cfg = normalizeLegacyCfoField(cfg)", 118, 21)]:
        (tmp_path / GROUP).write_text(helper, encoding="utf8")
        inventory = JamDaInventory.for_project(tmp_path)
        assert inventory.release_checks and inventory.legacy_cfo == bool(helper)
        assert inventory.references["releaseChecks.m"] == 2
        assert sum(inventory.references.values()) == 86
        assert inventory.tests == tests
        assert inventory.power_sites == sites
        assert inventory.workspace_calls == 10

    (tmp_path / GROUP).write_text("", encoding="utf8")
    identity = tmp_path / SCENARIO_IDENTITY
    identity.parent.mkdir(parents=True, exist_ok=True)
    identity.touch()
    v4 = JamDaInventory.for_project(tmp_path)
    assert v4.scenario_v4 and not v4.legacy_cfo
    assert sum(v4.references.values()) == 90
    assert (v4.workspace_calls, v4.tests, v4.power_sites) == (5, 118, 21)


def test_budgeted_field_answers_preserve_coverage() -> None:
    label = "Field-path usage counts per file:\n"
    body = '{"status":"complete","unresolved_candidate_count":0}'
    assert complete_field_answer(label + body)
    assert complete_field_answer(body)
    assert complete_field_answer("complete fields=333 unresolved=0")
    assert not complete_field_answer(label + '{"status":"partial","unresolved_candidate_count":1}')
    assert not complete_field_answer("WARNING: partial\n" + body)


def test_check_active_launch(tmp_path: Path) -> None:
    profile = candidate(tmp_path, "current")
    launch = {"module": str(profile.directory / "serena/src/adapter.py"), "node": "node", "server": profile.server_script, "requested": 54}
    project = tmp_path / "example"
    negotiated = {"project": str(project), "matlab": "matlab", "accepted": 54, "index_workspace": True}
    log = f"MATLAB launch {json.dumps(launch)}\nMATLAB negotiated {json.dumps(negotiated)}"
    assert check_launch(log, profile, project)["accepted"] == 54
    with pytest.raises(RuntimeError, match="accepted"):
        check_launch(log.replace('"accepted": 54', '"accepted": 52'), profile, project)
    with pytest.raises(RuntimeError, match="project"):
        check_launch(log, profile, tmp_path / "other")


def test_failure_reports() -> None:
    error = ExceptionGroup("session", [RuntimeError("wrong source")])
    assert explain_failure("", error) == "trial: wrong source"
    assert explain_failure("Cannot find module './MatlabCommunicationManager'", error).startswith("module load:")
    message = "Connected MATLAB language server returned unsupported experimental.matlabAnalysisProtocol version 52"
    assert explain_failure(message, error).startswith("protocol mismatch:")


def test_reviewed_local_edit_preserves_other_files() -> None:
    original = {CACHE: b"findKeyIndex()\r\nfindKeyIndex()\r\nfunction findKeyIndex()", "README.md": b"findKeyIndex"}
    expected = expected_rename(original, local=True)
    assert expected == {CACHE: b"locateCacheKey()\r\nlocateCacheKey()\r\nfunction locateCacheKey()", "README.md": b"findKeyIndex"}
    assert b"findKeyIndex" in original[CACHE]


def test_partial_workspace_and_file_lookup() -> None:
    warning = "WARNING: Symbol results are partial (scope: workspace) Workspace indexing timed out."
    session = Mock()

    def reply(text: str) -> CallToolResult:
        return CallToolResult(content=[TextContent(type="text", text=text)])

    session.call_tool = AsyncMock(side_effect=[reply(warning + "\n[]"), reply(json.dumps([{"relative_path": CACHE}]))])
    probe = Probe(session, "tools", {"operations": []})
    with pytest.raises(RuntimeError, match="Workspace indexing timed out"):
        asyncio.run(probe.find("aa.internal.cache", CACHE))
    asyncio.run(probe.find("aa.internal.cache", CACHE, "file"))
    first, second = probe.record["operations"]
    assert first["coverage"] == "partial" and first["warning"] == warning
    assert "confirmed" not in first
    assert second["coverage"] == "complete" and second["scope"] == second["resolved_file"] == CACHE
