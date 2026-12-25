"""Self-contained, private-repo-independent MCP qualification for Phase 2 and Phase 3 MATLAB capabilities."""

# SPDX-License-Identifier: MIT

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import subprocess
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
    """Create a deterministic synthetic MATLAB git workspace exercising all Phase 2 & Phase 3 capabilities."""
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

    # 4. Canonical formatting fixtures: CRLF + UTF-8 BOM + range formatting
    (root / "messyBom.m").write_bytes(b"\xef\xbb\xbffunction y = messyBom(x)\r\nif x > 0\r\ny = x + 1;\r\nelse\r\ny = 0;\r\nend\r\nend\r\n")
    (root / "rangeFmt.m").write_text(
        "function y = rangeFmt(x)\nif x > 0\ny = x + 1;\nend\nif x < 0\ny = x - 1;\nend\nend\n",
        encoding="utf-8",
    )

    # 5. Live MLINT (CAN FIX) fixtures (primary + stale-action refusal target)
    (root / "lintFix.m").write_text("function y = lintFix(x)\n    y = x + 1\nend\n", encoding="utf-8")
    (root / "lintStale.m").write_text("function y = lintStale(x)\n    y = x + 2\nend\n", encoding="utf-8")

    # 6. Static test-impact fixtures (complete multi-hop, arguments block inside TestCase, functiontests, untyped partial)
    (root / "helper.m").write_text("function y = helper(x)\n    y = x + 1;\nend\n", encoding="utf-8")
    (root / "wrapper.m").write_text("function y = wrapper(x)\n    y = helper(x) * 2;\nend\n", encoding="utf-8")
    (root / "WrapperTest.m").write_text(
        "classdef WrapperTest < matlab.unittest.TestCase\n"
        "    methods (Test)\n"
        "        function testWithArgs(testCase)\n"
        "            arguments\n"
        "                testCase (1,1) WrapperTest\n"
        "            end\n"
        "            testCase.verifyTrue(true);\n"
        "        end\n"
        "        function testWrapper(testCase)\n"
        "            testCase.verifyEqual(wrapper(2), 6);\n"
        "        end\n"
        "    end\n"
        "end\n",
        encoding="utf-8",
    )
    (root / "fnHelper.m").write_text("function v = fnHelper()\n    v = 42;\nend\n", encoding="utf-8")
    (root / "fnSuiteTest.m").write_text(
        "function tests = fnSuiteTest\n"
        "    tests = functiontests(localfunctions);\n"
        "end\n"
        "function setupOnce(testCase)\n"
        "    testCase.TestData.val = fnHelper();\n"
        "end\n"
        "function testValue(testCase)\n"
        "    verifyEqual(testCase, testCase.TestData.val, 42);\n"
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
    billing_dir = root / "+billing"
    billing_dir.mkdir(exist_ok=True)
    (billing_dir / "TestCase.m").write_text("classdef TestCase\nend\n", encoding="utf-8")
    (billing_dir / "Record.m").write_text("classdef Record\nend\n", encoding="utf-8")
    (root / "Invoice.m").write_text("classdef Invoice < billing.TestCase\nend\n", encoding="utf-8")
    (root / "InvoiceTest.m").write_text(
        "classdef InvoiceTest < matlab.unittest.TestCase\n"
        "    methods (Test)\n"
        "        function testInvoice(tc)\n"
        '            tc.verifyClass(Invoice(), "Invoice");\n'
        "        end\n"
        "    end\n"
        "end\n",
        encoding="utf-8",
    )
    (root / "InvoiceControl.m").write_text("classdef InvoiceControl < billing.Record\nend\n", encoding="utf-8")
    (root / "InvoiceControlTest.m").write_text(
        "classdef InvoiceControlTest < matlab.unittest.TestCase\n"
        "    methods (Test)\n"
        "        function testInvoiceControl(tc)\n"
        '            tc.verifyClass(InvoiceControl(), "InvoiceControl");\n'
        "        end\n"
        "    end\n"
        "end\n",
        encoding="utf-8",
    )
    (root / "paramSeed.m").write_text("function v = paramSeed()\n    v = {1, 2};\nend\n", encoding="utf-8")
    (root / "ParamDefTest.m").write_text(
        "classdef ParamDefTest < matlab.unittest.TestCase\n"
        "    properties (TestParameter)\n"
        "        Val\n"
        "    end\n"
        "    methods (Static, TestParameterDefinition)\n"
        "        function [Val] = defineParams()\n"
        "            Val = paramSeed();\n"
        "        end\n"
        "    end\n"
        "    methods (Test)\n"
        "        function testParam(tc, Val)\n"
        "            tc.verifyGreaterThan(Val, 0);\n"
        "        end\n"
        "    end\n"
        "end\n",
        encoding="utf-8",
    )

    # Initialize git repo so from_git_diff=True is exercised end-to-end
    (root / ".gitignore").write_text(".serena/\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "init", "-q"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "qual@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "Qual Runner"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(root), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(root), "commit", "-q", "-m", "initial"], check=True, capture_output=True)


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

        # 2. arguments (Output) + Name-Value struct (omitted positional, Repeating, struct(a=1)) with cross-file assertions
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
        require(opts_json["status"] == "complete", str(opts_json))
        tol_node = opts_json["fields"]["Tol"]
        max_iter_node = opts_json["fields"]["MaxIter"]
        # Both callers override Tol (struct(Tol=1e-4) + runSolver(Tol=1e-5) omitted-positional NV -> 2 producers);
        # neither overrides MaxIter (arguments default -> 1 producer).
        require(
            tol_node["producer_count"] == 2 and tol_node["reader_count"] == 1,
            f"Expected cross-file Tol producers==2 / readers==1: {tol_node}",
        )
        require(
            max_iter_node["producer_count"] == 1 and max_iter_node["reader_count"] == 1,
            f"Expected default MaxIter producers==1 / readers==1: {max_iter_node}",
        )

        # Verify omitted-positional NV call `runSolver(Tol=1e-5)` links cross-file to `runSolver.m`
        omitted_nv_txt, _ = await self.call(
            "find_field_path_usages",
            relative_path="callSolver.m",
            regex=r"runSolver\((Tol)=1e-5\)",
            require_complete=True,
        )
        omitted_nv_json = parse_json_payload(omitted_nv_txt)
        require(omitted_nv_json["status"] == "complete", str(omitted_nv_json))
        require("runSolver.m" in omitted_nv_json["readers"]["by_file"], f"Expected omitted-positional NV reader: {omitted_nv_json}")

        rep_txt, _ = await self.call(
            "get_struct_shape", relative_path="runRepeat.m", regex=r"function out = runRepeat\(varargin, (opts)\)", site_mode="counts"
        )
        rep_json = parse_json_payload(rep_txt)
        scale_node = rep_json["fields"]["Scale"]
        require(
            scale_node["producer_count"] >= 1 and scale_node["reader_count"] == 1,
            f"Expected Scale producers>=1 / readers==1: {scale_node}",
        )
        rep_usage_txt, _ = await self.call("find_field_path_usages", relative_path="callRepeat.m", regex=r"runRepeat\(1, 2, (Scale)=3\)")
        rep_usage_json = parse_json_payload(rep_usage_txt)
        require("runRepeat.m" in rep_usage_json["readers"]["by_file"], f"Expected repeating NV reader: {rep_usage_json}")
        self.record["checks"]["arguments_blocks"] = "passed"

        # 7. Snapshot-keyed cache reuse latency check (warm repeat + cross-file query on unchanged snapshot)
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
        require("runSolver.m" in usage_json["readers"]["by_file"], f"Expected cross-file reader in runSolver.m: {usage_json}")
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

        # 6. Static test-impact selection (Invoice billing.TestCase vs billing.Record, TestParameterDefinition,
        #    two-suite TestSuite.fromFile command, TestCase after arguments block, functiontests setupOnce,
        #    partial Worker.m, sole Worker/compute unsupported, and from_git_diff)
        imp_inv_txt, _ = await self.call("find_impacted_tests", relative_paths=["Invoice.m"], name_paths=["Invoice"], require_complete=True)
        imp_inv = parse_json_payload(imp_inv_txt)
        require(imp_inv["status"] == "complete", str(imp_inv))
        require(
            [(t["relative_path"], t.get("test_symbol"), t["distance"]) for t in imp_inv["impacted_tests"]]
            == [("InvoiceTest.m", "InvoiceTest/testInvoice", 1)],
            str(imp_inv),
        )
        require(
            imp_inv.get("suggested_command")
            == "matlab -batch \"assertSuccess(runtests('InvoiceTest.m', 'ProcedureName', 'testInvoice'))\"",
            str(imp_inv),
        )

        imp_ctrl_txt, _ = await self.call(
            "find_impacted_tests", relative_paths=["InvoiceControl.m"], name_paths=["InvoiceControl"], require_complete=True
        )
        imp_ctrl = parse_json_payload(imp_ctrl_txt)
        require(imp_ctrl["status"] == "complete", str(imp_ctrl))
        require(
            [(t["relative_path"], t.get("test_symbol"), t["distance"]) for t in imp_ctrl["impacted_tests"]]
            == [("InvoiceControlTest.m", "InvoiceControlTest/testInvoiceControl", 1)],
            str(imp_ctrl),
        )

        # Static TestParameterDefinition selects whole suite
        imp_param_txt, _ = await self.call("find_impacted_tests", relative_paths=["paramSeed.m"], require_complete=True)
        imp_param = parse_json_payload(imp_param_txt)
        require(imp_param["status"] == "complete", str(imp_param))
        require(
            [(t["relative_path"], t.get("test_symbol"), t["test_kind"]) for t in imp_param["impacted_tests"]]
            == [("ParamDefTest.m", "ParamDefTest", "unittest_class")],
            str(imp_param),
        )

        # Multi-seed two-suite procedure selection keeps each procedure bound to its own TestSuite.fromFile
        imp_two_txt, _ = await self.call("find_impacted_tests", relative_paths=["Invoice.m", "helper.m"], require_complete=True)
        imp_two = parse_json_payload(imp_two_txt)
        require(imp_two["status"] == "complete", str(imp_two))
        two_cmd = imp_two.get("suggested_command", "")
        require(
            "matlab.unittest.TestSuite.fromFile('InvoiceTest.m', 'ProcedureName', 'testInvoice')" in two_cmd
            and "matlab.unittest.TestSuite.fromFile('WrapperTest.m', 'ProcedureName', 'testWrapper')" in two_cmd,
            str(imp_two),
        )

        imp_ok_txt, _ = await self.call("find_impacted_tests", relative_paths=["helper.m"], require_complete=True)
        imp_ok = parse_json_payload(imp_ok_txt)
        require(imp_ok["status"] == "complete", str(imp_ok))
        require(
            [(t["relative_path"], t.get("test_symbol")) for t in imp_ok["impacted_tests"]]
            == [("WrapperTest.m", "WrapperTest/testWrapper")],
            str(imp_ok),
        )
        cmd = imp_ok.get("suggested_command", "")
        require("assertSuccess(runtests(" in cmd and "ProcedureName" in cmd, str(imp_ok))

        # functiontests(localfunctions) setupOnce hook detection
        imp_fn_txt, _ = await self.call("find_impacted_tests", relative_paths=["fnHelper.m"], require_complete=True)
        imp_fn = parse_json_payload(imp_fn_txt)
        require(imp_fn["status"] == "complete", str(imp_fn))
        require(
            any(t["relative_path"] == "fnSuiteTest.m" and t["test_kind"] == "function_test" for t in imp_fn["impacted_tests"]), str(imp_fn)
        )

        # Sole public instance method Worker/compute -> unsupported + require_complete refusal
        imp_unsup_txt, _ = await self.call("find_impacted_tests", relative_paths=["Worker.m"], name_paths=["Worker/compute"])
        imp_unsup = parse_json_payload(imp_unsup_txt)
        require(imp_unsup["status"] == "unsupported", str(imp_unsup))
        require(any(g["kind"] == "unsupported_symbol" for g in imp_unsup.get("frontier_gaps", [])), str(imp_unsup))

        imp_partial_txt, _ = await self.call("find_impacted_tests", relative_paths=["Worker.m"])
        imp_partial = parse_json_payload(imp_partial_txt)
        require(imp_partial["status"] == "partial", str(imp_partial))
        require(any(t["relative_path"] == "RunnerTest.m" for t in imp_partial["impacted_tests"]), str(imp_partial))
        require(any(g["kind"] == "unsupported_symbol" for g in imp_partial.get("frontier_gaps", [])), str(imp_partial))

        imp_strict_err, _ = await self.call("find_impacted_tests", relative_paths=["Worker.m"], require_complete=True, allow_error=True)
        require("IncompleteCoverageError" in imp_strict_err or "coverage is partial" in imp_strict_err, imp_strict_err[:300])

        # from_git_diff=True on a clean tracked edit to helper.m
        (project / "helper.m").write_text("function y = helper(x)\n    y = x + 2;\nend\n", encoding="utf-8")
        imp_git_txt, _ = await self.call("find_impacted_tests", from_git_diff=True, require_complete=True)
        imp_git = parse_json_payload(imp_git_txt)
        require(imp_git["status"] == "complete", str(imp_git))
        require(any(t["relative_path"] == "WrapperTest.m" for t in imp_git["impacted_tests"]), str(imp_git))
        self.record["checks"]["find_impacted_tests"] = "passed"

        # 4. Canonical formatting: dry-run, apply preserving CRLF + single UTF-8 BOM + real indentation, no-op, and range formatting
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
        require(b"    y = x + 1;\r\n" in new_bytes, f"Expected formatted indentation in messyBom.m: {new_bytes!r}")

        fmt_noop_txt, _ = await self.call("format_file", relative_path="messyBom.m", dry_run=False)
        require("No formatting changes needed" in fmt_noop_txt, fmt_noop_txt[:400])

        # Range formatting: format lines 1..3 only, leaving lines 4..6 untouched
        range_path = project / "rangeFmt.m"
        range_txt, _ = await self.call("format_file", relative_path="rangeFmt.m", start_line=1, end_line=3, dry_run=False)
        require("Formatted 'rangeFmt.m'" in range_txt, range_txt[:400])
        range_after = range_path.read_text(encoding="utf-8")
        require(
            "    y = x + 1;\n" in range_after and "\ny = x - 1;\n" in range_after, f"Range formatting bled outside 1..3: {range_after!r}"
        )
        self.record["checks"]["format_file"] = "passed"

        # 5. Live MLINT quick-fix: get_code_actions, dry-run, apply, and stale action refusal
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

        # Stale action_id refusal: fetch action_id for lintStale.m, modify file externally, ensure refusal with exact message
        stale_txt, _ = await self.call("get_code_actions", relative_path="lintStale.m", start_line=1, end_line=1)
        stale_actions = [a for a in parse_json_payload(stale_txt) if a["is_applicable_edit"]]
        require(bool(stale_actions), f"Expected MLINT action on lintStale.m: {stale_txt}")
        stale_id = stale_actions[0]["action_id"]
        stale_path = project / "lintStale.m"
        mutated_text = "function y = lintStale(x)\n    y = x + 99;\nend\n"
        stale_path.write_text(mutated_text, encoding="utf-8")
        stale_err, _ = await self.call(
            "apply_code_action", relative_path="lintStale.m", action_id=stale_id, start_line=1, end_line=1, allow_error=True
        )
        require("No code action matched" in stale_err, f"Expected exact 'No code action matched' refusal, got: {stale_err[:300]}")
        require(stale_path.read_text(encoding="utf-8") == mutated_text, "Stale code action corrupted modified file!")
        self.record["checks"]["code_actions"] = "passed"


def _resolve_profile(args: argparse.Namespace) -> Profile:
    if args.profile is not None:
        return Profile.load(args.profile.resolve())
    if args.candidate:
        return Profile.load(args.store / "releases" / args.candidate / "profile.json")
    active_file = args.store / "active.json"
    require(active_file.is_file(), f"No active release file found at {active_file}")
    active_data = json.loads(active_file.read_text(encoding="utf-8"))
    active_name = active_data.get("active")
    require(isinstance(active_name, str) and bool(active_name), f"Invalid active.json: {active_data}")
    return Profile.load(args.store / "releases" / active_name / "profile.json")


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
            profile = _resolve_profile(args)
            profile.create_home(home)
            if args.profile is not None:
                # Launch the explicitly pinned profile directly instead of re-resolving via --store
                env = os.environ.copy()
                env.pop("PYTHONPATH", None)
                env["PYTHONIOENCODING"] = "utf-8"
                env["SERENA_HOME"] = str(home)
                env["PATH"] = str(Path(profile.node).parent) + os.pathsep + env.get("PATH", "")
                params = StdioServerParameters(
                    command=profile.launcher,
                    args=["start-mcp-server", *common_opts],
                    cwd=project,
                    env=env,
                )
            else:
                selector = ["--candidate", profile.name] if args.candidate else []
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
    except BaseException as exc:
        while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
            exc = exc.exceptions[0]
        record["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        shutil.rmtree(temp_root, ignore_errors=True)
    return record


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--store", type=Path, default=Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "SerenaMatlab")
    parser.add_argument("--candidate", help="Staged candidate release name (e.g. r13-v55).")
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
