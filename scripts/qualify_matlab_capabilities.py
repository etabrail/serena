"""Self-contained, private-repo-independent MCP qualification for Phase 2 and Phase 3 MATLAB capabilities."""

# SPDX-License-Identifier: MIT

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import TextContent

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.stage_matlab_pair import Profile, write_json

OPTIONAL_TOOLS = (
    "find_type_hierarchy",
    "format_file",
    "get_code_actions",
    "apply_code_action",
    "find_impacted_tests",
)


def require(ok: bool, message: str) -> None:
    if not ok:
        raise RuntimeError(message)


def parse_json_payload(answer: str) -> Any:
    """Parse JSON from a raw, warning-prefixed, or compact-label-prefixed Serena tool response."""
    trimmed = answer.strip()
    if trimmed.startswith(("{", "[")):
        return json.loads(trimmed)
    lines = trimmed.splitlines()
    for idx in range(1, len(lines)):
        candidate = "\n".join(lines[idx:]).strip()
        if candidate.startswith(("{", "[")):
            return json.loads(candidate)
    raise RuntimeError(f"Expected JSON payload in response:\n{answer[:600]}")


def create_synthetic_workspace(root: Path) -> None:
    """Create a deterministic synthetic MATLAB workspace exercising all Phase 2 & Phase 3 capabilities."""
    root.mkdir(parents=True, exist_ok=True)
    serena_dir = root / ".serena"
    serena_dir.mkdir(exist_ok=True)
    (serena_dir / "project.yml").write_text(
        "project_name: matlab_capability_qual\n"
        "languages:\n"
        "  - matlab\n"
        "included_optional_tools:\n"
        + "".join(f"  - {t}\n" for t in OPTIONAL_TOOLS)
        + "included_apis:\n"
        + "".join(f"  - lsp.{t}\n" for t in OPTIONAL_TOOLS),
        encoding="utf-8",
    )

    # 1. Type hierarchy: supertypes, subtypes, Sealed, AllowedSubclasses
    (root / "BaseModel.m").write_text(
        "classdef BaseModel\n    methods\n        function y = compute(~, x)\n            y = x;\n        end\n    end\nend\n",
        encoding="utf-8",
    )
    (root / "DerivedModel.m").write_text(
        "classdef DerivedModel < BaseModel\n"
        "    methods\n"
        "        function y = compute(~, x)\n"
        "            y = x * 2;\n"
        "        end\n"
        "    end\n"
        "end\n",
        encoding="utf-8",
    )
    (root / "SealedModel.m").write_text("classdef (Sealed) SealedModel < DerivedModel\nend\n", encoding="utf-8")
    (root / "IllegalSub.m").write_text("classdef IllegalSub < SealedModel\nend\n", encoding="utf-8")
    (root / "AllowedBase.m").write_text("classdef (AllowedSubclasses = {?AllowedSub}) AllowedBase\nend\n", encoding="utf-8")
    (root / "AllowedSub.m").write_text("classdef AllowedSub < AllowedBase\nend\n", encoding="utf-8")
    (root / "DisallowedSub.m").write_text("classdef DisallowedSub < AllowedBase\nend\n", encoding="utf-8")

    # 2. arguments (Output) + Name-Value struct (omitted positional, Repeating, struct(a=1))
    (root / "makeModel.m").write_text(
        "function m = makeModel()\n    arguments (Output)\n        m (1,1) DerivedModel\n    end\n    m = DerivedModel();\nend\n",
        encoding="utf-8",
    )
    (root / "runWorkflow.m").write_text(
        "function y = runWorkflow(x)\n    m = makeModel();\n    y = m.compute(x);\nend\n",
        encoding="utf-8",
    )
    (root / "runSolver.m").write_text(
        "function out = runSolver(x, opts)\n"
        "    arguments\n"
        "        x double = 1\n"
        "        opts.Tol (1,1) double = 1e-6\n"
        "        opts.MaxIter (1,1) double = 100\n"
        "    end\n"
        "    out = x * opts.Tol + opts.MaxIter;\n"
        "end\n",
        encoding="utf-8",
    )
    (root / "callSolver.m").write_text(
        "function out = callSolver(x)\n    s = struct(Tol=1e-4, UnusedKnob=99);\n    out = runSolver(x, s) + runSolver(Tol=1e-5);\nend\n",
        encoding="utf-8",
    )
    (root / "runRepeat.m").write_text(
        "function out = runRepeat(varargin, opts)\n"
        "    arguments (Repeating)\n"
        "        varargin\n"
        "    end\n"
        "    arguments\n"
        "        opts.Scale (1,1) double = 1\n"
        "    end\n"
        "    out = numel(varargin) * opts.Scale;\n"
        "end\n",
        encoding="utf-8",
    )
    (root / "callRepeat.m").write_text(
        "function out = callRepeat()\n    out = runRepeat(1, 2, Scale=3);\nend\n",
        encoding="utf-8",
    )

    # 3. Struct contract audit fixtures (missing_required_field, unchecked_conditional_read, nested truncation)
    (root / "auditFlow.m").write_text(
        "function out = auditFlow(flag)\n"
        "    cfg = struct();\n"
        "    cfg.present = 1;\n"
        "    if flag\n"
        "        cfg.maybeVal = 2;\n"
        "    end\n"
        "    cfg.deep.leaf = 3;\n"
        "    out = auditConsumer(cfg);\n"
        "end\n",
        encoding="utf-8",
    )
    (root / "auditConsumer.m").write_text(
        "function y = auditConsumer(cfg)\n    y = cfg.present + cfg.missingReq + cfg.maybeVal;\nend\n",
        encoding="utf-8",
    )

    # 4. Canonical formatting fixture: CRLF + UTF-8 BOM + broken indentation
    (root / "messyBom.m").write_bytes(b"\xef\xbb\xbffunction y = messyBom(x)\r\nif x > 0\r\ny = x + 1;\r\nelse\r\ny = 0;\r\nend\r\nend\r\n")

    # 5. Live MLINT (CAN FIX) fixtures (primary + TOCTOU refusal target)
    (root / "lintFix.m").write_text("function y = lintFix(x)\n    y = x + 1\nend\n", encoding="utf-8")
    (root / "lintToctou.m").write_text("function y = lintToctou(x)\n    y = x + 2\nend\n", encoding="utf-8")

    # 6. Static test-impact fixtures (complete multi-hop + partial on untyped instance method)
    (root / "helper.m").write_text("function y = helper(x)\n    y = x + 1;\nend\n", encoding="utf-8")
    (root / "wrapper.m").write_text("function y = wrapper(x)\n    y = helper(x) * 2;\nend\n", encoding="utf-8")
    (root / "WrapperTest.m").write_text(
        "classdef WrapperTest < matlab.unittest.TestCase\n"
        "    methods (Test)\n"
        "        function testWrapper(testCase)\n"
        "            testCase.verifyEqual(wrapper(2), 6);\n"
        "        end\n"
        "    end\n"
        "end\n",
        encoding="utf-8",
    )
    (root / "OtherTest.m").write_text(
        "classdef OtherTest < matlab.unittest.TestCase\n"
        "    methods (Test)\n"
        "        function testUnrelated(testCase)\n"
        "            testCase.verifyEqual(1 + 1, 2);\n"
        "        end\n"
        "    end\n"
        "end\n",
        encoding="utf-8",
    )
    (root / "Worker.m").write_text(
        "classdef Worker\n    methods\n        function y = compute(obj, x)\n            y = x + 1;\n        end\n    end\nend\n",
        encoding="utf-8",
    )
    (root / "untypedRunner.m").write_text(
        "function y = untypedRunner(w, x)\n    y = w.compute(x);\nend\n",
        encoding="utf-8",
    )
    (root / "RunnerTest.m").write_text(
        "classdef RunnerTest < matlab.unittest.TestCase\n"
        "    methods (Test)\n"
        "        function testRunner(testCase)\n"
        "            testCase.verifyEqual(untypedRunner(Worker(), 2), 3);\n"
        "        end\n"
        "    end\n"
        "end\n",
        encoding="utf-8",
    )


class CapabilityRunner:
    def __init__(self, session: ClientSession, interface: str, record: dict[str, Any]) -> None:
        self.session = session
        self.interface = interface
        self.record = record
        self.session_id = ""

    async def call(self, method: str, *, allow_error: bool = False, **params: object) -> tuple[str, float]:
        tool = method
        args: dict[str, object] = dict(params)
        if self.interface == "REPL" and method != "initial_instructions":
            body = ", ".join(f"{k}={v!r}" for k, v in params.items())
            tool = "serena_repl"
            args = {"session": self.session_id, "code": f"s.lsp.{method}({body})"}
        t0 = time.perf_counter()
        reply = await self.session.call_tool(tool, args)
        elapsed = round(time.perf_counter() - t0, 4)
        text = "\n".join(p.text for p in reply.content if isinstance(p, TextContent))
        row = {"operation": method, "wire": tool, "seconds": elapsed, "characters": len(text), "is_error": bool(reply.is_error)}
        self.record["operations"].append(row)
        print(f"[{self.interface}] {method}: {elapsed:.3f}s ({len(text)} chars)", flush=True)
        if not allow_error:
            require(
                not reply.is_error
                and not text.startswith(("Exception:", "Error executing tool", "Traceback", "ValueError:", "SolidLSPException:")),
                f"{method} failed: {text[:500]}",
            )
        return text, elapsed

    async def run_all(self, project: Path) -> None:
        intro, _ = await self.call("initial_instructions")
        if self.interface == "REPL":
            self.session_id = intro.split("Your Serena session id is `", 1)[1].split("`", 1)[0]

        # Warm index with a workspace symbol lookup
        sym_txt, _ = await self.call("find_symbol", name_path_pattern="DerivedModel", require_complete=True)
        syms = parse_json_payload(sym_txt)
        require(
            len(syms) == 1 and (syms[0].get("name_path") or syms[0].get("name")) == "DerivedModel",
            f"Unexpected DerivedModel lookup: {syms}",
        )

        # 1. Type hierarchy: supertypes, subtypes, Sealed, AllowedSubclasses
        sup_txt, _ = await self.call(
            "find_type_hierarchy", name_path="DerivedModel", relative_path="DerivedModel.m", direction="supertypes"
        )
        supers = [s.get("name_path") or s.get("name") for s in parse_json_payload(sup_txt)]
        require(supers == ["BaseModel"], f"Expected supertypes ['BaseModel'], got {supers}")

        sub_txt, _ = await self.call("find_type_hierarchy", name_path="DerivedModel", relative_path="DerivedModel.m", direction="subtypes")
        subs = [s.get("name_path") or s.get("name") for s in parse_json_payload(sub_txt)]
        require(subs == ["SealedModel"], f"Expected subtypes ['SealedModel'], got {subs}")

        sealed_txt, _ = await self.call("find_type_hierarchy", name_path="SealedModel", relative_path="SealedModel.m", direction="subtypes")
        sealed_subs = parse_json_payload(sealed_txt)
        require(sealed_subs == [], f"Expected sealed subtypes [], got {sealed_subs}")

        allowed_txt, _ = await self.call(
            "find_type_hierarchy", name_path="AllowedBase", relative_path="AllowedBase.m", direction="subtypes"
        )
        allowed_subs = [s.get("name_path") or s.get("name") for s in parse_json_payload(allowed_txt)]
        require(allowed_subs == ["AllowedSub"], f"Expected AllowedSubclasses ['AllowedSub'], got {allowed_subs}")
        self.record["checks"]["type_hierarchy"] = "passed"

        # 2. arguments (Output) + Name-Value struct (omitted positional, Repeating, struct(a=1))
        out_txt, _ = await self.call(
            "find_outgoing_calls", relative_path="runWorkflow.m", caller_kind="name", name_path="runWorkflow", require_complete=True
        )
        out_json = parse_json_payload(out_txt)
        callee_names = {c["qualified_name"] for c in out_json["workspace_callees"]}
        require(
            "makeModel" in callee_names and any("compute" in n for n in callee_names), f"Missing arguments(Output) callees: {callee_names}"
        )

        opts_txt, cold_shape_s = await self.call(
            "get_struct_shape",
            relative_path="runSolver.m",
            regex=r"function out = runSolver\(x, (opts)\)",
            site_mode="counts",
            require_complete=True,
        )
        opts_json = parse_json_payload(opts_txt)
        require(opts_json["status"] == "complete" and "Tol" in opts_json["fields"] and "MaxIter" in opts_json["fields"], str(opts_json))

        rep_txt, _ = await self.call(
            "get_struct_shape", relative_path="runRepeat.m", regex=r"function out = runRepeat\(varargin, (opts)\)", site_mode="counts"
        )
        rep_json = parse_json_payload(rep_txt)
        require("Scale" in rep_json["fields"], f"Expected Scale in runRepeat opts: {rep_json}")
        self.record["checks"]["arguments_blocks"] = "passed"

        # 7a. Snapshot-keyed cache reuse latency check (warm repeat + cross-file query on unchanged snapshot)
        _, warm_shape_s = await self.call(
            "get_struct_shape",
            relative_path="runSolver.m",
            regex=r"function out = runSolver\(x, (opts)\)",
            site_mode="counts",
            require_complete=True,
        )
        usage_txt, warm_cross_s = await self.call(
            "find_field_path_usages", relative_path="callSolver.m", regex=r"s = struct\((Tol)=1e-4", require_complete=True
        )
        usage_json = parse_json_payload(usage_txt)
        require(usage_json["status"] == "complete", str(usage_json))
        require(warm_shape_s < 0.5, f"Warm repeat get_struct_shape too slow: {warm_shape_s}s (cold={cold_shape_s}s)")
        require(warm_cross_s < 0.5, f"Warm cross-file find_field_path_usages too slow: {warm_cross_s}s")
        self.record["checks"]["snapshot_cache"] = {
            "status": "passed",
            "cold_shape_seconds": cold_shape_s,
            "warm_repeat_seconds": warm_shape_s,
            "warm_cross_file_seconds": warm_cross_s,
        }

        # 3. Struct contract audit (missing required, unchecked conditional, dead write, truncated abstention, flat fallback)
        audit_txt, _ = await self.call(
            "get_struct_shape",
            relative_path="auditFlow.m",
            regex=r"auditConsumer\((cfg)\)",
            site_mode="counts",
            audit_contract=True,
            include_dead_writes=True,
        )
        audit_json = parse_json_payload(audit_txt)
        findings = {(f["kind"], f["path"]) for f in audit_json["contract_audit"]["findings"]}
        require(("missing_required_field", "missingReq") in findings, f"Missing missing_required_field: {findings}")
        require(("unchecked_conditional_read", "maybeVal") in findings, f"Missing unchecked_conditional_read: {findings}")

        dead_txt, _ = await self.call(
            "get_struct_shape",
            relative_path="callSolver.m",
            regex=r"(s) = struct\(",
            site_mode="counts",
            audit_contract=True,
            include_dead_writes=True,
        )
        dead_json = parse_json_payload(dead_txt)
        dead_findings = {(f["kind"], f["path"]) for f in dead_json["contract_audit"]["findings"]}
        require(("dead_write", "UnusedKnob") in dead_findings, f"Expected dead_write on UnusedKnob: {dead_findings}")

        trunc_txt, _ = await self.call(
            "get_struct_shape",
            relative_path="auditFlow.m",
            regex=r"auditConsumer\((cfg)\)",
            max_depth=1,
            site_mode="counts",
            audit_contract=True,
            include_dead_writes=True,
        )
        trunc_json = parse_json_payload(trunc_txt)
        trunc_audit = trunc_json["contract_audit"]
        require(trunc_audit["status"] == "partial", f"Expected partial audit on depth=1 truncation: {trunc_audit}")
        require("deep" in trunc_audit.get("skipped_partial_paths", []), f"Expected 'deep' in skipped_partial_paths: {trunc_audit}")
        require(not any(f["kind"] == "dead_write" and f["path"] == "deep" for f in trunc_audit["findings"]), str(trunc_audit))

        # Compact/flat budget fallback retains contract_audit
        flat_txt, _ = await self.call(
            "get_struct_shape",
            relative_path="auditFlow.m",
            regex=r"auditConsumer\((cfg)\)",
            site_mode="counts",
            audit_contract=True,
            include_dead_writes=True,
            max_answer_chars=650,
        )
        require(len(flat_txt) <= 650, f"Budget exceeded: {len(flat_txt)}")
        require("contract_audit" in flat_txt or "audit=" in flat_txt, f"Audit dropped under tight budget: {flat_txt}")
        self.record["checks"]["struct_contract_audit"] = "passed"

        # 6. Static test-impact selection (run BEFORE mutating files on disk so workspace is clean)
        imp_ok_txt, _ = await self.call("find_impacted_tests", relative_paths=["helper.m"], require_complete=True)
        imp_ok = parse_json_payload(imp_ok_txt)
        require(imp_ok["status"] == "complete", str(imp_ok))
        require(
            [(t["relative_path"], t.get("test_symbol")) for t in imp_ok["impacted_tests"]]
            == [("WrapperTest.m", "WrapperTest/testWrapper")],
            str(imp_ok),
        )
        require("ProcedureName" in imp_ok.get("suggested_command", ""), str(imp_ok))

        imp_partial_txt, _ = await self.call("find_impacted_tests", relative_paths=["Worker.m"])
        imp_partial = parse_json_payload(imp_partial_txt)
        require(imp_partial["status"] == "partial", str(imp_partial))
        require(any(t["relative_path"] == "RunnerTest.m" for t in imp_partial["impacted_tests"]), str(imp_partial))
        require(any(g["kind"] == "unsupported_symbol" for g in imp_partial.get("frontier_gaps", [])), str(imp_partial))

        imp_strict_err, _ = await self.call("find_impacted_tests", relative_paths=["Worker.m"], require_complete=True, allow_error=True)
        require("IncompleteCoverageError" in imp_strict_err or "coverage is partial" in imp_strict_err, imp_strict_err[:300])
        self.record["checks"]["find_impacted_tests"] = "passed"

        # 4. Canonical formatting: dry-run, apply preserving CRLF + single UTF-8 BOM, zero-write no-op
        messy_path = project / "messyBom.m"
        orig_bytes = messy_path.read_bytes()
        fmt_dry_txt, _ = await self.call("format_file", relative_path="messyBom.m", dry_run=True)
        require("Dry-run formatting preview" in fmt_dry_txt and "--- a/messyBom.m" in fmt_dry_txt, fmt_dry_txt[:400])
        require(messy_path.read_bytes() == orig_bytes, "dry_run=True modified disk!")

        fmt_apply_txt, _ = await self.call("format_file", relative_path="messyBom.m", dry_run=False)
        require("Formatted 'messyBom.m'" in fmt_apply_txt, fmt_apply_txt[:400])
        new_bytes = messy_path.read_bytes()
        require(new_bytes.startswith(b"\xef\xbb\xbf"), "UTF-8 BOM was lost!")
        require(not new_bytes.startswith(b"\xef\xbb\xbf\xef\xbb\xbf"), "Double UTF-8 BOM written!")
        require(b"\r\n" in new_bytes and b"\n" not in new_bytes.replace(b"\r\n", b""), f"CRLF not preserved: {new_bytes!r}")

        fmt_noop_txt, _ = await self.call("format_file", relative_path="messyBom.m", dry_run=False)
        require("No formatting changes needed" in fmt_noop_txt, fmt_noop_txt[:400])
        self.record["checks"]["format_file"] = "passed"

        # 5. Live MLINT quick-fix: get_code_actions, dry-run, apply, and TOCTOU refusal
        ca_txt, _ = await self.call("get_code_actions", relative_path="lintFix.m", start_line=1, end_line=1)
        ca_list = parse_json_payload(ca_txt)
        applicable = [a for a in ca_list if a["is_applicable_edit"]]
        require(bool(applicable), f"No applicable MLINT quick-fix returned: {ca_list}")
        action_id = applicable[0]["action_id"]

        lint_path = project / "lintFix.m"
        lint_orig = lint_path.read_text(encoding="utf-8")
        ca_dry_txt, _ = await self.call(
            "apply_code_action", relative_path="lintFix.m", action_id=action_id, start_line=1, end_line=1, dry_run=True
        )
        require("Dry-run preview for code action" in ca_dry_txt, ca_dry_txt[:400])
        require(lint_path.read_text(encoding="utf-8") == lint_orig, "apply_code_action dry_run modified disk!")

        ca_apply_txt, _ = await self.call(
            "apply_code_action", relative_path="lintFix.m", action_id=action_id, start_line=1, end_line=1, dry_run=False
        )
        require("Applied code action" in ca_apply_txt, ca_apply_txt[:400])
        require("y = x + 1;" in lint_path.read_text(encoding="utf-8"), lint_path.read_text(encoding="utf-8"))

        # TOCTOU check: fetch action_id for lintToctou.m, modify file externally, ensure apply refuses cleanly
        toc_txt, _ = await self.call("get_code_actions", relative_path="lintToctou.m", start_line=1, end_line=1)
        toc_actions = [a for a in parse_json_payload(toc_txt) if a["is_applicable_edit"]]
        require(bool(toc_actions), f"Expected MLINT action on lintToctou.m: {toc_txt}")
        toc_id = toc_actions[0]["action_id"]
        toc_path = project / "lintToctou.m"
        mutated_text = "function y = lintToctou(x)\n    y = x + 99;\nend\n"
        toc_path.write_text(mutated_text, encoding="utf-8")
        toc_err, _ = await self.call(
            "apply_code_action", relative_path="lintToctou.m", action_id=toc_id, start_line=1, end_line=1, allow_error=True
        )
        require(
            "No code action matching" in toc_err or "changed on disk" in toc_err or "Error" in toc_err or "ValueError" in toc_err,
            f"Expected stale action refusal, got: {toc_err[:300]}",
        )
        require(toc_path.read_text(encoding="utf-8") == mutated_text, "Stale code action corrupted modified file!")
        self.record["checks"]["code_actions"] = "passed"


async def run_interface(args: argparse.Namespace, interface: str, output_dir: Path) -> dict[str, Any]:
    temp_root = Path(tempfile.mkdtemp(prefix=f"matlab-cap-{interface.lower()}-"))
    record: dict[str, Any] = {"interface": interface, "status": "failed", "checks": {}, "operations": []}
    try:
        project = temp_root / "workspace"
        create_synthetic_workspace(project)
        home = temp_root / "home"
        home.mkdir(parents=True, exist_ok=True)

        common_opts = [
            "--project",
            str(project),
            "--agent-interface",
            interface,
            "--log-level",
            "INFO",
            "--enable-web-dashboard",
            "false",
            "--open-web-dashboard",
            "false",
        ]
        if interface == "tools":
            common_opts += ["--context", "ide"]

        if args.server is not None:
            server_script = (args.server / "out" / "index.js").resolve()
            require(server_script.is_file(), f"Missing server bundle: {server_script}")
            matlab_settings: dict[str, Any] = {
                "server_script": str(server_script),
                "index_workspace": True,
            }
            if args.matlab:
                matlab_settings["matlab_path"] = str(args.matlab)
            write_json(
                home / "serena_config.yml",
                {
                    "projects": [],
                    "language_backend": "LSP",
                    "base_modes": ["interactive", "editing"],
                    "gui_log_window": False,
                    "web_dashboard": False,
                    "trusted_project_path_patterns": [],
                    "ls_specific_settings": {"matlab": matlab_settings},
                },
            )
            env = dict(os.environ, PYTHONIOENCODING="utf-8", SERENA_HOME=str(home))
            if args.matlab:
                env["MATLAB_PATH"] = str(args.matlab)
            serena_bin = Path(sys.executable).with_name("serena.exe" if os.name == "nt" else "serena")
            require(serena_bin.is_file(), f"Missing serena CLI executable next to Python: {serena_bin}")
            params = StdioServerParameters(
                command=str(serena_bin),
                args=["start-mcp-server", *common_opts],
                cwd=project,
                env=env,
            )
        else:
            profile_path = (
                args.profile.resolve()
                if args.profile is not None
                else (args.store / "releases" / args.candidate / "profile.json" if args.candidate else None)
            )
            profile = Profile.load(profile_path) if profile_path is not None else Profile.load(args.store / "active.json")
            profile.create_home(home)
            selector = ["--candidate", profile.name] if (args.candidate or args.profile) else []
            params = StdioServerParameters(
                command=sys.executable,
                args=[
                    str(args.store / "launch.py"),
                    "--store",
                    str(args.store),
                    "launch",
                    *selector,
                    "--probe-home",
                    str(home),
                    "--",
                    *common_opts,
                ],
                cwd=project,
                env=dict(os.environ, PYTHONIOENCODING="utf-8"),
            )

        logfile = output_dir / f"{interface}-capability.log"
        started = time.perf_counter()
        with logfile.open("w", encoding="utf-8") as stream:
            async with stdio_client(params, errlog=stream) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    record["startup_seconds"] = round(time.perf_counter() - started, 3)
                    runner = CapabilityRunner(session, interface, record)
                    await runner.run_all(project)
        record["elapsed_seconds"] = round(time.perf_counter() - started, 3)
        record["status"] = "passed"
    finally:
        shutil.rmtree(temp_root, ignore_errors=True)
    return record


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--store", type=Path, default=Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "SerenaMatlab")
    parser.add_argument("--candidate", help="Staged candidate release name (e.g. r12-v54).")
    parser.add_argument("--profile", type=Path, help="Explicit release profile.json path.")
    parser.add_argument("--server", type=Path, help="Development MATLAB-language-server repo root (bypasses staged store).")
    parser.add_argument("--matlab", type=Path, help="MATLAB installation root (when using --server).")
    parser.add_argument("--interface", choices=["tools", "REPL", "both"], default="both")
    parser.add_argument("--output", type=Path, required=True, help="Directory for logs and capability_receipt.json.")
    args = parser.parse_args()

    output_dir = args.output.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    interfaces = ["tools", "REPL"] if args.interface == "both" else [args.interface]

    results = []
    for iface in interfaces:
        results.append(asyncio.run(run_interface(args, iface, output_dir)))

    receipt = {"status": "passed" if all(r["status"] == "passed" for r in results) else "failed", "results": results}
    write_json(output_dir / "capability_receipt.json", receipt)
    print(json.dumps(receipt, indent=2))
    if receipt["status"] != "passed":
        sys.exit(1)


if __name__ == "__main__":
    main()
