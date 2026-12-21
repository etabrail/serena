"""
Cross-repository release gate verifying paired Serena <-> MATLAB-language-server protocol contract.

Requires clean committed source trees in both repositories, validates both shared fixture files
and their protocolVersion, builds the selected server bundle (`npm run package`), compares the built
`out/index.js` artifact and lockfiles, executes all required paired tests without skips, verifies
source trees and built artifact remained unchanged throughout test execution, and optionally writes
a truthful JSON verification receipt.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime
import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from typing import Any

# load the client and test data from this checkout when invoked as a script
if __name__ == "__main__":
    _ROOT = pathlib.Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(_ROOT), str(_ROOT / "src")]

from solidlsp.language_servers.matlab_language_server import MATLAB_ANALYSIS_PROTOCOL_VERSION as PROTOCOL_VERSION
from test.solidlsp.matlab.contract_fixtures import MatlabContractFixture

_PAIRED_CASES_REL_PATH = "test/solidlsp/matlab/paired_cases.txt"


@dataclasses.dataclass(frozen=True, kw_only=True)
class _RepoSnapshot:
    head: str
    clean: bool
    dirty_entries: tuple[str, ...]
    lockfile: bytes | str

    @property
    def lockfile_sha256(self) -> str | None:
        return self.lockfile if isinstance(self.lockfile, str) else None


@dataclasses.dataclass(frozen=True, kw_only=True)
class MatlabContractResult:
    """Complete release assessment for one paired-case JUnit report."""

    required_count: int
    executed_node_ids: tuple[str, ...]
    missing_node_ids: tuple[str, ...]
    repeated_node_ids: tuple[str, ...]
    unexpected_node_ids: tuple[str, ...]
    skipped_node_ids: tuple[str, ...]
    failed_node_ids: tuple[str, ...]
    error_node_ids: tuple[str, ...]
    passed_count: int
    failed_count: int
    error_count: int
    skipped_count: int
    total_count: int

    @property
    def failure_reason(self) -> str | None:
        """First release-blocking outcome in the assessed report, if any."""
        if self.missing_node_ids:
            return f"Required paired contract tests did not execute: {list(self.missing_node_ids)}"
        if self.skipped_node_ids:
            return f"Required paired contract tests were skipped (forbidden): {list(self.skipped_node_ids)}"
        if self.failed_node_ids:
            return f"Required paired contract tests failed: {list(self.failed_node_ids)}"
        if self.error_node_ids:
            return f"Required paired contract tests errored: {list(self.error_node_ids)}"
        if self.unexpected_node_ids:
            return f"Unexpected paired contract tests executed: {list(self.unexpected_node_ids)}"
        if self.repeated_node_ids:
            return f"Required paired contract tests executed more than once: {list(self.repeated_node_ids)}"
        if self.total_count != self.required_count or self.passed_count != self.required_count:
            return (
                f"Paired contract test count mismatch: expected total={self.required_count} and passed={self.required_count}, "
                f"got total={self.total_count}, passed={self.passed_count}."
            )
        return None


class MatlabContractSuite:
    """Ordered paired-case selection and full-node-ID JUnit evaluation."""

    @dataclasses.dataclass(frozen=True)
    class _CaseKey:
        classname: str
        name: str

    def __init__(self, case_file: pathlib.Path) -> None:
        # load the authoritative selection in manifest order
        self.node_ids = tuple(line.strip() for line in case_file.read_text(encoding="utf-8").splitlines() if line.strip())
        self._node_ids_by_case: dict[MatlabContractSuite._CaseKey, str] = {}

        # enforce unambiguous JUnit identities
        for node_id in self.node_ids:
            case = self._case_from_node_id(node_id)
            if case in self._node_ids_by_case:
                raise ValueError(f"Paired case manifest contains a duplicate JUnit identity: {node_id}")
            self._node_ids_by_case[case] = node_id

    @staticmethod
    def _case_from_node_id(node_id: str) -> _CaseKey:
        module_path, separator, name = node_id.partition("::")
        if not separator or not module_path.endswith(".py") or not name:
            raise ValueError(f"Invalid paired pytest node ID: {node_id}")
        return MatlabContractSuite._CaseKey(classname=module_path.removesuffix(".py").replace("/", "."), name=name)

    def _node_id_for_case(self, case: _CaseKey) -> str:
        unexpected_node_id = f"{case.classname.replace('.', '/')}.py::{case.name}"
        return self._node_ids_by_case.get(case, unexpected_node_id)

    def assess_junit(self, junit_path: pathlib.Path) -> MatlabContractResult:
        """Assess every JUnit occurrence against the selected cases without running processes."""
        if not junit_path.is_file():
            raise RuntimeError(f"Pytest did not produce JUnit XML report at {junit_path}.")

        # retain occurrence counts and outcomes until the complete report is assessed
        root = ET.parse(junit_path).getroot()
        occurrences: dict[MatlabContractSuite._CaseKey, int] = {}
        skipped_cases: list[MatlabContractSuite._CaseKey] = []
        failed_cases: list[MatlabContractSuite._CaseKey] = []
        error_cases: list[MatlabContractSuite._CaseKey] = []
        passed_count = 0
        total_count = 0
        for testcase in root.iter("testcase"):
            case = MatlabContractSuite._CaseKey(
                classname=testcase.attrib.get("classname", ""),
                name=testcase.attrib.get("name", ""),
            )
            occurrences[case] = occurrences.get(case, 0) + 1
            total_count += 1
            is_skipped = testcase.find("skipped") is not None
            is_failure = testcase.find("failure") is not None
            is_error = testcase.find("error") is not None
            if is_skipped:
                skipped_cases.append(case)
            if is_failure:
                failed_cases.append(case)
            if is_error:
                error_cases.append(case)
            if not is_skipped and not is_failure and not is_error:
                passed_count += 1

        # expose full selected identities and every release-blocking category
        required_cases = tuple(self._node_ids_by_case)
        missing_node_ids = tuple(self._node_ids_by_case[case] for case in required_cases if case not in occurrences)
        repeated_node_ids = tuple(self._node_ids_by_case[case] for case in required_cases if occurrences.get(case, 0) > 1)
        unexpected_node_ids = tuple(sorted(self._node_id_for_case(case) for case in occurrences if case not in self._node_ids_by_case))
        executed_node_ids = tuple(sorted({self._node_id_for_case(case) for case in occurrences}))
        return MatlabContractResult(
            required_count=len(self.node_ids),
            executed_node_ids=executed_node_ids,
            missing_node_ids=missing_node_ids,
            repeated_node_ids=repeated_node_ids,
            unexpected_node_ids=unexpected_node_ids,
            skipped_node_ids=tuple(sorted({self._node_id_for_case(case) for case in skipped_cases})),
            failed_node_ids=tuple(sorted({self._node_id_for_case(case) for case in failed_cases})),
            error_node_ids=tuple(sorted({self._node_id_for_case(case) for case in error_cases})),
            passed_count=passed_count,
            failed_count=len(failed_cases),
            error_count=len(error_cases),
            skipped_count=len(skipped_cases),
            total_count=total_count,
        )


def _sha256_file(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _capture_repo_snapshot(repo_path: pathlib.Path, lockfile_rel_path: str, *, compare_bytes: bool = False) -> _RepoSnapshot:
    sha_proc = subprocess.run(
        ["git", "-C", str(repo_path), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    if sha_proc.returncode != 0:
        raise RuntimeError(f"Failed to read Git HEAD for {repo_path}: {sha_proc.stderr.strip()}")
    head = sha_proc.stdout.strip()

    status_proc = subprocess.run(
        ["git", "-C", str(repo_path), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=False,
    )
    if status_proc.returncode != 0:
        raise RuntimeError(f"Failed to read Git status for {repo_path}: {status_proc.stderr.strip()}")
    dirty_entries = tuple(line for line in status_proc.stdout.splitlines() if line.strip())

    lockfile_path = repo_path / lockfile_rel_path
    if not lockfile_path.is_file():
        raise RuntimeError(f"Required lockfile missing at {lockfile_path}.")
    lockfile = lockfile_path.read_bytes() if compare_bytes else _sha256_file(lockfile_path)

    return _RepoSnapshot(
        head=head,
        clean=len(dirty_entries) == 0,
        dirty_entries=dirty_entries,
        lockfile=lockfile,
    )


def _resolve_npm_executable() -> str:
    candidates = ("npm.cmd", "npm") if os.name == "nt" else ("npm",)
    for candidate in candidates:
        resolved = shutil.which(candidate)
        if resolved is not None:
            return resolved
    raise RuntimeError(f"Required npm executable ({', '.join(candidates)}) not found on PATH.")


def _validate_prerequisites(serena_root: pathlib.Path, server_repo: pathlib.Path, suite: MatlabContractSuite) -> tuple[str, str, str]:
    if not serena_root.is_dir():
        raise RuntimeError(f"Serena repository root does not exist: {serena_root}")
    if not server_repo.is_dir():
        raise RuntimeError(f"Selected MATLAB-language-server checkout does not exist: {server_repo}")

    node_path = shutil.which("node")
    if node_path is None:
        raise RuntimeError("Node.js ('node') is required on PATH for the paired MATLAB contract gate.")
    node_ver_proc = subprocess.run([node_path, "--version"], capture_output=True, text=True, check=False)
    if node_ver_proc.returncode != 0:
        raise RuntimeError(f"Failed to query Node.js version: {node_ver_proc.stderr.strip()}")
    node_version = node_ver_proc.stdout.strip()

    npm_path = _resolve_npm_executable()

    required_server_files = (
        ("TypeScript producer harness", server_repo / "tests" / "helpers" / "querySymbolsHarness.ts"),
        ("TypeScript paired stdio entry point", server_repo / "tests" / "helpers" / "pairedStdioHarness.ts"),
        ("TypeScript symbol-query stdio harness", server_repo / "tests" / "helpers" / "querySymbolsStdioHarness.ts"),
        ("TypeScript field-analysis stdio harness", server_repo / "tests" / "helpers" / "fieldAnalysisStdioHarness.ts"),
        ("TypeScript navigation stdio harness", server_repo / "tests" / "helpers" / "navigationStdioHarness.ts"),
        ("tsx CLI", server_repo / "node_modules" / "tsx" / "dist" / "cli.mjs"),
    )
    for label, path in required_server_files:
        if not path.is_file():
            raise RuntimeError(f"Required {label} missing at {path}.")

    for fixture in MatlabContractFixture:
        fixture.load(server_repo)

    # Resolve each required test module path directly from its node ID.
    seen_test_files: set[pathlib.Path] = set()
    for node_id in suite.node_ids:
        rel_test_file = node_id.split("::", 1)[0]
        test_file = serena_root / rel_test_file
        if test_file not in seen_test_files:
            seen_test_files.add(test_file)
            if not test_file.is_file():
                raise RuntimeError(f"Required Serena test module missing at {test_file} (for {node_id}).")

    return node_path, node_version, npm_path


def _write_receipt(receipt_path: pathlib.Path | None, record: dict[str, Any]) -> None:
    if receipt_path is None:
        return
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    receipt_path.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=f"Verify paired Serena and MATLAB-language-server protocol v{PROTOCOL_VERSION} contract without skips.",
    )
    parser.add_argument(
        "--server-repo",
        type=pathlib.Path,
        default=None,
        help="Path to the selected MATLAB-language-server checkout (or set SERENA_MATLAB_SERVER_REPO).",
    )
    parser.add_argument(
        "--receipt",
        type=pathlib.Path,
        default=None,
        help="Optional output path for the JSON verification receipt.",
    )
    parser.add_argument("--compare-bytes", action="store_true", help="Compare the complete bundle and lockfile bytes in memory.")
    args = parser.parse_args(argv)

    serena_root = pathlib.Path(__file__).resolve().parent.parent
    raw_server_repo = args.server_repo or (
        pathlib.Path(os.environ["SERENA_MATLAB_SERVER_REPO"]) if os.environ.get("SERENA_MATLAB_SERVER_REPO") else None
    )
    if raw_server_repo is None:
        raw_server_repo = serena_root.parent / "MATLAB-language-server"
    server_repo = raw_server_repo.resolve()
    receipt_path = args.receipt.resolve() if args.receipt is not None else None
    bundle_path = (server_repo / "out" / "index.js").resolve()

    serena_record: dict[str, Any] = {
        "path": str(serena_root),
        "head_before": None,
        "head_after": None,
        "clean_before": None,
        "clean_after": None,
        "uv_lock_sha256_before": None,
        "uv_lock_sha256_after": None,
    }
    server_record: dict[str, Any] = {
        "path": str(server_repo),
        "head_before": None,
        "head_after": None,
        "clean_before": None,
        "clean_after": None,
        "package_lock_sha256_before": None,
        "package_lock_sha256_after": None,
    }
    bundle_record: dict[str, Any] = {
        "path": str(bundle_path),
        "sha256_before": None,
        "sha256_after": None,
        "unchanged": False,
    }
    tests_record: dict[str, Any] = {
        "required_node_ids": [],
        "executed_node_ids": [],
        "missing_node_ids": [],
        "passed_count": 0,
        "failed_count": 0,
        "error_count": 0,
        "skipped_count": 0,
        "total_count": 0,
    }
    record: dict[str, Any] = {
        "protocol_version": PROTOCOL_VERSION,
        "status": "failed",
        "failure_reason": None,
        "timestamp_utc": datetime.datetime.now(datetime.UTC).isoformat(),
        "node_version": None,
        "serena": serena_record,
        "server": server_record,
        "bundle": bundle_record,
        "tests": tests_record,
    }

    def fail(reason: str, exit_code: int = 1) -> int:
        record["status"] = "failed"
        record["failure_reason"] = reason
        record["timestamp_utc"] = datetime.datetime.now(datetime.UTC).isoformat()
        _write_receipt(receipt_path, record)
        print(f"Paired MATLAB analysis protocol v{PROTOCOL_VERSION} release gate FAILED: {reason}", file=sys.stderr)
        return exit_code

    try:
        # 1. Validate tools, files, and initial clean committed state.
        suite = MatlabContractSuite(serena_root / _PAIRED_CASES_REL_PATH)
        tests_record["required_node_ids"] = list(suite.node_ids)
        _node_path, node_version, npm_path = _validate_prerequisites(serena_root, server_repo, suite)
        record["node_version"] = node_version
        if args.compare_bytes:
            record["comparison"] = "byte-for-byte"

        serena_before = _capture_repo_snapshot(serena_root, "uv.lock", compare_bytes=args.compare_bytes)
        server_before = _capture_repo_snapshot(server_repo, "package-lock.json", compare_bytes=args.compare_bytes)
        record["serena"]["head_before"] = serena_before.head
        record["serena"]["clean_before"] = serena_before.clean
        record["serena"]["uv_lock_sha256_before"] = serena_before.lockfile_sha256
        record["server"]["head_before"] = server_before.head
        record["server"]["clean_before"] = server_before.clean
        record["server"]["package_lock_sha256_before"] = server_before.lockfile_sha256

        if not serena_before.clean:
            return fail(f"Serena checkout is not clean before gate execution: {list(serena_before.dirty_entries)}")
        if not server_before.clean:
            return fail(f"MATLAB-language-server checkout is not clean before gate execution: {list(server_before.dirty_entries)}")

        print(f"Serena checkout:                 {serena_root} @ {serena_before.head} (clean)")
        print(f"MATLAB-language-server checkout: {server_repo} @ {server_before.head} (clean)")
        print(f"Node.js version:                 {node_version}")

        # 2. Build the selected server bundle fresh from committed source.
        build_proc = subprocess.run([npm_path, "run", "package"], cwd=str(server_repo), check=False)
        if build_proc.returncode != 0:
            return fail(f"Server bundle build ('npm run package') failed with exit code {build_proc.returncode}.", build_proc.returncode)

        if not bundle_path.is_file():
            return fail(f"Server bundle build succeeded but expected artifact is missing at {bundle_path}.")

        # 3. Capture the tested bundle before starting the suite.
        bundle_before = bundle_path.read_bytes() if args.compare_bytes else _sha256_file(bundle_path)
        if isinstance(bundle_before, str):
            record["bundle"]["sha256_before"] = bundle_before
        print(f"Built bundle:                    {bundle_path}")

        # 4. Execute all required paired tests against the built bundle.
        # prefer the checkout recorded in the receipt over any other editable installation
        env = os.environ.copy()
        client_src = str(serena_root / "src")
        inherited_path = env.get("PYTHONPATH")
        env["PYTHONPATH"] = os.pathsep.join((client_src, inherited_path)) if inherited_path else client_src
        env["SERENA_TEST_MATLAB_SERVER_SCRIPT"] = str(bundle_path)

        with tempfile.TemporaryDirectory(prefix=f"serena-matlab-v{PROTOCOL_VERSION}-gate-") as tmp_dir:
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
                f"@{_PAIRED_CASES_REL_PATH}",
            ]
            test_proc = subprocess.run(cmd, cwd=str(serena_root), env=env, check=False)

            junit_result: MatlabContractResult | None = None
            if junit_path.is_file():
                junit_result = suite.assess_junit(junit_path)
                record["tests"]["executed_node_ids"] = list(junit_result.executed_node_ids)
                record["tests"]["missing_node_ids"] = list(junit_result.missing_node_ids)
                record["tests"]["passed_count"] = junit_result.passed_count
                record["tests"]["failed_count"] = junit_result.failed_count
                record["tests"]["error_count"] = junit_result.error_count
                record["tests"]["skipped_count"] = junit_result.skipped_count
                record["tests"]["total_count"] = junit_result.total_count

            if test_proc.returncode != 0:
                return fail(f"Pytest exited with code {test_proc.returncode}.", test_proc.returncode)

            if junit_result is None:
                return fail(f"Pytest did not produce JUnit XML report at {junit_path}.")
            if junit_result.failure_reason is not None:
                return fail(junit_result.failure_reason)

        # 5. Re-verify source trees, lockfiles, and built bundle remained unchanged throughout test execution.
        serena_after = _capture_repo_snapshot(serena_root, "uv.lock", compare_bytes=args.compare_bytes)
        server_after = _capture_repo_snapshot(server_repo, "package-lock.json", compare_bytes=args.compare_bytes)
        record["serena"]["head_after"] = serena_after.head
        record["serena"]["clean_after"] = serena_after.clean
        record["serena"]["uv_lock_sha256_after"] = serena_after.lockfile_sha256
        record["server"]["head_after"] = server_after.head
        record["server"]["clean_after"] = server_after.clean
        record["server"]["package_lock_sha256_after"] = server_after.lockfile_sha256

        if not bundle_path.is_file():
            return fail(f"Built bundle disappeared during test execution: {bundle_path}")
        bundle_after = bundle_path.read_bytes() if args.compare_bytes else _sha256_file(bundle_path)
        if isinstance(bundle_after, str):
            record["bundle"]["sha256_after"] = bundle_after
        record["bundle"]["unchanged"] = bundle_after == bundle_before
        if args.compare_bytes:
            record["serena"]["uv_lock_unchanged"] = serena_after.lockfile == serena_before.lockfile
            record["server"]["package_lock_unchanged"] = server_after.lockfile == server_before.lockfile

        if serena_after.head != serena_before.head or not serena_after.clean:
            return fail(
                f"Serena repository changed during gate execution "
                f"(head {serena_before.head} -> {serena_after.head}, clean={serena_after.clean})."
            )
        if serena_after.lockfile != serena_before.lockfile:
            return fail("Serena uv.lock changed during gate execution.")
        if server_after.head != server_before.head or not server_after.clean:
            return fail(
                f"MATLAB-language-server repository changed during gate execution "
                f"(head {server_before.head} -> {server_after.head}, clean={server_after.clean})."
            )
        if server_after.lockfile != server_before.lockfile:
            return fail("MATLAB-language-server package-lock.json changed during gate execution.")
        if bundle_after != bundle_before:
            return fail("Built bundle changed during test execution.")

    except Exception as exc:
        return fail(str(exc))

    record["status"] = "passed"
    record["failure_reason"] = None
    record["timestamp_utc"] = datetime.datetime.now(datetime.UTC).isoformat()
    _write_receipt(receipt_path, record)
    print(
        f"Paired MATLAB analysis protocol v{PROTOCOL_VERSION} release gate PASSED "
        f"(all {len(suite.node_ids)} required tests executed with 0 skips)."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
