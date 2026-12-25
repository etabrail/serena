"""Release checks that do not require MATLAB or a desktop installation."""

# SPDX-License-Identifier: MIT

import asyncio
import hashlib
import json
import os
import stat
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
from scripts.qualify_matlab_pair import active_profile, development_profile


def candidate(store: Path, name: str) -> pair.Profile:
    dest = store / "releases" / name
    dest.mkdir(parents=True)
    server_script = dest / "out/index.js"
    server_script.parent.mkdir(parents=True, exist_ok=True)
    bundle_bytes = b"console.log('stub-server');\n"
    server_script.write_bytes(bundle_bytes)
    bundle_sha = hashlib.sha256(bundle_bytes).hexdigest()
    profile = pair.Profile(
        name,
        str(dest),
        "client",
        "server",
        "serena.exe",
        str(server_script),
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
            "serena": {
                "path": str(dest / "serena"),
                "head_before": "client",
                "head_after": "client",
                "clean_before": True,
                "clean_after": True,
            },
            "server": {
                "path": str(dest / "MATLAB-language-server"),
                "head_before": "server",
                "head_after": "server",
                "clean_before": True,
                "clean_after": True,
            },
            "bundle": {
                "path": str(server_script),
                "sha256_before": bundle_sha,
                "sha256_after": bundle_sha,
                "unchanged": True,
            },
        },
    )
    pair.write_json(
        dest / "live.json",
        {
            "profile": asdict(profile),
            "status": "passed",
            "suite": "release",
            "runs": [
                {"interface": "tools", "status": "passed"},
                {"interface": "REPL", "status": "passed"},
            ],
        },
    )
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
    prof = candidate(tmp_path, "trial")
    monkeypatch.setattr(pair, "revision", lambda root: "different")
    with pytest.raises(RuntimeError, match="verified serena"):
        pair.select(tmp_path, "trial")
    assert not (tmp_path / "active.json").exists()

    # tampered bundle fails select even when checkouts match
    monkeypatch.setattr(pair, "revision", lambda root: "client" if root.name == "serena" else "server")
    monkeypatch.setattr(pair.subprocess, "check_output", lambda *args, **kwargs: b"")
    Path(prof.server_script).write_bytes(b"tampered();\n")
    with pytest.raises(RuntimeError, match="SHA-256"):
        pair.select(tmp_path, "trial")
    assert not (tmp_path / "active.json").exists()

    # forged profile pointing root/receipt to another release fails select
    good = candidate(tmp_path, "good")
    forged_dir = tmp_path / "releases" / "forged"
    forged_dir.mkdir(parents=True)
    pair.write_json(forged_dir / "profile.json", asdict(good))
    with pytest.raises(RuntimeError, match="does not match release"):
        pair.select(tmp_path, "forged")
    assert not (tmp_path / "active.json").exists()


def test_active_profile_follows_the_shared_selector(tmp_path: Path) -> None:
    profiles = [candidate(tmp_path, name) for name in ("previous", "selected")]
    for selected in profiles:
        pair.write_json(tmp_path / "active.json", {"active": selected.name})
        assert active_profile(tmp_path) == selected


def test_development_profile_reads_server_protocol_version(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = candidate(tmp_path / "store", "r17-v54")
    workspace = tmp_path / "wrk"
    client = workspace / "serena"
    server = workspace / "MATLAB-language-server"
    fixture = server / "tests" / "fixtures" / "matlab-navigation.json"
    client.mkdir(parents=True)
    fixture.parent.mkdir(parents=True)
    fixture.write_text(json.dumps({"protocolVersion": 55}), encoding="utf-8")
    monkeypatch.setattr(
        "scripts.qualify_matlab_pair.revision",
        lambda repo: "client-dev" if repo == client.resolve() else "server-dev",
    )

    dev = development_profile(server, base, client=client)

    assert dev.name == "development"
    assert dev.protocol == 55
    assert dev.serena == "client-dev"
    assert dev.server == "server-dev"
    assert dev.launcher == str(pair.venv_executable(client.resolve() / ".venv", "serena"))
    assert dev.server_script == str(server.resolve() / "out/index.js")
    assert dev.receipt == ""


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


def _set_profile_mtime(store: Path, name: str, timestamp: float) -> None:
    target = store / "releases" / name / "profile.json"
    if not target.exists():
        target = store / "releases" / name
    os.utime(target, (timestamp, timestamp))


def test_list_reports_roles_verification_states_and_sizes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # create releases covering all verification states in known chronological order
    candidate(tmp_path, "r1-v54")
    _set_profile_mtime(tmp_path, "r1-v54", 1_700_000_100)

    paired_only = candidate(tmp_path, "r2-v54")
    (paired_only.directory / "live.json").unlink()
    _set_profile_mtime(tmp_path, "r2-v54", 1_700_000_200)

    staged = candidate(tmp_path, "r3-v54")
    (staged.directory / "paired.json").unlink()
    (staged.directory / "live.json").unlink()
    _set_profile_mtime(tmp_path, "r3-v54", 1_700_000_300)

    incomplete_dir = tmp_path / "releases" / "r4-broken"
    incomplete_dir.mkdir(parents=True)
    (incomplete_dir / "payload.bin").write_bytes(b"x" * 2048)
    _set_profile_mtime(tmp_path, "r4-broken", 1_700_000_400)

    candidate(tmp_path, "r5-v54")
    _set_profile_mtime(tmp_path, "r5-v54", 1_700_000_500)

    pair.write_json(tmp_path / "active.json", {"active": "r5-v54", "previous": "r1-v54"})

    monkeypatch.setattr(pair.sys, "argv", ["stage_matlab_pair.py", "--store", str(tmp_path), "list", "--sizes", "--json"])
    assert pair.main() == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["active"] == "r5-v54"
    assert payload["previous"] == "r1-v54"
    by_name = {entry["name"]: entry for entry in payload["releases"]}
    assert [entry["name"] for entry in payload["releases"]] == ["r5-v54", "r4-broken", "r3-v54", "r2-v54", "r1-v54"]
    assert by_name["r5-v54"]["role"] == "active" and by_name["r5-v54"]["verification"] == "verified"
    assert by_name["r1-v54"]["role"] == "previous" and by_name["r1-v54"]["verification"] == "verified"
    assert by_name["r2-v54"]["verification"] == "paired-only"
    assert by_name["r3-v54"]["verification"] == "staged"
    assert by_name["r4-broken"]["verification"] == "incomplete" and by_name["r4-broken"]["size_bytes"] == 2048


def test_prune_protects_active_previous_pins_and_handles_readonly_files(tmp_path: Path) -> None:
    for idx, name in enumerate(["r1-v54", "r2-v54", "r3-v54", "r4-v54", "r5-v54"], start=1):
        prof = candidate(tmp_path, name)
        git_obj = prof.directory / "serena" / ".git" / "objects" / "pack" / "sample.pack"
        git_obj.parent.mkdir(parents=True, exist_ok=True)
        git_obj.write_bytes(b"packdata" * 128)
        os.chmod(git_obj, stat.S_IREAD)
        _set_profile_mtime(tmp_path, name, 1_700_000_000 + idx * 100)

    # active is newest, previous is oldest (must remain protected even with keep=0)
    pair.write_json(tmp_path / "active.json", {"active": "r5-v54", "previous": "r1-v54"})
    store = pair.ReleaseStore(tmp_path)

    # dry-run keeps newest 2 + previous and touches nothing on disk
    dry = store.prune(keep=2, dry_run=True, include_sizes=True)
    assert dry.dry_run is True
    assert [r.name for r in dry.kept] == ["r5-v54", "r4-v54", "r1-v54"]
    assert [r.name for r in dry.removable] == ["r3-v54", "r2-v54"]
    assert dry.removed == ()
    assert dry.reclaimed_bytes is not None and dry.reclaimed_bytes > 0
    assert (tmp_path / "releases" / "r2-v54").exists()

    # actual prune with keep=0 and explicit pin removes only unpinned non-protected releases including read-only files
    result = store.prune(keep=0, keep_releases=["r3-v54"], dry_run=False, include_sizes=True)
    assert result.failures == ()
    assert [r.name for r in result.kept] == ["r5-v54", "r3-v54", "r1-v54"]
    assert [r.name for r in result.removed] == ["r4-v54", "r2-v54"]
    assert sorted(p.name for p in (tmp_path / "releases").iterdir()) == ["r1-v54", "r3-v54", "r5-v54"]


def test_prune_fails_closed_on_corrupt_selector_or_invalid_options(tmp_path: Path) -> None:
    candidate(tmp_path, "r1-v54")
    (tmp_path / "active.json").write_text("{corrupt", encoding="utf-8")
    store = pair.ReleaseStore(tmp_path)

    with pytest.raises(RuntimeError, match="Cannot read selector"):
        store.prune(keep=0)
    assert (tmp_path / "releases" / "r1-v54").exists()

    pair.write_json(tmp_path / "active.json", {"active": "r1-v54", "previous": None})
    with pytest.raises(ValueError, match="non-negative"):
        store.prune(keep=-1)
    with pytest.raises(ValueError, match="does not exist"):
        store.prune(keep=0, keep_releases=["r99-v54"])
    assert (tmp_path / "releases" / "r1-v54").exists()


def test_prune_ignores_stray_files_and_symlinks(tmp_path: Path) -> None:
    candidate(tmp_path, "r1-v54")
    _set_profile_mtime(tmp_path, "r1-v54", 1_700_000_100)
    candidate(tmp_path, "r2-v54")
    _set_profile_mtime(tmp_path, "r2-v54", 1_700_000_200)
    pair.write_json(tmp_path / "active.json", {"active": "r2-v54", "previous": None})

    stray_file = tmp_path / "releases" / "README.txt"
    stray_file.write_text("keep me", encoding="utf-8")

    external = tmp_path / "outside-dir"
    external.mkdir()
    (external / "important.txt").write_text("do not delete", encoding="utf-8")
    link = tmp_path / "releases" / "r0-link"
    created_symlink = False
    try:
        link.symlink_to(external, target_is_directory=True)
        created_symlink = True
    except OSError:
        pass

    result = pair.ReleaseStore(tmp_path).prune(keep=0)
    assert result.failures == ()
    assert [r.name for r in result.removed] == ["r1-v54"]
    assert stray_file.exists()
    assert (external / "important.txt").exists()
    if created_symlink:
        assert link.is_symlink()


def test_sync_launcher_copies_atomically_and_skips_self(tmp_path: Path) -> None:
    store = pair.ReleaseStore(tmp_path)
    source = tmp_path / "src_script.py"
    source.write_text("# v1\n", encoding="utf-8")
    assert store.sync_launcher(source) is True
    assert store.launcher_path.read_text(encoding="utf-8") == "# v1\n"

    # updating from external source refreshes launch.py
    source.write_text("# v2\n", encoding="utf-8")
    assert store.sync_launcher(source) is True
    assert store.launcher_path.read_text(encoding="utf-8") == "# v2\n"

    # running from launch.py itself is a no-op
    assert store.sync_launcher(store.launcher_path) is False


def test_prune_removes_deeply_nested_paths_exceeding_legacy_max_path(tmp_path: Path) -> None:
    old = candidate(tmp_path, "r1-long-candidate-name")
    _set_profile_mtime(tmp_path, "r1-long-candidate-name", 1_700_000_100)
    candidate(tmp_path, "r2-v54")
    _set_profile_mtime(tmp_path, "r2-v54", 1_700_000_200)
    pair.write_json(tmp_path / "active.json", {"active": "r2-v54", "previous": None})

    # create a nested file whose path exceeds Windows legacy 260-character MAX_PATH
    deep_root = Path(pair._extended_windows_path(old.directory))
    deep_dir = deep_root / ("segment_0123456789_" * 3) / ("nested_abcdefghij_" * 3) / ("leaf_klmnopqrst_" * 3)
    deep_dir.mkdir(parents=True, exist_ok=True)
    deep_file = deep_dir / ("payload_" + "x" * 60 + ".txt")
    deep_file.write_bytes(b"longpath" * 32)
    assert len(str(deep_file)) > 260

    result = pair.ReleaseStore(tmp_path).prune(keep=0, include_sizes=True)
    assert result.failures == ()
    assert [r.name for r in result.removed] == ["r1-long-candidate-name"]
    assert result.reclaimed_bytes is not None and result.reclaimed_bytes >= 256
    assert not old.directory.exists()


def test_cross_platform_staging_helpers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # default_store_dir resolves per OS convention
    monkeypatch.setattr(pair.sys, "platform", "win32")
    monkeypatch.setattr(pair.Path, "home", classmethod(lambda cls: tmp_path / "home"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "LocalAppData"))
    assert pair.default_store_dir() == tmp_path / "LocalAppData" / "SerenaMatlab"
    monkeypatch.setenv("LOCALAPPDATA", "   ")
    assert pair.default_store_dir() == tmp_path / "home" / "SerenaMatlab"

    monkeypatch.setattr(pair.sys, "platform", "darwin")
    assert pair.default_store_dir() == tmp_path / "home" / "Library" / "Application Support" / "SerenaMatlab"

    monkeypatch.setattr(pair.sys, "platform", "linux")
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    assert pair.default_store_dir() == tmp_path / "home" / ".local" / "share" / "SerenaMatlab"

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    assert pair.default_store_dir() == tmp_path / "xdg" / "SerenaMatlab"

    # venv_executable, find_npm, and matlab_batch_command resolve platform-specific executable layouts
    venv_dir = tmp_path / ".venv"
    monkeypatch.setattr(pair.sys, "platform", "linux")
    assert pair.venv_executable(venv_dir, "serena") == venv_dir / "bin" / "serena"
    assert pair.matlab_batch_command("/opt/MATLAB/R2026b", "disp(1)") == [
        str(Path("/opt/MATLAB/R2026b") / "bin" / "matlab"),
        "-batch",
        "disp(1)",
    ]
    monkeypatch.setattr(pair.shutil, "which", lambda name: "/usr/bin/npm" if name == "npm" else None)
    assert pair.find_npm() == "/usr/bin/npm"

    monkeypatch.setattr(pair.sys, "platform", "win32")
    assert pair.venv_executable(venv_dir, "serena") == venv_dir / "Scripts" / "serena.exe"
    assert pair.matlab_batch_command("C:/MATLAB/R2026b", "disp(1)") == [
        str(Path("C:/MATLAB/R2026b") / "bin" / "matlab.exe"),
        "-wait",
        "-batch",
        "disp(1)",
    ]
    monkeypatch.setattr(pair.shutil, "which", lambda name: "C:/nodejs/npm.cmd" if name == "npm.cmd" else None)
    assert pair.find_npm() == "C:/nodejs/npm.cmd"

    # detect_matlab_release parses VersionInfo.xml and falls back gracefully when missing or malformed
    matlab_dir = tmp_path / "MATLAB_R2026b.app"
    matlab_dir.mkdir()
    assert pair.detect_matlab_release(matlab_dir) == "MATLAB_R2026b.app"
    (matlab_dir / "VersionInfo.xml").write_text("<not valid xml", encoding="utf-8")
    assert pair.detect_matlab_release(matlab_dir) == "MATLAB_R2026b.app"
    (matlab_dir / "VersionInfo.xml").write_text(
        "<MathWorks_version_info><release>R2026b</release></MathWorks_version_info>", encoding="utf-8"
    )
    assert pair.detect_matlab_release(matlab_dir) == "R2026b"


def test_stage_clones_detached_head_repositories(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    def _init_detached_repo(repo_dir: Path, files: dict[str, str]) -> str:
        repo_dir.mkdir(parents=True)
        for rel, content in files.items():
            p = repo_dir / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")
        subprocess.run(["git", "init", "-q"], cwd=repo_dir, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo_dir, check=True)
        subprocess.run(["git", "add", "-A"], cwd=repo_dir, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=repo_dir, check=True)
        head_rev = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo_dir, text=True).strip()
        subprocess.run(["git", "checkout", "-q", "--detach", head_rev], cwd=repo_dir, check=True)
        return head_rev

    client_src = tmp_path / "src-serena"
    server_src = tmp_path / "src-mls"
    client_rev = _init_detached_repo(client_src, {"README.md": "serena\n"})
    server_rev = _init_detached_repo(server_src, {"tests/fixtures/matlab-navigation.json": '{"protocolVersion": 56}\n'})

    matlab_dir = tmp_path / "MATLAB"
    matlab_dir.mkdir()
    real_run = subprocess.run

    def _stubbed_run(cmd: list[str], *args, **kwargs):
        if cmd and cmd[0] == "git":
            return real_run(cmd, *args, **kwargs)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(pair.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(pair, "find_npm", lambda: "/usr/bin/npm")
    monkeypatch.setattr(pair.subprocess, "run", _stubbed_run)

    dest = tmp_path / "staged" / "r-detached"
    profile = pair.Profile.stage(dest, client_src, server_src, matlab_dir, "3.13")
    assert profile.serena == client_rev
    assert profile.server == server_rev
    assert profile.protocol == 56
