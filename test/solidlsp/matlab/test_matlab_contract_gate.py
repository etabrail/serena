"""Behavioral tests for scripts/verify_matlab_contract.py paired release gate."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import pathlib
import subprocess
import sys
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterable
from types import ModuleType
from typing import Any

import pytest

from solidlsp.language_servers.matlab_language_server import MATLAB_ANALYSIS_PROTOCOL_VERSION

_FIXTURE_NAMES = ("matlab-source-revision.json", "matlab-navigation.json", "matlab-field-analysis.json")
_CASE_FILE_REL_PATH = pathlib.Path("test/solidlsp/matlab/paired_cases.txt")
_GATE_SCRIPT = pathlib.Path(__file__).resolve().parents[3] / "scripts" / "verify_matlab_contract.py"
_REAL_SUBPROCESS_RUN = subprocess.run

_EXAMPLE_NODE_IDS = (
    "test/solidlsp/matlab/test_alpha.py::test_shared_name",
    "test/solidlsp/matlab/test_beta.py::test_shared_name",
    "test/solidlsp/matlab/test_beta.py::test_parameterized[one]",
)
_EXTRA_NODE_ID = "test/solidlsp/matlab/test_beta.py::test_unexpected"


def _load_gate_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("verify_matlab_contract_under_test", _GATE_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _init_clean_git_repo(repo_dir: pathlib.Path) -> str:
    subprocess.run(["git", "init", "-q"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "add", "."], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "Initial fixture commit"], cwd=str(repo_dir), check=True)
    proc = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(repo_dir),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _create_fake_paired_repos(tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path, str, str]:
    serena_repo = tmp_path / "serena"
    server_repo = tmp_path / "MATLAB-language-server"

    (serena_repo / "scripts").mkdir(parents=True)
    (serena_repo / ".gitignore").write_text("tmp/\n", encoding="utf-8")
    (serena_repo / "scripts" / "verify_matlab_contract.py").write_text("# placeholder\n", encoding="utf-8")
    (serena_repo / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    client_package = serena_repo / "src" / "solidlsp"
    client_package.mkdir(parents=True)
    (client_package / "__init__.py").touch()

    case_file = serena_repo / _CASE_FILE_REL_PATH
    case_file.parent.mkdir(parents=True)
    case_file.write_text("\n".join(_EXAMPLE_NODE_IDS) + "\n", encoding="utf-8")
    for module_name in ("test_alpha.py", "test_beta.py"):
        (case_file.parent / module_name).write_text("# test module resolved from node id\n", encoding="utf-8")

    server_repo.mkdir(parents=True)
    (server_repo / ".gitignore").write_text("out\nnode_modules\n", encoding="utf-8")
    (server_repo / "package.json").write_text('{"name": "matlab-language-server"}\n', encoding="utf-8")
    (server_repo / "package-lock.json").write_text('{"lockfileVersion": 3}\n', encoding="utf-8")
    (server_repo / "build").mkdir(parents=True)
    (server_repo / "build" / "buildPairedHarnesses.cjs").write_text("// harness builder\n", encoding="utf-8")
    (server_repo / "tests" / "helpers").mkdir(parents=True)
    (server_repo / "tests" / "helpers" / "querySymbolsHarness.ts").write_text("export {}\n", encoding="utf-8")
    (server_repo / "tests" / "helpers" / "querySymbolsStdioHarness.ts").write_text("export {}\n", encoding="utf-8")
    (server_repo / "tests" / "helpers" / "fieldAnalysisStdioHarness.ts").write_text("export {}\n", encoding="utf-8")
    (server_repo / "tests" / "helpers" / "navigationStdioHarness.ts").write_text("export {}\n", encoding="utf-8")
    (server_repo / "tests" / "helpers" / "pairedStdioHarness.ts").write_text("export {}\n", encoding="utf-8")
    (server_repo / "tests" / "fixtures").mkdir(parents=True)
    for name in _FIXTURE_NAMES:
        (server_repo / "tests" / "fixtures" / name).write_text(
            json.dumps({"protocolVersion": MATLAB_ANALYSIS_PROTOCOL_VERSION}), encoding="utf-8"
        )

    (server_repo / "out").mkdir(parents=True)
    (server_repo / "out" / "index.js").write_text("// pre-existing stale bundle\n", encoding="utf-8")
    (server_repo / "node_modules" / "tsx" / "dist").mkdir(parents=True)
    (server_repo / "node_modules" / "tsx" / "dist" / "cli.mjs").write_text("// tsx cli\n", encoding="utf-8")
    (server_repo / "node_modules" / "esbuild").mkdir(parents=True)
    (server_repo / "node_modules" / "esbuild" / "package.json").write_text('{"name":"esbuild"}\n', encoding="utf-8")

    serena_head = _init_clean_git_repo(serena_repo)
    server_head = _init_clean_git_repo(server_repo)
    return serena_repo, server_repo, serena_head, server_head


def _write_junit(
    junit_path: pathlib.Path,
    node_ids: Iterable[str],
    *,
    skipped: frozenset[str] = frozenset(),
    failed: frozenset[str] = frozenset(),
    errored: frozenset[str] = frozenset(),
) -> None:
    selected_ids = tuple(node_ids)
    testsuite = ET.Element("testsuite", name="pytest", tests=str(len(selected_ids)))
    for node_id in selected_ids:
        module_path, name = node_id.split("::", 1)
        testcase = ET.SubElement(
            testsuite,
            "testcase",
            classname=module_path.removesuffix(".py").replace("/", "."),
            name=name,
        )
        if node_id in skipped:
            ET.SubElement(testcase, "skipped", message="skipped")
        elif node_id in failed:
            ET.SubElement(testcase, "failure", message="failed")
        elif node_id in errored:
            ET.SubElement(testcase, "error", message="errored")
    ET.ElementTree(testsuite).write(junit_path, encoding="utf-8", xml_declaration=True)


def _install_fake_process_boundary(
    gate: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    *,
    server_repo: pathlib.Path,
    build_handler: Callable[[list[str]], subprocess.CompletedProcess[str]],
    pytest_handler: Callable[[list[str], pathlib.Path, dict[str, str]], subprocess.CompletedProcess[str]],
    harness_build_handler: Callable[[list[str], pathlib.Path], subprocess.CompletedProcess[str]] | None = None,
) -> None:
    def _default_harness_build(cmd: list[str], out_dir: pathlib.Path) -> subprocess.CompletedProcess[str]:
        out_dir.mkdir(parents=True, exist_ok=True)
        for name in ("field", "navigation", "symbols"):
            (out_dir / f"{name}.cjs").write_text(f"// fake {name} harness\n", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    def fake_run(cmd: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        cmd_list = [str(c) for c in cmd]
        exe_name = pathlib.Path(cmd_list[0]).name.lower()
        if exe_name == "git":
            return _REAL_SUBPROCESS_RUN(cmd, *args, **kwargs)
        if exe_name in ("node", "node.exe") and "--version" in cmd_list:
            return subprocess.CompletedProcess(cmd_list, 0, stdout="v26.15.1\n", stderr="")
        if exe_name in ("node", "node.exe") and len(cmd_list) >= 3 and pathlib.Path(cmd_list[1]).name == "buildPairedHarnesses.cjs":
            assert pathlib.Path(kwargs["cwd"]).resolve() == server_repo.resolve()
            handler = harness_build_handler or _default_harness_build
            return handler(cmd_list, pathlib.Path(cmd_list[2]))
        if exe_name in ("npm", "npm.cmd") and "package" in cmd_list:
            assert pathlib.Path(kwargs["cwd"]).resolve() == server_repo.resolve()
            return build_handler(cmd_list)
        if len(cmd_list) >= 4 and cmd_list[0] == sys.executable and "pytest" in cmd_list:
            junit_arg = next(a for a in cmd_list if a.startswith("--junitxml="))
            junit_path = pathlib.Path(junit_arg.split("=", 1)[1])
            return pytest_handler(cmd_list, junit_path, kwargs.get("env", {}))
        return _REAL_SUBPROCESS_RUN(cmd, *args, **kwargs)

    monkeypatch.setattr(gate.subprocess, "run", fake_run)


def _assert_not_passing_receipt(receipt_path: pathlib.Path) -> dict[str, Any]:
    assert receipt_path.is_file()
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["status"] != "passed"
    assert receipt["failure_reason"]
    return receipt


@pytest.mark.parametrize(
    ("node_ids", "skipped", "failed", "errored", "identity_field", "expected_node_id"),
    (
        pytest.param(_EXAMPLE_NODE_IDS[:2], frozenset(), frozenset(), frozenset(), "missing_node_ids", _EXAMPLE_NODE_IDS[2], id="missing"),
        pytest.param(
            (*_EXAMPLE_NODE_IDS, _EXTRA_NODE_ID),
            frozenset(),
            frozenset(),
            frozenset(),
            "unexpected_node_ids",
            _EXTRA_NODE_ID,
            id="extra",
        ),
        pytest.param(
            (*_EXAMPLE_NODE_IDS, _EXAMPLE_NODE_IDS[0]),
            frozenset(),
            frozenset(),
            frozenset(),
            "repeated_node_ids",
            _EXAMPLE_NODE_IDS[0],
            id="repeated",
        ),
        pytest.param(
            _EXAMPLE_NODE_IDS,
            frozenset({_EXAMPLE_NODE_IDS[1]}),
            frozenset(),
            frozenset(),
            "skipped_node_ids",
            _EXAMPLE_NODE_IDS[1],
            id="skipped",
        ),
        pytest.param(
            _EXAMPLE_NODE_IDS,
            frozenset(),
            frozenset({_EXAMPLE_NODE_IDS[2]}),
            frozenset(),
            "failed_node_ids",
            _EXAMPLE_NODE_IDS[2],
            id="failed",
        ),
        pytest.param(
            _EXAMPLE_NODE_IDS,
            frozenset(),
            frozenset(),
            frozenset({_EXAMPLE_NODE_IDS[0]}),
            "error_node_ids",
            _EXAMPLE_NODE_IDS[0],
            id="errored",
        ),
    ),
)
def test_matlab_contract_suite_rejects_invalid_junit_results(
    tmp_path: pathlib.Path,
    node_ids: tuple[str, ...],
    skipped: frozenset[str],
    failed: frozenset[str],
    errored: frozenset[str],
    identity_field: str,
    expected_node_id: str,
) -> None:
    gate = _load_gate_module()
    case_file = tmp_path / "paired_cases.txt"
    case_file.write_text("\n".join(_EXAMPLE_NODE_IDS) + "\n", encoding="utf-8")
    junit_path = tmp_path / "junit.xml"
    _write_junit(junit_path, node_ids, skipped=skipped, failed=failed, errored=errored)

    result = gate.MatlabContractSuite(case_file).assess_junit(junit_path)

    assert result.failure_reason is not None
    assert getattr(result, identity_field) == (expected_node_id,)
    assert result.total_count == len(node_ids)
    assert result.skipped_count == len(skipped)
    assert result.failed_count == len(failed)
    assert result.error_count == len(errored)
    assert result.passed_count == len(node_ids) - len(skipped | failed | errored)


def test_matlab_contract_suite_repeated_case_cannot_compensate_for_omission(tmp_path: pathlib.Path) -> None:
    gate = _load_gate_module()
    case_file = tmp_path / "paired_cases.txt"
    case_file.write_text("\n".join(_EXAMPLE_NODE_IDS) + "\n", encoding="utf-8")
    junit_path = tmp_path / "junit.xml"
    repeated_without_middle_case = (_EXAMPLE_NODE_IDS[0], _EXAMPLE_NODE_IDS[0], _EXAMPLE_NODE_IDS[2])
    _write_junit(junit_path, repeated_without_middle_case)

    result = gate.MatlabContractSuite(case_file).assess_junit(junit_path)

    assert result.failure_reason is not None
    assert result.missing_node_ids == (_EXAMPLE_NODE_IDS[1],)
    assert result.repeated_node_ids == (_EXAMPLE_NODE_IDS[0],)
    assert result.passed_count == result.total_count == result.required_count


def test_matlab_contract_suite_accepts_one_pass_per_full_node_id(tmp_path: pathlib.Path) -> None:
    gate = _load_gate_module()
    case_file = tmp_path / "paired_cases.txt"
    case_file.write_text("\n".join(_EXAMPLE_NODE_IDS) + "\n", encoding="utf-8")
    junit_path = tmp_path / "junit.xml"
    _write_junit(junit_path, _EXAMPLE_NODE_IDS)

    result = gate.MatlabContractSuite(case_file).assess_junit(junit_path)

    assert result.failure_reason is None
    assert result.executed_node_ids == tuple(sorted(_EXAMPLE_NODE_IDS))
    assert result.missing_node_ids == ()
    assert result.passed_count == result.total_count == result.required_count == len(_EXAMPLE_NODE_IDS)
    assert result.failed_count == result.error_count == result.skipped_count == 0


def test_paired_cases_file_collects_exact_selection() -> None:
    gate = _load_gate_module()
    serena_root = _GATE_SCRIPT.parents[1]
    case_file = serena_root / _CASE_FILE_REL_PATH
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            "-o",
            "addopts=",
            "--collect-only",
            "-q",
            f"@{_CASE_FILE_REL_PATH.as_posix()}",
        ],
        cwd=serena_root,
        capture_output=True,
        text=True,
        check=True,
    )

    collected = tuple(line for line in proc.stdout.splitlines() if line.startswith("test/") and "::" in line)
    assert collected == gate.MatlabContractSuite(case_file).node_ids


def test_matlab_contract_gate_fails_when_build_fails(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Gate must build the selected server checkout and fail nonzero without a passing receipt if build fails."""
    serena_repo, server_repo, _, _ = _create_fake_paired_repos(tmp_path)
    gate = _load_gate_module()
    monkeypatch.setattr(gate, "__file__", str(serena_repo / "scripts" / "verify_matlab_contract.py"))
    receipt_path = tmp_path / "receipt-build-fail.json"
    pytest_invoked = False

    def build_fails(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 2, stdout="", stderr="webpack build failed")

    def unexpected_pytest(cmd: list[str], junit_path: pathlib.Path, _env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        nonlocal pytest_invoked
        pytest_invoked = True
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    _install_fake_process_boundary(
        gate,
        monkeypatch,
        server_repo=server_repo,
        build_handler=build_fails,
        pytest_handler=unexpected_pytest,
    )

    exit_code = gate.main(["--server-repo", str(server_repo), "--receipt", str(receipt_path)])
    assert exit_code != 0
    assert pytest_invoked is False
    receipt = _assert_not_passing_receipt(receipt_path)
    assert "npm run package" in receipt["failure_reason"]


@pytest.mark.parametrize("compare_bytes", [False, True])
def test_matlab_contract_gate_rejects_artifact_change_during_tests(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, compare_bytes: bool
) -> None:
    """Gate must fail if out/index.js changes while required paired tests are executing."""
    serena_repo, server_repo, _, _ = _create_fake_paired_repos(tmp_path)
    gate = _load_gate_module()
    monkeypatch.setattr(gate, "__file__", str(serena_repo / "scripts" / "verify_matlab_contract.py"))
    receipt_path = tmp_path / "receipt-artifact-mutated.json"
    bundle_path = server_repo / "out" / "index.js"
    fresh_bundle = b"// freshly built bundle\n"
    mutated_bundle = b"// overwritten during tests\n"

    def build_writes_fresh(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        bundle_path.write_bytes(fresh_bundle)
        return subprocess.CompletedProcess(cmd, 0, stdout="built\n", stderr="")

    def pytest_mutates_bundle(cmd: list[str], junit_path: pathlib.Path, _env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        bundle_path.write_bytes(mutated_bundle)
        _write_junit(junit_path, _EXAMPLE_NODE_IDS)
        return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")

    _install_fake_process_boundary(
        gate,
        monkeypatch,
        server_repo=server_repo,
        build_handler=build_writes_fresh,
        pytest_handler=pytest_mutates_bundle,
    )

    args = ["--server-repo", str(server_repo), "--receipt", str(receipt_path)]
    if compare_bytes:
        args.append("--compare-bytes")
    exit_code = gate.main(args)
    assert exit_code != 0
    receipt = _assert_not_passing_receipt(receipt_path)
    assert receipt["bundle"]["unchanged"] is False
    if compare_bytes:
        assert receipt["comparison"] == "byte-for-byte"
        assert receipt["serena"]["uv_lock_unchanged"] and receipt["server"]["package_lock_unchanged"]
        return
    assert receipt["bundle"]["sha256_before"] == hashlib.sha256(fresh_bundle).hexdigest()
    assert receipt["bundle"]["sha256_after"] == hashlib.sha256(mutated_bundle).hexdigest()


def test_matlab_contract_gate_rejects_source_change_during_tests(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Gate must fail if either repository becomes dirty or changes HEAD during test execution."""
    serena_repo, server_repo, _, _ = _create_fake_paired_repos(tmp_path)
    gate = _load_gate_module()
    monkeypatch.setattr(gate, "__file__", str(serena_repo / "scripts" / "verify_matlab_contract.py"))
    receipt_path = tmp_path / "receipt-source-mutated.json"
    bundle_path = server_repo / "out" / "index.js"

    def build_writes_fresh(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        bundle_path.write_text("// freshly built bundle\n", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout="built\n", stderr="")

    def pytest_dirties_server_source(cmd: list[str], junit_path: pathlib.Path, _env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        (server_repo / "package.json").write_text('{"name": "mutated-during-test"}\n', encoding="utf-8")
        _write_junit(junit_path, _EXAMPLE_NODE_IDS)
        return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")

    _install_fake_process_boundary(
        gate,
        monkeypatch,
        server_repo=server_repo,
        build_handler=build_writes_fresh,
        pytest_handler=pytest_dirties_server_source,
    )

    exit_code = gate.main(["--server-repo", str(server_repo), "--receipt", str(receipt_path)])
    assert exit_code != 0
    receipt = _assert_not_passing_receipt(receipt_path)
    assert receipt["server"]["clean_before"] is True
    assert receipt["server"]["clean_after"] is False


def test_matlab_contract_gate_uses_selected_checkout(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The test interpreter must load the client whose commit the gate records."""
    serena_repo, server_repo, _, _ = _create_fake_paired_repos(tmp_path)
    gate = _load_gate_module()
    monkeypatch.setattr(gate, "__file__", str(serena_repo / "scripts" / "verify_matlab_contract.py"))
    monkeypatch.setenv("PYTHONPATH", str(_GATE_SCRIPT.parents[1] / "src"))

    def check_client(cmd: list[str], junit_path: pathlib.Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        probe = subprocess.run(
            [cmd[0], "-B", "-c", "import solidlsp; print(solidlsp.__file__)"],
            cwd=serena_repo,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert pathlib.Path(probe.stdout.strip()).samefile(serena_repo / "src" / "solidlsp" / "__init__.py")
        _write_junit(junit_path, _EXAMPLE_NODE_IDS)
        return subprocess.CompletedProcess(cmd, 0)

    _install_fake_process_boundary(
        gate,
        monkeypatch,
        server_repo=server_repo,
        build_handler=lambda cmd: subprocess.CompletedProcess(cmd, 0),
        pytest_handler=check_client,
    )
    assert gate.main(["--server-repo", str(server_repo)]) == 0


def test_matlab_contract_gate_writes_full_node_id_receipt(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A clean run uses the manifest for selection and records full executed node IDs."""
    serena_repo, server_repo, serena_head, server_head = _create_fake_paired_repos(tmp_path)
    gate = _load_gate_module()
    monkeypatch.setattr(gate, "__file__", str(serena_repo / "scripts" / "verify_matlab_contract.py"))
    receipt_path = tmp_path / "receipt-pass.json"
    bundle_path = server_repo / "out" / "index.js"
    fresh_bundle = b"// built artifact for paired check\n"
    expected_bundle_sha = hashlib.sha256(fresh_bundle).hexdigest()
    observed_env_bundle: list[str] = []

    def build_writes_fresh(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        bundle_path.write_bytes(fresh_bundle)
        return subprocess.CompletedProcess(cmd, 0, stdout="built\n", stderr="")

    def pytest_all_pass(cmd: list[str], junit_path: pathlib.Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        observed_env_bundle.append(env["SERENA_TEST_MATLAB_SERVER_SCRIPT"])
        assert cmd[-1] == "@test/solidlsp/matlab/paired_cases.txt"
        assert not any("::" in argument for argument in cmd)
        _write_junit(junit_path, _EXAMPLE_NODE_IDS)
        return subprocess.CompletedProcess(cmd, 0, stdout=f"{len(_EXAMPLE_NODE_IDS)} passed\n", stderr="")

    _install_fake_process_boundary(
        gate,
        monkeypatch,
        server_repo=server_repo,
        build_handler=build_writes_fresh,
        pytest_handler=pytest_all_pass,
    )

    assert gate.main(["--server-repo", str(server_repo), "--receipt", str(receipt_path)]) == 0

    assert observed_env_bundle == [str(bundle_path.resolve())]
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["protocol_version"] == MATLAB_ANALYSIS_PROTOCOL_VERSION
    assert receipt["status"] == "passed"
    assert receipt["failure_reason"] is None
    assert receipt["node_version"] == "v26.15.1"
    assert receipt["runner"] == {"workers": gate._default_workers(), "harness_mode": "split"}
    assert set(receipt["timings_seconds"]) == {"preflight", "package", "harness_build", "pytest", "assess", "total"}
    assert receipt["serena"]["head_before"] == serena_head
    assert receipt["serena"]["head_after"] == serena_head
    assert receipt["serena"]["clean_before"] is True
    assert receipt["serena"]["clean_after"] is True
    assert receipt["server"]["head_before"] == server_head
    assert receipt["server"]["head_after"] == server_head
    assert receipt["server"]["clean_before"] is True
    assert receipt["server"]["clean_after"] is True
    assert receipt["bundle"]["sha256_before"] == expected_bundle_sha
    assert receipt["bundle"]["sha256_after"] == expected_bundle_sha
    assert receipt["bundle"]["unchanged"] is True
    assert receipt["tests"]["required_node_ids"] == list(_EXAMPLE_NODE_IDS)
    assert receipt["tests"]["executed_node_ids"] == sorted(_EXAMPLE_NODE_IDS)
    assert receipt["tests"]["missing_node_ids"] == []
    assert receipt["tests"]["passed_count"] == len(_EXAMPLE_NODE_IDS)
    assert receipt["tests"]["total_count"] == len(_EXAMPLE_NODE_IDS)
    assert receipt["tests"]["failed_count"] == 0
    assert receipt["tests"]["error_count"] == 0
    assert receipt["tests"]["skipped_count"] == 0


def test_matlab_contract_gate_requires_shared_fixtures_and_exact_version(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Gate must fail early if either shared fixture prerequisite is missing or has an incorrect protocolVersion."""
    for missing_name in _FIXTURE_NAMES:
        sub = tmp_path / ("missing_" + missing_name.replace(".", "_"))
        serena_repo, server_repo, _, _ = _create_fake_paired_repos(sub)
        (server_repo / "tests" / "fixtures" / missing_name).unlink()
        subprocess.run(["git", "add", "-A"], cwd=str(server_repo), check=True)
        subprocess.run(["git", "commit", "-q", "-m", f"Remove {missing_name}"], cwd=str(server_repo), check=True)

        gate = _load_gate_module()
        monkeypatch.setattr(gate, "__file__", str(serena_repo / "scripts" / "verify_matlab_contract.py"))
        receipt_path = sub / "receipt-missing-fixture.json"
        assert gate.main(["--server-repo", str(server_repo), "--receipt", str(receipt_path)]) != 0
        receipt = _assert_not_passing_receipt(receipt_path)
        assert missing_name in receipt["failure_reason"]

    for bad_name in _FIXTURE_NAMES:
        for label, version in (("previous", MATLAB_ANALYSIS_PROTOCOL_VERSION - 1), ("bool", True)):
            bad_content = json.dumps({"protocolVersion": version})
            sub = tmp_path / f"badver_{label}_{bad_name.replace('.', '_')}"
            serena_repo, server_repo, _, _ = _create_fake_paired_repos(sub)
            (server_repo / "tests" / "fixtures" / bad_name).write_text(bad_content, encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=str(server_repo), check=True)
            subprocess.run(["git", "commit", "-q", "-m", f"Corrupt {bad_name} ({label})"], cwd=str(server_repo), check=True)

            gate = _load_gate_module()
            monkeypatch.setattr(gate, "__file__", str(serena_repo / "scripts" / "verify_matlab_contract.py"))
            receipt_path = sub / "receipt-bad-version.json"
            assert gate.main(["--server-repo", str(server_repo), "--receipt", str(receipt_path)]) != 0
            receipt = _assert_not_passing_receipt(receipt_path)
            assert "protocolVersion" in receipt["failure_reason"]


def test_matlab_contract_suite_accepts_reordered_parallel_junit_results(tmp_path: pathlib.Path) -> None:
    """Parallel xdist workers can finish out of manifest order while still passing every required ID once."""
    gate = _load_gate_module()
    case_file = tmp_path / "paired_cases.txt"
    case_file.write_text("\n".join(_EXAMPLE_NODE_IDS) + "\n", encoding="utf-8")
    junit_path = tmp_path / "junit.xml"
    _write_junit(junit_path, tuple(reversed(_EXAMPLE_NODE_IDS)))

    result = gate.MatlabContractSuite(case_file).assess_junit(junit_path)

    assert result.failure_reason is None
    assert result.executed_node_ids == tuple(sorted(_EXAMPLE_NODE_IDS))
    assert result.passed_count == result.required_count == len(_EXAMPLE_NODE_IDS)


def test_matlab_contract_gate_configures_parallel_workers_scratch_dir_and_split_harnesses(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Gate builds split harnesses into a disposable run dir under Serena's ignored tmp/ and configures xdist."""
    serena_repo, server_repo, _, _ = _create_fake_paired_repos(tmp_path)
    gate = _load_gate_module()
    monkeypatch.setattr(gate, "__file__", str(serena_repo / "scripts" / "verify_matlab_contract.py"))
    receipt_path = tmp_path / "receipt-parallel.json"
    observed: dict[str, Any] = {}

    def pytest_parallel(cmd: list[str], junit_path: pathlib.Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        observed["cmd"] = list(cmd)
        observed["harness_dir"] = env.get("SERENA_TEST_MATLAB_PAIRED_HARNESS_DIR")
        basetemp_arg = next(a for a in cmd if a.startswith("--basetemp="))
        observed["basetemp"] = pathlib.Path(basetemp_arg.split("=", 1)[1])
        observed["junit"] = junit_path
        assert observed["basetemp"].parent == junit_path.parent
        assert observed["basetemp"].parent.parent == (serena_repo / "tmp").resolve()
        assert pathlib.Path(observed["harness_dir"]).parent == junit_path.parent
        for name in ("field", "navigation", "symbols"):
            assert (pathlib.Path(observed["harness_dir"]) / f"{name}.cjs").is_file()
        _write_junit(junit_path, tuple(reversed(_EXAMPLE_NODE_IDS)))
        return subprocess.CompletedProcess(cmd, 0)

    _install_fake_process_boundary(
        gate,
        monkeypatch,
        server_repo=server_repo,
        build_handler=lambda cmd: subprocess.CompletedProcess(cmd, 0),
        pytest_handler=pytest_parallel,
    )

    assert gate.main(["--server-repo", str(server_repo), "--workers", "6", "--receipt", str(receipt_path)]) == 0
    assert "-n" in observed["cmd"]
    n_index = observed["cmd"].index("-n")
    assert observed["cmd"][n_index + 1] == "6"
    assert "--dist=worksteal" in observed["cmd"]
    assert observed["cmd"][-1] == "@test/solidlsp/matlab/paired_cases.txt"
    assert not observed["junit"].parent.exists(), "Disposable gate run directory must be cleaned up"
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["status"] == "passed"
    assert receipt["runner"] == {"workers": 6, "harness_mode": "split"}


def test_matlab_contract_gate_serial_source_mode_skips_xdist_and_harness_build(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Serial source mode omits xdist flags and does not invoke the esbuild harness builder."""
    serena_repo, server_repo, _, _ = _create_fake_paired_repos(tmp_path)
    gate = _load_gate_module()
    monkeypatch.setattr(gate, "__file__", str(serena_repo / "scripts" / "verify_matlab_contract.py"))
    receipt_path = tmp_path / "receipt-serial.json"
    harness_built = False

    def fail_if_harness_built(cmd: list[str], _out_dir: pathlib.Path) -> subprocess.CompletedProcess[str]:
        nonlocal harness_built
        harness_built = True
        return subprocess.CompletedProcess(cmd, 1)

    def pytest_serial(cmd: list[str], junit_path: pathlib.Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        assert "-n" not in cmd
        assert "--dist=worksteal" not in cmd
        assert "SERENA_TEST_MATLAB_PAIRED_HARNESS_DIR" not in env
        _write_junit(junit_path, _EXAMPLE_NODE_IDS)
        return subprocess.CompletedProcess(cmd, 0)

    _install_fake_process_boundary(
        gate,
        monkeypatch,
        server_repo=server_repo,
        build_handler=lambda cmd: subprocess.CompletedProcess(cmd, 0),
        pytest_handler=pytest_serial,
        harness_build_handler=fail_if_harness_built,
    )

    assert (
        gate.main(
            [
                "--server-repo",
                str(server_repo),
                "--workers",
                "1",
                "--harness-mode",
                "source",
                "--receipt",
                str(receipt_path),
            ]
        )
        == 0
    )
    assert harness_built is False
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["runner"] == {"workers": 1, "harness_mode": "source"}
    assert receipt["timings_seconds"]["harness_build"] == 0.0


def test_matlab_contract_gate_fails_when_harness_build_fails_or_workers_invalid(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Gate fails closed when the harness builder exits nonzero or --workers is invalid."""
    serena_repo, server_repo, _, _ = _create_fake_paired_repos(tmp_path)
    gate = _load_gate_module()
    monkeypatch.setattr(gate, "__file__", str(serena_repo / "scripts" / "verify_matlab_contract.py"))
    pytest_invoked = False

    def unexpected_pytest(cmd: list[str], _junit_path: pathlib.Path, _env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        nonlocal pytest_invoked
        pytest_invoked = True
        return subprocess.CompletedProcess(cmd, 0)

    _install_fake_process_boundary(
        gate,
        monkeypatch,
        server_repo=server_repo,
        build_handler=lambda cmd: subprocess.CompletedProcess(cmd, 0),
        pytest_handler=unexpected_pytest,
        harness_build_handler=lambda cmd, _out_dir: subprocess.CompletedProcess(cmd, 2, stderr="esbuild failed"),
    )

    fail_receipt = tmp_path / "receipt-harness-fail.json"
    assert gate.main(["--server-repo", str(server_repo), "--receipt", str(fail_receipt)]) == 2
    assert pytest_invoked is False
    receipt = _assert_not_passing_receipt(fail_receipt)
    assert "buildPairedHarnesses.cjs" in receipt["failure_reason"]

    bad_workers_receipt = tmp_path / "receipt-bad-workers.json"
    assert gate.main(["--server-repo", str(server_repo), "--workers", "0", "--receipt", str(bad_workers_receipt)]) != 0
    bad_receipt = _assert_not_passing_receipt(bad_workers_receipt)
    assert "--workers" in bad_receipt["failure_reason"]


def test_contract_stdio_selects_prebuilt_bundle_or_focused_source_entrypoint(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Paired stdio resolver uses prebuilt bundles without tsx when configured and falls back to focused source files."""
    from test.solidlsp.matlab.contract_stdio import PAIRED_HARNESS_DIR_ENV, resolve_paired_stdio_server

    server_repo = tmp_path / "MATLAB-language-server"
    (server_repo / "out").mkdir(parents=True)
    bundle = server_repo / "out" / "index.js"
    bundle.write_text("// bundle\n", encoding="utf-8")
    (server_repo / "package.json").write_text('{"name":"matlab-language-server"}\n', encoding="utf-8")
    (server_repo / "tests" / "helpers").mkdir(parents=True)
    (server_repo / "tests" / "helpers" / "fieldAnalysisStdioHarness.ts").write_text("export {}\n", encoding="utf-8")
    monkeypatch.setenv("SERENA_TEST_MATLAB_SERVER_SCRIPT", str(bundle))
    monkeypatch.delenv(PAIRED_HARNESS_DIR_ENV, raising=False)

    # source fallback selects the focused harness file rather than the eager dispatcher
    source_server = resolve_paired_stdio_server("field")
    assert source_server.prebuilt is False
    assert source_server.entrypoint.name == "fieldAnalysisStdioHarness.ts"
    source_launcher = source_server.write_launcher(tmp_path / "src_scenario", {"ok": True})
    source_js = source_launcher.launcher_path.read_text(encoding="utf-8")
    assert "tsx/cjs" in source_js
    assert "startFieldAnalysisStdioHarness" in source_js
    assert "pairedStdioHarness" not in source_js

    # prebuilt mode rejects blank directory values, requires the matching bundle, and omits tsx
    monkeypatch.setenv(PAIRED_HARNESS_DIR_ENV, "   ")
    with pytest.raises(AssertionError, match="is set but blank"):
        resolve_paired_stdio_server("field")

    prebuilt_dir = tmp_path / "prebuilt"
    prebuilt_dir.mkdir()
    monkeypatch.setenv(PAIRED_HARNESS_DIR_ENV, str(prebuilt_dir))
    with pytest.raises(AssertionError, match="Prebuilt paired MATLAB stdio harness missing"):
        resolve_paired_stdio_server("field")

    (prebuilt_dir / "field.cjs").write_text("module.exports = { startPairedStdioHarness() {} };\n", encoding="utf-8")
    prebuilt_server = resolve_paired_stdio_server("field")
    assert prebuilt_server.prebuilt is True
    prebuilt_launcher = prebuilt_server.write_launcher(tmp_path / "prebuilt_scenario", {"ok": True})
    prebuilt_js = prebuilt_launcher.launcher_path.read_text(encoding="utf-8")
    assert "tsx/cjs" not in prebuilt_js
    assert "startPairedStdioHarness" in prebuilt_js
    assert "field.cjs" in prebuilt_js


@pytest.mark.parametrize("compare_bytes", [False, True])
def test_matlab_contract_gate_rejects_harness_change_during_tests(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    compare_bytes: bool,
) -> None:
    """Gate must fail if any built paired stdio harness changes while required tests execute."""
    serena_repo, server_repo, _, _ = _create_fake_paired_repos(tmp_path)
    gate = _load_gate_module()
    monkeypatch.setattr(gate, "__file__", str(serena_repo / "scripts" / "verify_matlab_contract.py"))
    receipt_path = tmp_path / "receipt-harness-mutated.json"

    def pytest_mutates_harness(cmd: list[str], junit_path: pathlib.Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        harness_dir = pathlib.Path(env["SERENA_TEST_MATLAB_PAIRED_HARNESS_DIR"])
        (harness_dir / "field.cjs").write_bytes(b"// tampered harness\n")
        _write_junit(junit_path, _EXAMPLE_NODE_IDS)
        return subprocess.CompletedProcess(cmd, 0)

    _install_fake_process_boundary(
        gate,
        monkeypatch,
        server_repo=server_repo,
        build_handler=lambda cmd: subprocess.CompletedProcess(cmd, 0),
        pytest_handler=pytest_mutates_harness,
    )

    args = ["--server-repo", str(server_repo), "--receipt", str(receipt_path)]
    if compare_bytes:
        args.append("--compare-bytes")
    assert gate.main(args) != 0
    receipt = _assert_not_passing_receipt(receipt_path)
    assert "Built paired stdio harness changed" in receipt["failure_reason"]


def test_matlab_contract_gate_preflight_requires_builder_esbuild_and_xdist_and_cleans_readonly_trees(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Preflight rejects missing split-mode prerequisites or missing xdist, and cleanup clears read-only files."""
    import stat

    gate = _load_gate_module()

    # read-only files inside a disposable run directory are removed cleanly
    readonly_tree = tmp_path / "readonly_tree"
    nested = readonly_tree / ".git" / "objects" / "ab"
    nested.mkdir(parents=True)
    ro_file = nested / "cdef01"
    ro_file.write_bytes(b"pack")
    ro_file.chmod(stat.S_IREAD)
    gate._remove_tree(readonly_tree)
    assert not readonly_tree.exists()

    # missing builder fails preflight in split mode but succeeds in source mode
    serena_repo, server_repo, _, _ = _create_fake_paired_repos(tmp_path / "missing_builder")
    (server_repo / "build" / "buildPairedHarnesses.cjs").unlink()
    subprocess.run(["git", "add", "-A"], cwd=str(server_repo), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "Remove builder"], cwd=str(server_repo), check=True)
    monkeypatch.setattr(gate, "__file__", str(serena_repo / "scripts" / "verify_matlab_contract.py"))
    _install_fake_process_boundary(
        gate,
        monkeypatch,
        server_repo=server_repo,
        build_handler=lambda cmd: subprocess.CompletedProcess(cmd, 0),
        pytest_handler=lambda cmd, junit_path, _env: (_write_junit(junit_path, _EXAMPLE_NODE_IDS), subprocess.CompletedProcess(cmd, 0))[1],
    )

    split_receipt = tmp_path / "receipt-missing-builder.json"
    assert gate.main(["--server-repo", str(server_repo), "--workers", "1", "--receipt", str(split_receipt)]) != 0
    assert "paired stdio harness builder" in _assert_not_passing_receipt(split_receipt)["failure_reason"]

    assert gate.main(["--server-repo", str(server_repo), "--workers", "1", "--harness-mode", "source"]) == 0

    # missing pytest-xdist fails preflight cleanly when --workers > 1
    monkeypatch.setattr(gate.importlib.util, "find_spec", lambda name: None if name == "xdist" else object())
    xdist_receipt = tmp_path / "receipt-missing-xdist.json"
    assert (
        gate.main(
            [
                "--server-repo",
                str(server_repo),
                "--workers",
                "4",
                "--harness-mode",
                "source",
                "--receipt",
                str(xdist_receipt),
            ]
        )
        != 0
    )
    assert "pytest-xdist" in _assert_not_passing_receipt(xdist_receipt)["failure_reason"]


def test_matlab_contract_suite_parses_class_based_junit_node_ids(tmp_path: pathlib.Path) -> None:
    """Class-based and `::`-containing parametrized pytest JUnit entries map to exact node IDs."""
    gate = _load_gate_module()
    expected_ids = (
        "test/solidlsp/matlab/test_demo.py::TestMatlabSuite::test_case[param]",
        "test/solidlsp/matlab/test_demo.py::test_param[a::b]",
    )
    case_file = tmp_path / "paired_cases.txt"
    case_file.write_text("\n".join(expected_ids) + "\n", encoding="utf-8")
    junit_path = tmp_path / "junit.xml"
    junit_path.write_text(
        '<?xml version="1.0" encoding="utf-8"?>'
        '<testsuite name="pytest" tests="2">'
        '<testcase classname="test.solidlsp.matlab.test_demo.TestMatlabSuite" name="test_case[param]" />'
        '<testcase classname="test.solidlsp.matlab.test_demo" name="test_param[a::b]" />'
        "</testsuite>",
        encoding="utf-8",
    )

    result = gate.MatlabContractSuite(case_file).assess_junit(junit_path)

    assert result.failure_reason is None
    assert result.executed_node_ids == tuple(sorted(expected_ids))
    assert result.passed_count == 2
