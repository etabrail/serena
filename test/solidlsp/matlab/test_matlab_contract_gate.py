"""Behavioral tests for scripts/verify_matlab_contract.py paired release gate."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import pathlib
import subprocess
import sys
from collections.abc import Callable
from types import ModuleType
from typing import Any

import pytest

from solidlsp.language_servers.matlab_language_server import MATLAB_ANALYSIS_PROTOCOL_VERSION

_FIXTURE_NAMES = ("matlab-source-revision.json", "matlab-navigation.json")

_GATE_SCRIPT = pathlib.Path(__file__).resolve().parents[3] / "scripts" / "verify_matlab_contract.py"
_REAL_SUBPROCESS_RUN = subprocess.run

_EXTERNAL_TARGET_TEST_NAMES = tuple(
    f"test_runtime_matlab_external_target[{case}-{mode}]"
    for case in ("metadata", "workspace_mex", "builtin", "external_mex", "missing")
    for mode in ("on", "off")
)

_MUTATION_TEST_NAMES = (
    "test_runtime_matlab_mutation_planning[rename]",
    "test_runtime_matlab_mutation_planning[safeDelete]",
    *(
        f"test_runtime_matlab_mutation_evidence[{operation}-{coverage}]"
        for operation in ("rename", "safeDelete")
        for coverage in ("complete", "partial")
    ),
    *(
        f"test_runtime_matlab_mutation_admission[{operation}-{case}]"
        for operation in ("rename", "safeDelete")
        for case in ("admitted", "mixed", "hidden-only", "conditional", "skipped", "limit")
    ),
    *(
        f"test_runtime_matlab_mutation_transaction[{case}]"
        for case in (
            "write-admitted",
            "write-hidden",
            "destination-hidden",
            "stale-admitted",
            "stale-hidden",
            "sync-admitted",
            "sync-hidden",
        )
    ),
    *(
        f"test_runtime_matlab_mutation_directories[{case}]"
        for case in ("nested-delete", "ignored-empty-dir", "intermediate-destination", "directory-stale")
    ),
    *(
        f"test_runtime_matlab_mutation_workspace_roots[{protected}-{operation}-{order}]"
        for protected in ("@Solo", "@Solo/private")
        for operation in ("rename", "safeDelete")
        for order in ("parent-first", "root-first")
    ),
    "test_runtime_matlab_mutation_sibling_workspace_root",
    "test_runtime_matlab_mutation_inventory[rename]",
    "test_runtime_matlab_mutation_inventory[safeDelete]",
    "test_runtime_matlab_mutation_inventory[reject-legacy-token]",
    "test_runtime_matlab_mutation_inventory[immutable-ops]",
    *(
        f"test_runtime_matlab_reference_causes[{case}]"
        for case in ("script", "caller", "missing", "effects", "changed", "local", "ignored", "unrelated")
    ),
    *(
        f"test_runtime_matlab_mutation_blockers[{case}]"
        for case in ("mixed", "two-literals", "hidden", "partial", "direct", "collision", "imports", "metaclass")
    ),
    *(
        f"test_runtime_matlab_rename_resource_conflicts[{case}]"
        for case in ("folders", "ignored-package", "ignored-both", "all-three", "ignored-file", "class-move", "retry", "case-only")
    ),
    *(
        f"test_runtime_matlab_rename_function_conflicts[{case}]"
        for case in ("local", "extra", "primary", "mixed", "nested-target", "two-parents", "parameter", "unrelated", "retry", "fresh")
    ),
    *(
        f"test_runtime_matlab_rename_import_conflicts[{case}]"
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
    ),
    *(
        f"test_runtime_matlab_rename_variable_conflicts[{case}]"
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
    ),
    *(
        f"test_runtime_matlab_rename_exact_imports[{case}]"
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
    ),
    *(
        f"test_runtime_matlab_rename_class_members[{case}]"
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
    ),
    *(
        f"test_runtime_matlab_rename_counted_conflicts[{case}]"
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
    ),
)

_SHAPE_MODES = ("sampled", "counts")

_REVISION_TEST_NAMES = (
    "test_symbol_query_rejects_duplicate_file_identities",
    "test_symbol_body_requires_exact_admitted_revision",
    "test_runtime_matlab_field_path_target_revision",
    *(f"test_runtime_matlab_struct_shape_target_revision[{mode}]" for mode in _SHAPE_MODES),
    *(f"test_runtime_matlab_target_lifecycle[{method}]" for method in ("definition", "references", "implementations", "outgoing")),
    "test_runtime_matlab_field_result_revision[field_path]",
    *(f"test_runtime_matlab_field_result_revision[{mode}]" for mode in _SHAPE_MODES),
    "test_runtime_matlab_verified_field_snippets",
    "test_runtime_matlab_reference_files",
    *(f"test_runtime_matlab_field_path_coverage[{size}]" for size in (39, 40, 41, 80)),
    *(f"test_runtime_matlab_struct_shape_coverage[{mode}-{size}]" for mode in _SHAPE_MODES for size in (39, 40, 41, 80, 500, 501)),
    *(
        f"test_runtime_matlab_struct_shape_sites[{mode}-{case}]"
        for mode in _SHAPE_MODES
        for case in ("flat500", "flat501", "assignments420", "assignments", "excluded_helper", "nested_prefix")
    ),
    *(
        f"test_runtime_matlab_struct_shape_counts[{mode}-{kind}-{case}]"
        for mode in _SHAPE_MODES
        for kind in ("read", "check")
        for case in ("beyond", "admitted", "first", "within", "only", "many", "mixed")
    ),
    *(f"test_runtime_matlab_struct_shape_counts[{mode}-{case}]" for mode in _SHAPE_MODES for case in ("producer", "nested", "stale")),
    *(
        f"test_runtime_matlab_field_coverage[{operation}-{read}-{cause}]"
        for operation in ("field_path", *_SHAPE_MODES)
        for read in ("dynamic", "literal")
        for cause in ("workspace_discovery", "release_unavailable")
    ),
    *(f"test_runtime_matlab_struct_shape_counts[{mode}-{case}]" for mode in _SHAPE_MODES for case in ("dot-admitted", "dot-ignored")),
    *(
        f"test_runtime_matlab_navigation_coverage[{operation}-{case}]"
        for operation in ("references", "implementations")
        for case in ("ignored-match", "ignored-diagnostic")
    ),
    *(
        f"test_runtime_matlab_outgoing_coverage[{calls}-{helper}]"
        for calls in ("resolved", "missing")
        for helper in ("admitted", "ignored")
    ),
    *(f"test_runtime_matlab_outgoing_ambiguity[{case}]" for case in ("admitted", "ignored")),
    *(f"test_runtime_matlab_symbol_coverage[{case}]" for case in ("failed", "skipped", "mixed", "discovery")),
    *(f"test_runtime_matlab_ambiguity[{case}]" for case in ("exact", "receiver-visible", "receiver-mixed", "receiver-hidden")),
)

_REQUIRED_NAMES = [
    "test_runtime_matlab_server_bundle_protocol_handshake_and_teardown",
    "test_runtime_matlab_real_catalog_producer_through_python_adapter",
    "test_runtime_matlab_query_symbols_attempt_budget",
    "test_runtime_matlab_field_path_attempt_budget",
    *(f"test_runtime_matlab_struct_shape_attempt_budget[{mode}]" for mode in _SHAPE_MODES),
    "test_runtime_matlab_declaration_contract",
    "test_runtime_matlab_referencing_symbols_contract",
    "test_runtime_matlab_navigation_input_revision",
    "test_runtime_matlab_navigation_attempt_budget",
    "test_runtime_matlab_implementations_contract",
    "test_runtime_matlab_implementations_consistency_and_attempt_budget",
    "test_runtime_matlab_outgoing_calls_contract",
    "test_runtime_matlab_outgoing_calls_consistency_and_attempt_budget",
    *_EXTERNAL_TARGET_TEST_NAMES,
    *_MUTATION_TEST_NAMES,
    *_REVISION_TEST_NAMES,
]

_REQUIRED_VARIANT_NAMES = (
    "test_runtime_matlab_outgoing_calls_contract",
    "test_runtime_matlab_outgoing_calls_consistency_and_attempt_budget",
    *_EXTERNAL_TARGET_TEST_NAMES,
    *_MUTATION_TEST_NAMES,
    *_REVISION_TEST_NAMES,
)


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
    (serena_repo / "scripts" / "verify_matlab_contract.py").write_text("# placeholder\n", encoding="utf-8")
    (serena_repo / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    client_package = serena_repo / "src" / "solidlsp"
    client_package.mkdir(parents=True)
    (client_package / "__init__.py").touch()
    adapter_test = serena_repo / "test" / "solidlsp" / "matlab" / "test_matlab_adapter.py"
    adapter_test.parent.mkdir(parents=True)
    adapter_test.write_text("# test module resolved from node id\n", encoding="utf-8")
    field_test = serena_repo / "test" / "solidlsp" / "matlab" / "test_matlab_field_analysis_contract.py"
    field_test.write_text("# test module resolved from node id\n", encoding="utf-8")
    nav_test = serena_repo / "test" / "solidlsp" / "matlab" / "test_matlab_navigation_contract.py"
    nav_test.write_text("# test module resolved from node id\n", encoding="utf-8")
    ext_test = serena_repo / "test" / "solidlsp" / "matlab" / "test_matlab_external_targets.py"
    ext_test.write_text("# test module resolved from node id\n", encoding="utf-8")

    adapter_test.with_name("test_matlab_target_revision_contract.py").touch()
    adapter_test.with_name("test_matlab_symbol_coverage_contract.py").touch()
    mutation_test = adapter_test.with_name("test_matlab_mutation_contract.py")
    mutation_test.write_text("# test module resolved from node id\n", encoding="utf-8")

    server_repo.mkdir(parents=True)
    (server_repo / ".gitignore").write_text("out\nnode_modules\n", encoding="utf-8")
    (server_repo / "package.json").write_text('{"name": "matlab-language-server"}\n', encoding="utf-8")
    (server_repo / "package-lock.json").write_text('{"lockfileVersion": 3}\n', encoding="utf-8")
    (server_repo / "tests" / "helpers").mkdir(parents=True)
    (server_repo / "tests" / "helpers" / "querySymbolsHarness.ts").write_text("export {}\n", encoding="utf-8")
    (server_repo / "tests" / "helpers" / "querySymbolsStdioHarness.ts").write_text("export {}\n", encoding="utf-8")
    (server_repo / "tests" / "helpers" / "fieldAnalysisStdioHarness.ts").write_text("export {}\n", encoding="utf-8")
    (server_repo / "tests" / "helpers" / "navigationStdioHarness.ts").write_text("export {}\n", encoding="utf-8")
    (server_repo / "tests" / "fixtures").mkdir(parents=True)
    for name in _FIXTURE_NAMES:
        (server_repo / "tests" / "fixtures" / name).write_text(
            json.dumps({"protocolVersion": MATLAB_ANALYSIS_PROTOCOL_VERSION}), encoding="utf-8"
        )

    # Ignored build output (stale pre-existing bundle) and installed tsx CLI
    (server_repo / "out").mkdir(parents=True)
    (server_repo / "out" / "index.js").write_text("// pre-existing stale bundle\n", encoding="utf-8")
    (server_repo / "node_modules" / "tsx" / "dist").mkdir(parents=True)
    (server_repo / "node_modules" / "tsx" / "dist" / "cli.mjs").write_text("// tsx cli\n", encoding="utf-8")

    serena_head = _init_clean_git_repo(serena_repo)
    server_head = _init_clean_git_repo(server_repo)
    return serena_repo, server_repo, serena_head, server_head


def _write_junit(
    junit_path: pathlib.Path,
    test_names: list[str],
    *,
    skipped: set[str] | None = None,
    failed: set[str] | None = None,
    errored: set[str] | None = None,
) -> None:
    skipped = skipped or set()
    failed = failed or set()
    errored = errored or set()
    lines = ['<?xml version="1.0" encoding="utf-8"?>', f'<testsuite name="pytest" tests="{len(test_names)}">']
    for name in test_names:
        if name in skipped:
            lines.append(f'  <testcase classname="matlab" name="{name}"><skipped message="skipped"/></testcase>')
        elif name in failed:
            lines.append(f'  <testcase classname="matlab" name="{name}"><failure message="failed"/></testcase>')
        elif name in errored:
            lines.append(f'  <testcase classname="matlab" name="{name}"><error message="errored"/></testcase>')
        else:
            lines.append(f'  <testcase classname="matlab" name="{name}"/>')
    lines.append("</testsuite>")
    junit_path.write_text("\n".join(lines), encoding="utf-8")


def _install_fake_process_boundary(
    gate: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    *,
    server_repo: pathlib.Path,
    build_handler: Callable[[list[str]], subprocess.CompletedProcess[str]],
    pytest_handler: Callable[[list[str], pathlib.Path, dict[str, str]], subprocess.CompletedProcess[str]],
) -> None:
    def fake_run(cmd: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        cmd_list = [str(c) for c in cmd]
        exe_name = pathlib.Path(cmd_list[0]).name.lower()
        if exe_name == "git":
            return _REAL_SUBPROCESS_RUN(cmd, *args, **kwargs)
        if exe_name in ("node", "node.exe") and "--version" in cmd_list:
            return subprocess.CompletedProcess(cmd_list, 0, stdout="v22.12.0\n", stderr="")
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
        _write_junit(junit_path, _REQUIRED_NAMES)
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


def test_matlab_contract_gate_rejects_artifact_change_during_tests(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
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
        node_ids = [a for a in cmd if "::" in a]
        _write_junit(junit_path, [nid.split("::")[-1] for nid in node_ids])
        return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")

    _install_fake_process_boundary(
        gate,
        monkeypatch,
        server_repo=server_repo,
        build_handler=build_writes_fresh,
        pytest_handler=pytest_mutates_bundle,
    )

    exit_code = gate.main(["--server-repo", str(server_repo), "--receipt", str(receipt_path)])
    assert exit_code != 0
    receipt = _assert_not_passing_receipt(receipt_path)
    assert receipt["bundle"]["sha256_before"] == hashlib.sha256(fresh_bundle).hexdigest()
    assert receipt["bundle"]["sha256_after"] == hashlib.sha256(mutated_bundle).hexdigest()
    assert receipt["bundle"]["unchanged"] is False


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
        node_ids = [a for a in cmd if "::" in a]
        _write_junit(junit_path, [nid.split("::")[-1] for nid in node_ids])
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
        _write_junit(junit_path, _REQUIRED_NAMES)
        return subprocess.CompletedProcess(cmd, 0)

    _install_fake_process_boundary(
        gate,
        monkeypatch,
        server_repo=server_repo,
        build_handler=lambda cmd: subprocess.CompletedProcess(cmd, 0),
        pytest_handler=check_client,
    )
    assert gate.main(["--server-repo", str(server_repo)]) == 0


def test_matlab_contract_gate_requires_all_tests_without_skips(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Gate must reject missing, skipped, failed, errored, or duplicate tests and emit a passing receipt only when all required cases pass."""
    serena_repo, server_repo, serena_head, server_head = _create_fake_paired_repos(tmp_path)
    gate = _load_gate_module()
    monkeypatch.setattr(gate, "__file__", str(serena_repo / "scripts" / "verify_matlab_contract.py"))
    bundle_path = server_repo / "out" / "index.js"
    fresh_bundle = b"// built artifact for paired check\n"
    expected_bundle_sha = hashlib.sha256(fresh_bundle).hexdigest()

    def build_writes_fresh(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        bundle_path.write_bytes(fresh_bundle)
        return subprocess.CompletedProcess(cmd, 0, stdout="built\n", stderr="")

    # 1. Each required test must fail the gate when missing, skipped, failed, or errored (even if pytest exits 0)
    for new_test in _REQUIRED_VARIANT_NAMES:
        safe_tag = new_test.replace("[", "_").replace("]", "_")
        # Missing
        missing_receipt = tmp_path / f"receipt-missing-{safe_tag}.json"
        _install_fake_process_boundary(
            gate,
            monkeypatch,
            server_repo=server_repo,
            build_handler=build_writes_fresh,
            pytest_handler=lambda cmd, junit_path, _env, omit=new_test: (
                _write_junit(junit_path, [n for n in _REQUIRED_NAMES if n != omit]),
                subprocess.CompletedProcess(cmd, 0, stdout="", stderr=""),
            )[1],
        )
        assert gate.main(["--server-repo", str(server_repo), "--receipt", str(missing_receipt)]) != 0
        _assert_not_passing_receipt(missing_receipt)

        # Skipped
        skipped_receipt = tmp_path / f"receipt-skipped-{safe_tag}.json"
        _install_fake_process_boundary(
            gate,
            monkeypatch,
            server_repo=server_repo,
            build_handler=build_writes_fresh,
            pytest_handler=lambda cmd, junit_path, _env, skip_name=new_test: (
                _write_junit(junit_path, _REQUIRED_NAMES, skipped={skip_name}),
                subprocess.CompletedProcess(cmd, 0, stdout="", stderr=""),
            )[1],
        )
        assert gate.main(["--server-repo", str(server_repo), "--receipt", str(skipped_receipt)]) != 0
        skip_data = _assert_not_passing_receipt(skipped_receipt)
        assert skip_data["tests"]["skipped_count"] == 1

        # Failed (even when simulated pytest exits 0)
        failed_receipt = tmp_path / f"receipt-failed-{safe_tag}.json"
        _install_fake_process_boundary(
            gate,
            monkeypatch,
            server_repo=server_repo,
            build_handler=build_writes_fresh,
            pytest_handler=lambda cmd, junit_path, _env, fail_name=new_test: (
                _write_junit(junit_path, _REQUIRED_NAMES, failed={fail_name}),
                subprocess.CompletedProcess(cmd, 0, stdout="", stderr=""),
            )[1],
        )
        assert gate.main(["--server-repo", str(server_repo), "--receipt", str(failed_receipt)]) != 0
        fail_data = _assert_not_passing_receipt(failed_receipt)
        assert fail_data["tests"]["failed_count"] == 1

        # Errored (even when simulated pytest exits 0)
        errored_receipt = tmp_path / f"receipt-errored-{safe_tag}.json"
        _install_fake_process_boundary(
            gate,
            monkeypatch,
            server_repo=server_repo,
            build_handler=build_writes_fresh,
            pytest_handler=lambda cmd, junit_path, _env, err_name=new_test: (
                _write_junit(junit_path, _REQUIRED_NAMES, errored={err_name}),
                subprocess.CompletedProcess(cmd, 0, stdout="", stderr=""),
            )[1],
        )
        assert gate.main(["--server-repo", str(server_repo), "--receipt", str(errored_receipt)]) != 0
        err_data = _assert_not_passing_receipt(errored_receipt)
        assert err_data["tests"]["error_count"] == 1

    # 2. Duplicate result or extra unexpected test must fail even when simulated pytest exits 0
    dup_receipt = tmp_path / "receipt-duplicate.json"
    _install_fake_process_boundary(
        gate,
        monkeypatch,
        server_repo=server_repo,
        build_handler=build_writes_fresh,
        pytest_handler=lambda cmd, junit_path, _env: (
            _write_junit(junit_path, [*_REQUIRED_NAMES, _REQUIRED_NAMES[0]]),
            subprocess.CompletedProcess(cmd, 0, stdout="", stderr=""),
        )[1],
    )
    assert gate.main(["--server-repo", str(server_repo), "--receipt", str(dup_receipt)]) != 0
    _assert_not_passing_receipt(dup_receipt)

    extra_receipt = tmp_path / "receipt-extra.json"
    _install_fake_process_boundary(
        gate,
        monkeypatch,
        server_repo=server_repo,
        build_handler=build_writes_fresh,
        pytest_handler=lambda cmd, junit_path, _env: (
            _write_junit(junit_path, [*_REQUIRED_NAMES, "test_unexpected_extra"]),
            subprocess.CompletedProcess(cmd, 0, stdout="", stderr=""),
        )[1],
    )
    assert gate.main(["--server-repo", str(server_repo), "--receipt", str(extra_receipt)]) != 0
    _assert_not_passing_receipt(extra_receipt)

    # 3. All required tests pass with clean unchanged repos and built artifact -> exit 0 + truthful passing receipt
    pass_receipt = tmp_path / "receipt-pass.json"
    observed_env_bundle: list[str] = []

    def pytest_all_pass(cmd: list[str], junit_path: pathlib.Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        observed_env_bundle.append(env["SERENA_TEST_MATLAB_SERVER_SCRIPT"])
        node_ids = [a for a in cmd if "::" in a]
        assert len(node_ids) == len(_REQUIRED_NAMES)
        for case in _MUTATION_TEST_NAMES:
            assert f"test/solidlsp/matlab/test_matlab_mutation_contract.py::{case}" in node_ids
        _write_junit(junit_path, [nid.split("::")[-1] for nid in node_ids])
        return subprocess.CompletedProcess(cmd, 0, stdout=f"{len(node_ids)} passed\n", stderr="")

    _install_fake_process_boundary(
        gate,
        monkeypatch,
        server_repo=server_repo,
        build_handler=build_writes_fresh,
        pytest_handler=pytest_all_pass,
    )
    assert gate.main(["--server-repo", str(server_repo), "--receipt", str(pass_receipt)]) == 0
    assert observed_env_bundle == [str(bundle_path.resolve())]
    receipt = json.loads(pass_receipt.read_text(encoding="utf-8"))
    assert receipt["protocol_version"] == MATLAB_ANALYSIS_PROTOCOL_VERSION
    assert receipt["status"] == "passed"
    assert receipt["failure_reason"] is None
    assert receipt["node_version"] == "v22.12.0"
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
    assert receipt["tests"]["passed_count"] == len(_REQUIRED_NAMES)
    assert receipt["tests"]["total_count"] == len(_REQUIRED_NAMES)
    assert receipt["tests"]["failed_count"] == 0
    assert receipt["tests"]["error_count"] == 0
    assert receipt["tests"]["skipped_count"] == 0
    assert set(receipt["tests"]["executed_names"]) == set(_REQUIRED_NAMES)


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
