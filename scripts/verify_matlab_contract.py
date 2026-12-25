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
import contextlib
import dataclasses
import datetime
import hashlib
import importlib.util
import json
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterator
from time import perf_counter
from typing import Any, Literal

# load the client and test data from this checkout when invoked as a script
if __name__ == "__main__":
    _ROOT = pathlib.Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(_ROOT), str(_ROOT / "src")]

from solidlsp.language_servers.matlab_language_server import MATLAB_ANALYSIS_PROTOCOL_VERSION as PROTOCOL_VERSION
from test.solidlsp.matlab.contract_fixtures import MatlabContractFixture
from test.solidlsp.matlab.contract_stdio import PAIRED_HARNESS_DIR_ENV

_PAIRED_CASES_REL_PATH = "test/solidlsp/matlab/paired_cases.txt"
_DEFAULT_MAX_WORKERS = 6
_HARNESS_NAMES = ("field", "navigation", "symbols")
_HarnessMode = Literal["split", "source"]


@dataclasses.dataclass(frozen=True, kw_only=True)
class _RepoSnapshot:
    head: str
    clean: bool
    dirty_entries: tuple[str, ...]
    lockfile: bytes | str
    lockfile_sha256: str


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
        bracket_idx = node_id.find("[")
        prefix = node_id[:bracket_idx] if bracket_idx >= 0 else node_id
        param_suffix = node_id[bracket_idx:] if bracket_idx >= 0 else ""
        parts = prefix.split("::")
        if len(parts) < 2 or not parts[0].endswith(".py") or any(not p for p in parts):
            raise ValueError(f"Invalid paired pytest node ID: {node_id}")
        module_class = parts[0].removesuffix(".py").replace("/", ".")
        classname = ".".join([module_class, *parts[1:-1]])
        return MatlabContractSuite._CaseKey(classname=classname, name=parts[-1] + param_suffix)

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


def _is_reparse_link(path: pathlib.Path) -> bool:
    if path.is_symlink():
        return True
    if sys.platform != "win32":
        return False
    isjunction = getattr(os.path, "isjunction", None)
    if isjunction is not None:
        return bool(isjunction(path))
    try:
        st = os.lstat(path)
    except OSError:
        return False
    mount_tag = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
    return bool(getattr(st, "st_reparse_tag", 0) == mount_tag)


def _extended_windows_path(path: pathlib.Path, *, resolve: bool = False) -> str:
    text = str(path.resolve()) if resolve else os.path.abspath(str(path))
    if os.name != "nt" or text.startswith("\\\\?\\"):
        return text
    if text.startswith("\\\\"):
        return "\\\\?\\UNC\\" + text[2:]
    return "\\\\?\\" + text


def _remove_tree(path: pathlib.Path) -> None:
    """Remove a disposable directory tree, clearing read-only attributes and supporting long paths on Windows."""
    if not os.path.lexists(path):
        return
    if _is_reparse_link(path):
        raise OSError(f"Refusing to remove symbolic link or junction: {path}")

    def _retry_readonly(func: Callable[[str], object], target: str, exc: object) -> None:
        if isinstance(exc, PermissionError) and not _is_reparse_link(pathlib.Path(target)):
            mode = stat.S_IRWXU if os.path.isdir(target) else stat.S_IWRITE
            os.chmod(target, mode)
            func(target)
            return
        if isinstance(exc, BaseException):
            raise exc
        raise PermissionError(target)

    target_root = _extended_windows_path(path, resolve=False)
    if sys.version_info >= (3, 12):
        shutil.rmtree(target_root, onexc=_retry_readonly)
    else:

        def _retry_readonly_legacy(
            func: Callable[[str], object],
            target: str,
            exc_info: tuple[type[BaseException], BaseException, object],
        ) -> None:
            _retry_readonly(func, target, exc_info[1])

        shutil.rmtree(target_root, onerror=_retry_readonly_legacy)


@contextlib.contextmanager
def _disposable_run_dir(scratch_parent: pathlib.Path | None, prefix: str) -> Iterator[pathlib.Path]:
    """Create a unique per-run scratch directory and remove it cleanly on exit."""
    created = pathlib.Path(tempfile.mkdtemp(prefix=prefix, dir=str(scratch_parent) if scratch_parent is not None else None))
    try:
        yield created
    finally:
        _remove_tree(created)


def _resolve_scratch_parent(serena_root: pathlib.Path, requested: pathlib.Path | None) -> pathlib.Path | None:
    """Choose the scratch parent, preferring Serena's git-ignored ``tmp`` directory when available."""
    if requested is not None:
        resolved = requested.resolve()
        resolved.mkdir(parents=True, exist_ok=True)
        return resolved

    ignored = subprocess.run(
        ["git", "-C", str(serena_root), "check-ignore", "-q", "tmp/"],
        capture_output=True,
        text=True,
        check=False,
    )
    if ignored.returncode == 0:
        tmp_dir = serena_root / "tmp"
        if _is_reparse_link(tmp_dir) or (tmp_dir.exists() and not tmp_dir.is_dir()):
            raise RuntimeError(f"Expected Serena's ignored tmp path to be a directory, not {tmp_dir}.")
        tmp_dir.mkdir(exist_ok=True)
        return tmp_dir
    return None


def _default_workers() -> int:
    return min(_DEFAULT_MAX_WORKERS, max(1, os.cpu_count() or 1))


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
    if compare_bytes:
        lockfile_bytes = lockfile_path.read_bytes()
        lockfile: bytes | str = lockfile_bytes
        lockfile_sha256 = hashlib.sha256(lockfile_bytes).hexdigest()
    else:
        lockfile_sha256 = _sha256_file(lockfile_path)
        lockfile = lockfile_sha256

    return _RepoSnapshot(
        head=head,
        clean=len(dirty_entries) == 0,
        dirty_entries=dirty_entries,
        lockfile=lockfile,
        lockfile_sha256=lockfile_sha256,
    )


def _resolve_npm_executable() -> str:
    candidates = ("npm.cmd", "npm") if os.name == "nt" else ("npm",)
    for candidate in candidates:
        resolved = shutil.which(candidate)
        if resolved is not None:
            return resolved
    raise RuntimeError(f"Required npm executable ({', '.join(candidates)}) not found on PATH.")


def _validate_prerequisites(
    serena_root: pathlib.Path,
    server_repo: pathlib.Path,
    suite: MatlabContractSuite,
    *,
    harness_mode: _HarnessMode,
) -> tuple[str, str, str]:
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

    required_server_files: list[tuple[str, pathlib.Path]] = [
        ("TypeScript producer harness", server_repo / "tests" / "helpers" / "querySymbolsHarness.ts"),
        ("TypeScript symbol-query stdio harness", server_repo / "tests" / "helpers" / "querySymbolsStdioHarness.ts"),
        ("TypeScript field-analysis stdio harness", server_repo / "tests" / "helpers" / "fieldAnalysisStdioHarness.ts"),
        ("TypeScript navigation stdio harness", server_repo / "tests" / "helpers" / "navigationStdioHarness.ts"),
        ("tsx CLI", server_repo / "node_modules" / "tsx" / "dist" / "cli.mjs"),
    ]
    if harness_mode == "split":
        required_server_files.extend(
            [
                ("paired stdio harness builder", server_repo / "build" / "buildPairedHarnesses.cjs"),
                ("esbuild package", server_repo / "node_modules" / "esbuild" / "package.json"),
            ]
        )
    for label, path in required_server_files:
        if not path.is_file():
            raise RuntimeError(f"Required {label} missing at {path}.")

    for fixture in MatlabContractFixture:
        fixture.load(server_repo)

    # resolve each required test module path directly from its node ID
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
    parser.add_argument(
        "--workers",
        type=int,
        default=_default_workers(),
        help="Number of pytest workers (default: min(6, CPU count); use 1 for serial execution).",
    )
    parser.add_argument(
        "--scratch-parent",
        type=pathlib.Path,
        default=None,
        help="Parent directory for the disposable gate run directory (defaults to Serena's ignored tmp/ when available).",
    )
    parser.add_argument(
        "--harness-mode",
        choices=("split", "source"),
        default="split",
        help="Build focused CommonJS stdio harnesses once ('split', default) or load TypeScript harnesses per process ('source').",
    )
    args = parser.parse_args(argv)

    total_start = perf_counter()
    serena_root = pathlib.Path(__file__).resolve().parent.parent
    raw_server_repo = args.server_repo or (
        pathlib.Path(os.environ["SERENA_MATLAB_SERVER_REPO"]) if os.environ.get("SERENA_MATLAB_SERVER_REPO") else None
    )
    if raw_server_repo is None:
        raw_server_repo = serena_root.parent / "MATLAB-language-server"
    server_repo = raw_server_repo.resolve()
    receipt_path = args.receipt.resolve() if args.receipt is not None else None
    bundle_path = (server_repo / "out" / "index.js").resolve()
    harness_mode: _HarnessMode = args.harness_mode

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
    timings: dict[str, float] = {}
    record: dict[str, Any] = {
        "protocol_version": PROTOCOL_VERSION,
        "status": "failed",
        "failure_reason": None,
        "timestamp_utc": datetime.datetime.now(datetime.UTC).isoformat(),
        "node_version": None,
        "runner": {
            "workers": args.workers,
            "harness_mode": harness_mode,
        },
        "timings_seconds": timings,
        "serena": serena_record,
        "server": server_record,
        "bundle": bundle_record,
        "tests": tests_record,
    }

    def fail(reason: str, exit_code: int = 1) -> int:
        timings["total"] = round(perf_counter() - total_start, 3)
        record["status"] = "failed"
        record["failure_reason"] = reason
        record["timestamp_utc"] = datetime.datetime.now(datetime.UTC).isoformat()
        _write_receipt(receipt_path, record)
        print(f"Paired MATLAB analysis protocol v{PROTOCOL_VERSION} release gate FAILED: {reason}", file=sys.stderr)
        return exit_code

    try:
        # 1. Validate runner options, tools, files, and initial clean committed state.
        preflight_start = perf_counter()
        if args.workers < 1:
            return fail(f"--workers must be >= 1; got {args.workers}.")
        if args.workers > 1 and importlib.util.find_spec("xdist") is None:
            return fail("pytest-xdist is required when --workers > 1 (pass --workers 1 for serial execution).")
        suite = MatlabContractSuite(serena_root / _PAIRED_CASES_REL_PATH)
        tests_record["required_node_ids"] = list(suite.node_ids)
        node_path, node_version, npm_path = _validate_prerequisites(
            serena_root,
            server_repo,
            suite,
            harness_mode=harness_mode,
        )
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
        timings["preflight"] = round(perf_counter() - preflight_start, 3)

        if not serena_before.clean:
            return fail(f"Serena checkout is not clean before gate execution: {list(serena_before.dirty_entries)}")
        if not server_before.clean:
            return fail(f"MATLAB-language-server checkout is not clean before gate execution: {list(server_before.dirty_entries)}")

        print(f"Serena checkout:                 {serena_root} @ {serena_before.head} (clean)")
        print(f"MATLAB-language-server checkout: {server_repo} @ {server_before.head} (clean)")
        print(f"Node.js version:                 {node_version}")
        print(f"Runner:                          {args.workers} worker(s), {harness_mode} harnesses")

        # 2. Build the selected server bundle fresh from committed source.
        package_start = perf_counter()
        build_proc = subprocess.run([npm_path, "run", "package"], cwd=str(server_repo), check=False)
        timings["package"] = round(perf_counter() - package_start, 3)
        if build_proc.returncode != 0:
            return fail(f"Server bundle build ('npm run package') failed with exit code {build_proc.returncode}.", build_proc.returncode)

        if not bundle_path.is_file():
            return fail(f"Server bundle build succeeded but expected artifact is missing at {bundle_path}.")

        # 3. Capture the tested bundle before starting the suite.
        if args.compare_bytes:
            bundle_before_bytes = bundle_path.read_bytes()
            bundle_before: bytes | str = bundle_before_bytes
            bundle_sha_before = hashlib.sha256(bundle_before_bytes).hexdigest()
        else:
            bundle_sha_before = _sha256_file(bundle_path)
            bundle_before = bundle_sha_before
        record["bundle"]["sha256_before"] = bundle_sha_before
        print(f"Built bundle:                    {bundle_path}")

        # 4. Build disposable test harnesses (when in split mode) and execute all required paired tests.
        # prefer the checkout recorded in the receipt over any other editable installation
        env = os.environ.copy()
        client_src = str(serena_root / "src")
        inherited_path = env.get("PYTHONPATH")
        env["PYTHONPATH"] = os.pathsep.join((client_src, inherited_path)) if inherited_path else client_src
        env["SERENA_TEST_MATLAB_SERVER_SCRIPT"] = str(bundle_path)
        env.pop(PAIRED_HARNESS_DIR_ENV, None)

        scratch_parent = _resolve_scratch_parent(serena_root, args.scratch_parent)
        with _disposable_run_dir(scratch_parent, prefix="g-") as run_dir:
            harness_start = perf_counter()
            harnesses_before: dict[str, bytes | str] = {}
            harnesses_dir = run_dir / "harnesses"
            if harness_mode == "split":
                builder = server_repo / "build" / "buildPairedHarnesses.cjs"
                harness_proc = subprocess.run([node_path, str(builder), str(harnesses_dir)], cwd=str(server_repo), check=False)
                timings["harness_build"] = round(perf_counter() - harness_start, 3)
                if harness_proc.returncode != 0:
                    return fail(
                        f"Paired stdio harness build ('build/buildPairedHarnesses.cjs') failed with exit code {harness_proc.returncode}.",
                        harness_proc.returncode,
                    )
                missing_bundles = [name for name in _HARNESS_NAMES if not (harnesses_dir / f"{name}.cjs").is_file()]
                if missing_bundles:
                    return fail(f"Paired stdio harness build missed expected bundles: {missing_bundles}")
                for name in _HARNESS_NAMES:
                    harness_path = harnesses_dir / f"{name}.cjs"
                    harnesses_before[name] = harness_path.read_bytes() if args.compare_bytes else _sha256_file(harness_path)
                env[PAIRED_HARNESS_DIR_ENV] = str(harnesses_dir)
            else:
                timings["harness_build"] = 0.0

            junit_path = run_dir / "junit.xml"
            basetemp_dir = run_dir / "base"
            cmd = [
                sys.executable,
                "-B",
                "-m",
                "pytest",
                "-p",
                "no:cacheprovider",
                "-o",
                "addopts=",
                "-q",
                "--tb=short",
                f"--basetemp={basetemp_dir}",
                f"--junitxml={junit_path}",
            ]
            if args.workers > 1:
                cmd.extend(["-n", str(args.workers), "--dist=worksteal"])
            cmd.append(f"@{_PAIRED_CASES_REL_PATH}")

            pytest_start = perf_counter()
            test_proc = subprocess.run(cmd, cwd=str(serena_root), env=env, check=False)
            timings["pytest"] = round(perf_counter() - pytest_start, 3)

            assess_start = perf_counter()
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
            timings["assess"] = round(perf_counter() - assess_start, 3)

            if harness_mode == "split":
                for name, expected in harnesses_before.items():
                    harness_path = harnesses_dir / f"{name}.cjs"
                    if not harness_path.is_file():
                        return fail(f"Built paired stdio harness disappeared during test execution: {harness_path}")
                    actual = harness_path.read_bytes() if args.compare_bytes else _sha256_file(harness_path)
                    if actual != expected:
                        return fail(f"Built paired stdio harness changed during test execution: {harness_path}")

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
        if args.compare_bytes:
            bundle_after_bytes = bundle_path.read_bytes()
            bundle_after: bytes | str = bundle_after_bytes
            bundle_sha_after = hashlib.sha256(bundle_after_bytes).hexdigest()
        else:
            bundle_sha_after = _sha256_file(bundle_path)
            bundle_after = bundle_sha_after
        record["bundle"]["sha256_after"] = bundle_sha_after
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

    timings["total"] = round(perf_counter() - total_start, 3)
    record["status"] = "passed"
    record["failure_reason"] = None
    record["timestamp_utc"] = datetime.datetime.now(datetime.UTC).isoformat()
    _write_receipt(receipt_path, record)
    print(
        f"Timings (s):                     preflight={timings['preflight']:.2f}, package={timings['package']:.2f}, "
        f"harnesses={timings['harness_build']:.2f}, pytest={timings['pytest']:.2f}, "
        f"assess={timings['assess']:.2f}, total={timings['total']:.2f}"
    )
    print(
        f"Paired MATLAB analysis protocol v{PROTOCOL_VERSION} release gate PASSED "
        f"(all {len(suite.node_ids)} required tests executed with 0 skips)."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
