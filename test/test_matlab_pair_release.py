"""Release checks that do not require MATLAB or a desktop installation."""

# SPDX-License-Identifier: MIT

import json
from dataclasses import asdict
from pathlib import Path

import pytest

from scripts import stage_matlab_pair as pair
from scripts.probe_matlab_pair import CACHE, check_launch, expected_rename, explain_failure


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
