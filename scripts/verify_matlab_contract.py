"""
Cross-repository release gate verifying paired Serena <-> MATLAB-language-server protocol contract.

Requires clean committed source trees in both repositories, validates both shared fixture files
and their protocolVersion, builds the selected server bundle (`npm run package`), hashes the built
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

_SHAPE_MODES = ("sampled", "counts")

REQUIRED_TESTS: tuple[str, ...] = (
    "test/solidlsp/matlab/test_matlab_adapter.py::test_runtime_matlab_server_bundle_protocol_handshake_and_teardown",
    "test/solidlsp/matlab/test_matlab_adapter.py::test_runtime_matlab_real_catalog_producer_through_python_adapter",
    "test/solidlsp/matlab/test_matlab_adapter.py::test_runtime_matlab_query_symbols_attempt_budget",
    "test/solidlsp/matlab/test_matlab_field_analysis_contract.py::test_runtime_matlab_field_path_attempt_budget",
    *(
        f"test/solidlsp/matlab/test_matlab_field_analysis_contract.py::test_runtime_matlab_struct_shape_attempt_budget[{mode}]"
        for mode in _SHAPE_MODES
    ),
    "test/solidlsp/matlab/test_matlab_navigation_contract.py::test_runtime_matlab_declaration_contract",
    "test/solidlsp/matlab/test_matlab_navigation_contract.py::test_runtime_matlab_referencing_symbols_contract",
    "test/solidlsp/matlab/test_matlab_navigation_contract.py::test_runtime_matlab_navigation_input_revision",
    "test/solidlsp/matlab/test_matlab_navigation_contract.py::test_runtime_matlab_navigation_attempt_budget",
    "test/solidlsp/matlab/test_matlab_navigation_contract.py::test_runtime_matlab_implementations_contract",
    "test/solidlsp/matlab/test_matlab_navigation_contract.py::test_runtime_matlab_implementations_consistency_and_attempt_budget",
    "test/solidlsp/matlab/test_matlab_navigation_contract.py::test_runtime_matlab_outgoing_calls_contract",
    "test/solidlsp/matlab/test_matlab_navigation_contract.py::test_runtime_matlab_outgoing_calls_consistency_and_attempt_budget",
)
REQUIRED_TESTS += tuple(
    f"test/solidlsp/matlab/test_matlab_external_targets.py::test_runtime_matlab_external_target[{case}-{mode}]"
    for case in ("metadata", "workspace_mex", "builtin", "external_mex", "missing")
    for mode in ("on", "off")
)

REQUIRED_TESTS += tuple(
    f"test/solidlsp/matlab/test_matlab_mutation_contract.py::test_runtime_matlab_mutation_planning[{operation}]"
    for operation in ("rename", "safeDelete")
)

REQUIRED_TESTS += (
    "test/solidlsp/matlab/test_matlab_adapter.py::test_symbol_query_rejects_duplicate_file_identities",
    "test/solidlsp/matlab/test_matlab_adapter.py::test_symbol_body_requires_exact_admitted_revision",
    "test/solidlsp/matlab/test_matlab_field_analysis_contract.py::test_runtime_matlab_field_path_target_revision",
    *(
        f"test/solidlsp/matlab/test_matlab_field_analysis_contract.py::test_runtime_matlab_struct_shape_target_revision[{mode}]"
        for mode in _SHAPE_MODES
    ),
    *(
        f"test/solidlsp/matlab/test_matlab_target_revision_contract.py::test_runtime_matlab_target_lifecycle[{method}]"
        for method in ("definition", "references", "implementations", "outgoing")
    ),
    *(
        f"test/solidlsp/matlab/test_matlab_field_analysis_contract.py::test_runtime_matlab_field_result_revision[{operation}]"
        for operation in ("field_path", *_SHAPE_MODES)
    ),
    "test/solidlsp/matlab/test_matlab_field_analysis_contract.py::test_runtime_matlab_verified_field_snippets",
    "test/solidlsp/matlab/test_matlab_navigation_contract.py::test_runtime_matlab_reference_files",
    *(
        f"test/solidlsp/matlab/test_matlab_field_analysis_contract.py::test_runtime_matlab_field_path_coverage[{size}]"
        for size in (39, 40, 41, 80)
    ),
    *(
        f"test/solidlsp/matlab/test_matlab_field_analysis_contract.py::test_runtime_matlab_struct_shape_coverage[{mode}-{size}]"
        for mode in _SHAPE_MODES
        for size in (39, 40, 41, 80, 500, 501)
    ),
    *(
        f"test/solidlsp/matlab/test_matlab_field_analysis_contract.py::test_runtime_matlab_struct_shape_sites[{mode}-{case}]"
        for mode in _SHAPE_MODES
        for case in ("flat500", "flat501", "assignments420", "assignments", "excluded_helper", "nested_prefix")
    ),
    *(
        f"test/solidlsp/matlab/test_matlab_field_analysis_contract.py::test_runtime_matlab_struct_shape_counts[{mode}-{kind}-{case}]"
        for mode in _SHAPE_MODES
        for kind in ("read", "check")
        for case in ("beyond", "admitted", "first", "within", "only", "many", "mixed")
    ),
    *(
        f"test/solidlsp/matlab/test_matlab_field_analysis_contract.py::test_runtime_matlab_struct_shape_counts[{mode}-{case}]"
        for mode in _SHAPE_MODES
        for case in ("producer", "nested", "stale")
    ),
    *(
        f"test/solidlsp/matlab/test_matlab_field_analysis_contract.py::test_runtime_matlab_field_coverage[{operation}-{read}-{cause}]"
        for operation in ("field_path", *_SHAPE_MODES)
        for read in ("dynamic", "literal")
        for cause in ("workspace_discovery", "release_unavailable")
    ),
    *(
        f"test/solidlsp/matlab/test_matlab_field_analysis_contract.py::test_runtime_matlab_struct_shape_counts[{mode}-{case}]"
        for mode in _SHAPE_MODES
        for case in ("dot-admitted", "dot-ignored")
    ),
    *(
        f"test/solidlsp/matlab/test_matlab_navigation_contract.py::test_runtime_matlab_navigation_coverage[{operation}-{case}]"
        for operation in ("references", "implementations")
        for case in ("ignored-match", "ignored-diagnostic")
    ),
    *(
        f"test/solidlsp/matlab/test_matlab_navigation_contract.py::test_runtime_matlab_outgoing_coverage[{calls}-{helper}]"
        for calls in ("resolved", "missing")
        for helper in ("admitted", "ignored")
    ),
    *(
        f"test/solidlsp/matlab/test_matlab_navigation_contract.py::test_runtime_matlab_outgoing_ambiguity[{case}]"
        for case in ("admitted", "ignored")
    ),
    *(
        f"test/solidlsp/matlab/test_matlab_mutation_contract.py::test_runtime_matlab_mutation_evidence[{operation}-{coverage}]"
        for operation in ("rename", "safeDelete")
        for coverage in ("complete", "partial")
    ),
)

REQUIRED_TESTS += tuple(
    f"test/solidlsp/matlab/test_matlab_symbol_coverage_contract.py::test_runtime_matlab_symbol_coverage[{case}]"
    for case in ("failed", "skipped", "mixed", "discovery")
)

REQUIRED_TESTS += tuple(
    f"test/solidlsp/matlab/test_matlab_mutation_contract.py::test_runtime_matlab_mutation_admission[{operation}-{case}]"
    for operation in ("rename", "safeDelete")
    for case in ("admitted", "mixed", "hidden-only", "conditional", "skipped", "limit")
)

REQUIRED_TESTS += tuple(
    f"test/solidlsp/matlab/test_matlab_mutation_contract.py::test_runtime_matlab_mutation_transaction[{case}]"
    for case in ("write-admitted", "write-hidden", "destination-hidden", "stale-admitted", "stale-hidden", "sync-admitted", "sync-hidden")
)

REQUIRED_TESTS += tuple(
    f"test/solidlsp/matlab/test_matlab_mutation_contract.py::test_runtime_matlab_mutation_directories[{case}]"
    for case in ("nested-delete", "ignored-empty-dir", "intermediate-destination", "directory-stale")
)

REQUIRED_TESTS += tuple(
    f"test/solidlsp/matlab/test_matlab_mutation_contract.py::test_runtime_matlab_mutation_workspace_roots[{protected}-{operation}-{order}]"
    for protected in ("@Solo", "@Solo/private")
    for operation in ("rename", "safeDelete")
    for order in ("parent-first", "root-first")
)

REQUIRED_TESTS += ("test/solidlsp/matlab/test_matlab_mutation_contract.py::test_runtime_matlab_mutation_sibling_workspace_root",)

REQUIRED_TESTS += tuple(
    f"test/solidlsp/matlab/test_matlab_mutation_contract.py::test_runtime_matlab_mutation_inventory[{case}]"
    for case in ("rename", "safeDelete", "reject-legacy-token", "immutable-ops")
)

REQUIRED_TESTS += tuple(
    f"test/solidlsp/matlab/test_matlab_navigation_contract.py::test_runtime_matlab_ambiguity[{case}]"
    for case in ("exact", "receiver-visible", "receiver-mixed", "receiver-hidden")
)

REQUIRED_TESTS += tuple(
    f"test/solidlsp/matlab/test_matlab_mutation_contract.py::test_runtime_matlab_reference_causes[{case}]"
    for case in ("script", "caller", "missing", "effects", "changed", "local", "ignored", "unrelated")
)

REQUIRED_TESTS += tuple(
    f"test/solidlsp/matlab/test_matlab_mutation_contract.py::test_runtime_matlab_mutation_blockers[{case}]"
    for case in ("mixed", "two-literals", "hidden", "partial", "direct", "collision", "imports", "metaclass")
)

REQUIRED_TESTS += tuple(
    f"test/solidlsp/matlab/test_matlab_mutation_contract.py::test_runtime_matlab_rename_resource_conflicts[{case}]"
    for case in ("folders", "ignored-package", "ignored-both", "all-three", "ignored-file", "class-move", "retry", "case-only")
)

REQUIRED_TESTS += tuple(
    f"test/solidlsp/matlab/test_matlab_mutation_contract.py::test_runtime_matlab_rename_function_conflicts[{case}]"
    for case in ("local", "extra", "primary", "mixed", "nested-target", "two-parents", "parameter", "unrelated", "retry", "fresh")
)

REQUIRED_TESTS += tuple(
    f"test/solidlsp/matlab/test_matlab_mutation_contract.py::test_runtime_matlab_rename_import_conflicts[{case}]"
    for case in (
        "single",
        "inherited",
        "mixed",
        "siblings",
        "override",
        "parameter",
        "quoted",
        "multi",
        "both",
        "wildcard",
        "retry",
        "fresh",
    )
)

REQUIRED_TESTS += tuple(
    f"test/solidlsp/matlab/test_matlab_mutation_contract.py::test_runtime_matlab_rename_variable_conflicts[{case}]"
    for case in (
        "single",
        "inherited",
        "shadow",
        "mixed",
        "siblings",
        "write",
        "shared",
        "parameter",
        "persistent",
        "global",
        "output",
        "field",
        "script",
        "shield",
        "retry",
        "fresh",
    )
)

REQUIRED_TESTS += tuple(
    f"test/solidlsp/matlab/test_matlab_mutation_contract.py::test_runtime_matlab_rename_exact_imports[{case}]"
    for case in (
        "other_first",
        "target_first",
        "mixed",
        "quoted",
        "repeated",
        "inherited",
        "override",
        "own_target",
        "shield",
        "script",
        "nested",
        "separate",
        "private",
        "retry",
        "fresh",
        "private_fresh",
    )
)

REQUIRED_TESTS += tuple(
    f"test/solidlsp/matlab/test_matlab_mutation_contract.py::test_runtime_matlab_rename_class_members[{case}]"
    for case in (
        "external",
        "indexed_hidden",
        "disk_only",
        "private_static",
        "private_method",
        "private_property",
        "late_hidden",
        "late_visible",
        "free",
        "ordinary_folder",
        "class_move",
        "constructor",
        "implicit",
        "prototype",
        "prototype_only",
        "accessors",
        "accessor_edits",
        "retry",
    )
)

REQUIRED_TESTS += tuple(
    f"test/solidlsp/matlab/test_matlab_mutation_contract.py::test_runtime_matlab_rename_counted_conflicts[{case}]"
    for case in (
        "builtin",
        "model",
        "repeated_path",
        "distinct_paths",
        "exact_then_wildcard",
        "wildcard_then_exact",
        "two_calls",
        "hidden_caller",
        "retry",
        "fresh",
        "scoped",
    )
)

REQUIRED_TEST_NAMES: frozenset[str] = frozenset(test_id.split("::")[-1] for test_id in REQUIRED_TESTS)


@dataclasses.dataclass(frozen=True, kw_only=True)
class _RepoSnapshot:
    head: str
    clean: bool
    dirty_entries: tuple[str, ...]
    lockfile_sha256: str


@dataclasses.dataclass(frozen=True, kw_only=True)
class _JUnitSummary:
    executed_names: tuple[str, ...]
    passed_count: int
    failed_count: int
    error_count: int
    skipped_count: int
    total_count: int
    missing_required: tuple[str, ...]
    skipped_names: tuple[str, ...]
    failed_names: tuple[str, ...]
    error_names: tuple[str, ...]


def _sha256_file(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _capture_repo_snapshot(repo_path: pathlib.Path, lockfile_rel_path: str) -> _RepoSnapshot:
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
    lockfile_sha256 = _sha256_file(lockfile_path)

    return _RepoSnapshot(
        head=head,
        clean=len(dirty_entries) == 0,
        dirty_entries=dirty_entries,
        lockfile_sha256=lockfile_sha256,
    )


def _resolve_npm_executable() -> str:
    candidates = ("npm.cmd", "npm") if os.name == "nt" else ("npm",)
    for candidate in candidates:
        resolved = shutil.which(candidate)
        if resolved is not None:
            return resolved
    raise RuntimeError(f"Required npm executable ({', '.join(candidates)}) not found on PATH.")


def _validate_prerequisites(serena_root: pathlib.Path, server_repo: pathlib.Path) -> tuple[str, str, str]:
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
    for node_id in REQUIRED_TESTS:
        rel_test_file = node_id.split("::", 1)[0]
        test_file = serena_root / rel_test_file
        if test_file not in seen_test_files:
            seen_test_files.add(test_file)
            if not test_file.is_file():
                raise RuntimeError(f"Required Serena test module missing at {test_file} (for {node_id}).")

    return node_path, node_version, npm_path


def _parse_junit_report(junit_path: pathlib.Path) -> _JUnitSummary:
    if not junit_path.is_file():
        raise RuntimeError(f"Pytest did not produce JUnit XML report at {junit_path}.")
    tree = ET.parse(junit_path)
    root = tree.getroot()
    testcases = list(root.iter("testcase"))

    executed_names: list[str] = []
    skipped_names: list[str] = []
    failed_names: list[str] = []
    error_names: list[str] = []
    passed_count = 0

    for tc in testcases:
        name = tc.attrib.get("name", "")
        executed_names.append(name)
        is_skipped = tc.find("skipped") is not None
        is_failure = tc.find("failure") is not None
        is_error = tc.find("error") is not None
        if is_skipped:
            skipped_names.append(name)
        if is_failure:
            failed_names.append(name)
        if is_error:
            error_names.append(name)
        if not is_skipped and not is_failure and not is_error:
            passed_count += 1

    missing_required = tuple(sorted(REQUIRED_TEST_NAMES - set(executed_names)))
    return _JUnitSummary(
        executed_names=tuple(sorted(set(executed_names))),
        passed_count=passed_count,
        failed_count=len(failed_names),
        error_count=len(error_names),
        skipped_count=len(skipped_names),
        total_count=len(testcases),
        missing_required=missing_required,
        skipped_names=tuple(skipped_names),
        failed_names=tuple(failed_names),
        error_names=tuple(error_names),
    )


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
        "required_node_ids": list(REQUIRED_TESTS),
        "required_names": sorted(REQUIRED_TEST_NAMES),
        "executed_names": [],
        "missing_required": [],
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
        _node_path, node_version, npm_path = _validate_prerequisites(serena_root, server_repo)
        record["node_version"] = node_version

        serena_before = _capture_repo_snapshot(serena_root, "uv.lock")
        server_before = _capture_repo_snapshot(server_repo, "package-lock.json")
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

        # 3. Hash the built bundle before test execution.
        bundle_sha_before = _sha256_file(bundle_path)
        record["bundle"]["sha256_before"] = bundle_sha_before
        print(f"Built bundle:                    {bundle_path} (sha256={bundle_sha_before})")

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
                *REQUIRED_TESTS,
            ]
            test_proc = subprocess.run(cmd, cwd=str(serena_root), env=env, check=False)

            junit_summary: _JUnitSummary | None = None
            if junit_path.is_file():
                junit_summary = _parse_junit_report(junit_path)
                record["tests"]["executed_names"] = list(junit_summary.executed_names)
                record["tests"]["missing_required"] = list(junit_summary.missing_required)
                record["tests"]["passed_count"] = junit_summary.passed_count
                record["tests"]["failed_count"] = junit_summary.failed_count
                record["tests"]["error_count"] = junit_summary.error_count
                record["tests"]["skipped_count"] = junit_summary.skipped_count
                record["tests"]["total_count"] = junit_summary.total_count

            if test_proc.returncode != 0:
                return fail(f"Pytest exited with code {test_proc.returncode}.", test_proc.returncode)

            if junit_summary is None:
                return fail(f"Pytest did not produce JUnit XML report at {junit_path}.")
            if junit_summary.missing_required:
                return fail(f"Required paired contract tests did not execute: {list(junit_summary.missing_required)}")
            if junit_summary.skipped_names:
                return fail(f"Required paired contract tests were skipped (forbidden): {list(junit_summary.skipped_names)}")
            if junit_summary.failed_names:
                return fail(f"Required paired contract tests failed: {list(junit_summary.failed_names)}")
            if junit_summary.error_names:
                return fail(f"Required paired contract tests errored: {list(junit_summary.error_names)}")
            expected_count = len(REQUIRED_TESTS)
            executed_set = set(junit_summary.executed_names)
            unexpected_names = sorted(executed_set - REQUIRED_TEST_NAMES)
            if unexpected_names:
                return fail(f"Unexpected paired contract test names executed: {unexpected_names}")
            if executed_set != REQUIRED_TEST_NAMES:
                return fail(
                    f"Executed test name set does not match required set (expected {len(REQUIRED_TEST_NAMES)}, got {len(executed_set)})."
                )
            if junit_summary.total_count != expected_count or junit_summary.passed_count != expected_count:
                return fail(
                    f"Paired contract test count mismatch: expected total={expected_count} and passed={expected_count}, "
                    f"got total={junit_summary.total_count}, passed={junit_summary.passed_count}."
                )

        # 5. Re-verify source trees, lockfiles, and built bundle remained unchanged throughout test execution.
        serena_after = _capture_repo_snapshot(serena_root, "uv.lock")
        server_after = _capture_repo_snapshot(server_repo, "package-lock.json")
        record["serena"]["head_after"] = serena_after.head
        record["serena"]["clean_after"] = serena_after.clean
        record["serena"]["uv_lock_sha256_after"] = serena_after.lockfile_sha256
        record["server"]["head_after"] = server_after.head
        record["server"]["clean_after"] = server_after.clean
        record["server"]["package_lock_sha256_after"] = server_after.lockfile_sha256

        if not bundle_path.is_file():
            return fail(f"Built bundle disappeared during test execution: {bundle_path}")
        bundle_sha_after = _sha256_file(bundle_path)
        record["bundle"]["sha256_after"] = bundle_sha_after
        record["bundle"]["unchanged"] = bundle_sha_after == bundle_sha_before

        if serena_after.head != serena_before.head or not serena_after.clean:
            return fail(
                f"Serena repository changed during gate execution "
                f"(head {serena_before.head} -> {serena_after.head}, clean={serena_after.clean})."
            )
        if serena_after.lockfile_sha256 != serena_before.lockfile_sha256:
            return fail("Serena uv.lock hash changed during gate execution.")
        if server_after.head != server_before.head or not server_after.clean:
            return fail(
                f"MATLAB-language-server repository changed during gate execution "
                f"(head {server_before.head} -> {server_after.head}, clean={server_after.clean})."
            )
        if server_after.lockfile_sha256 != server_before.lockfile_sha256:
            return fail("MATLAB-language-server package-lock.json hash changed during gate execution.")
        if bundle_sha_after != bundle_sha_before:
            return fail(f"Built bundle digest changed during test execution ({bundle_sha_before} -> {bundle_sha_after}).")

    except Exception as exc:
        return fail(str(exc))

    record["status"] = "passed"
    record["failure_reason"] = None
    record["timestamp_utc"] = datetime.datetime.now(datetime.UTC).isoformat()
    _write_receipt(receipt_path, record)
    print(
        f"Paired MATLAB analysis protocol v{PROTOCOL_VERSION} release gate PASSED "
        f"(all {len(REQUIRED_TESTS)} required tests executed with 0 skips)."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
