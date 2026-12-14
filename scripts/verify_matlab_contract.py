"""
Cross-repository release gate verifying paired Serena <-> MATLAB-language-server protocol v4 contract.

Validates paired prerequisites (built bundle, TypeScript source harness, shared v4 fixtures, Node.js,
and tsx), prints exact Git SHAs for both checkouts, executes the required integration tests without
allowing skips, and never downloads or falls back to a stock extension.
"""

from __future__ import annotations

import argparse
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET

REQUIRED_TESTS: tuple[str, ...] = (
    "test/solidlsp/matlab/test_matlab_adapter.py::test_runtime_matlab_server_bundle_protocol_handshake_and_teardown",
    "test/solidlsp/matlab/test_matlab_adapter.py::test_runtime_matlab_real_catalog_producer_through_python_adapter",
    "test/solidlsp/matlab/test_matlab_adapter.py::test_runtime_matlab_query_symbols_attempt_budget",
)

REQUIRED_TEST_NAMES: frozenset[str] = frozenset(test_id.split("::")[-1] for test_id in REQUIRED_TESTS)


def _git_checkout_summary(repo_path: pathlib.Path) -> str:
    sha_proc = subprocess.run(
        ["git", "-C", str(repo_path), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    if sha_proc.returncode != 0:
        raise RuntimeError(f"Failed to read Git HEAD for {repo_path}: {sha_proc.stderr.strip()}")
    sha = sha_proc.stdout.strip()

    status_proc = subprocess.run(
        ["git", "-C", str(repo_path), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=False,
    )
    dirty_suffix = " (dirty)" if status_proc.returncode == 0 and status_proc.stdout.strip() else " (clean)"
    return f"{sha}{dirty_suffix}"


def _validate_prerequisites(serena_root: pathlib.Path, server_repo: pathlib.Path) -> pathlib.Path:
    if not serena_root.is_dir():
        raise RuntimeError(f"Serena repository root does not exist: {serena_root}")
    if not server_repo.is_dir():
        raise RuntimeError(f"Selected MATLAB-language-server checkout does not exist: {server_repo}")

    node_path = shutil.which("node")
    if node_path is None:
        raise RuntimeError("Node.js ('node') is required on PATH for the paired MATLAB contract gate.")

    bundle_path = (server_repo / "out" / "index.js").resolve()
    if not bundle_path.is_file():
        raise RuntimeError(
            f"Built MATLAB-language-server bundle not found at {bundle_path}. Run 'npm run package' in the selected server checkout first."
        )

    harness_path = server_repo / "tests" / "helpers" / "querySymbolsHarness.ts"
    if not harness_path.is_file():
        raise RuntimeError(f"Required TypeScript producer harness missing at {harness_path}.")

    stdio_harness_path = server_repo / "tests" / "helpers" / "querySymbolsStdioHarness.ts"
    if not stdio_harness_path.is_file():
        raise RuntimeError(f"Required TypeScript stdio harness missing at {stdio_harness_path}.")

    fixture_path = server_repo / "tests" / "fixtures" / "matlab-source-revision-v4.json"
    if not fixture_path.is_file():
        raise RuntimeError(f"Required shared v4 fixture file missing at {fixture_path}.")

    tsx_cli = server_repo / "node_modules" / "tsx" / "dist" / "cli.mjs"
    if not tsx_cli.is_file():
        raise RuntimeError(f"Required tsx CLI missing at {tsx_cli}. Run 'npm install' in {server_repo}.")

    adapter_test_file = serena_root / "test" / "solidlsp" / "matlab" / "test_matlab_adapter.py"
    if not adapter_test_file.is_file():
        raise RuntimeError(f"Required Serena adapter test file missing at {adapter_test_file}.")
    adapter_source = adapter_test_file.read_text(encoding="utf-8")
    for test_name in sorted(REQUIRED_TEST_NAMES):
        if f"def {test_name}(" not in adapter_source:
            raise RuntimeError(f"Required integration test {test_name!r} not found in {adapter_test_file}.")

    return bundle_path


def _verify_junit_report(junit_path: pathlib.Path) -> None:
    if not junit_path.is_file():
        raise RuntimeError(f"Pytest did not produce JUnit XML report at {junit_path}.")
    tree = ET.parse(junit_path)
    root = tree.getroot()
    testcases = list(root.iter("testcase"))
    executed_names: set[str] = set()
    skipped: list[str] = []
    failed: list[str] = []

    for tc in testcases:
        name = tc.attrib.get("name", "")
        executed_names.add(name)
        if tc.find("skipped") is not None:
            skipped.append(name)
        if tc.find("failure") is not None or tc.find("error") is not None:
            failed.append(name)

    missing = sorted(REQUIRED_TEST_NAMES - executed_names)
    if missing:
        raise RuntimeError(f"Required paired contract tests did not execute: {missing}")
    if skipped:
        raise RuntimeError(f"Required paired contract tests were skipped (forbidden by release gate): {skipped}")
    if failed:
        raise RuntimeError(f"Required paired contract tests failed: {failed}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify paired Serena and MATLAB-language-server protocol v4 contract without skips.",
    )
    parser.add_argument(
        "--server-repo",
        type=pathlib.Path,
        default=None,
        help="Path to the selected MATLAB-language-server checkout (or set SERENA_MATLAB_SERVER_REPO).",
    )
    args = parser.parse_args(argv)

    serena_root = pathlib.Path(__file__).resolve().parent.parent
    raw_server_repo = args.server_repo or (
        pathlib.Path(os.environ["SERENA_MATLAB_SERVER_REPO"]) if os.environ.get("SERENA_MATLAB_SERVER_REPO") else None
    )
    if raw_server_repo is None:
        raw_server_repo = serena_root.parent / "MATLAB-language-server"
    server_repo = raw_server_repo.resolve()

    bundle_path = _validate_prerequisites(serena_root, server_repo)
    serena_sha = _git_checkout_summary(serena_root)
    server_sha = _git_checkout_summary(server_repo)

    print(f"Serena checkout:                {serena_root} @ {serena_sha}")
    print(f"MATLAB-language-server checkout: {server_repo} @ {server_sha}")
    print(f"Built bundle:                   {bundle_path}")

    env = os.environ.copy()
    env["SERENA_TEST_MATLAB_SERVER_SCRIPT"] = str(bundle_path)

    with tempfile.TemporaryDirectory(prefix="serena-matlab-v4-gate-") as tmp_dir:
        junit_path = pathlib.Path(tmp_dir) / "junit.xml"
        cmd = [
            sys.executable,
            "-B",
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            "-o",
            "addopts=",
            "-v",
            f"--junitxml={junit_path}",
            *REQUIRED_TESTS,
        ]
        proc = subprocess.run(cmd, cwd=str(serena_root), env=env, check=False)
        if proc.returncode != 0:
            print(f"Paired contract gate FAILED (pytest exit code {proc.returncode}).", file=sys.stderr)
            return proc.returncode
        _verify_junit_report(junit_path)

    print("Paired MATLAB analysis protocol v4 release gate PASSED (all required tests executed with 0 skips).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
