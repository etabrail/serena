"""Toy-only workload generation and independent MATLAB contract checks."""

# SPDX-License-Identifier: MIT
from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from scripts.probe_matlab_pair import require

CONFIG = "matlab/config/iqScenarioConfig.m"
COMPILER = "matlab/src/+aa/+scenario/compile.m"
ROUTES = "matlab/src/+aa/+study/RouteTable.m"
STUDY = "matlab/src/+aa/+study/mitigationStudy.m"
DASHBOARD = "matlab/src/+sim/dashboard.m"
CALLERS = {"dashboard.m": 1, "TestDriverReport.m": 1}
GRAPH = "matlab/src/+aa/toyGraph.m"


@dataclass(frozen=True)
class Workload:
    """A generated graph for one isolated checkout."""

    depth: int
    chain: bool = False
    wide: bool = False
    heap_mib: int | None = None

    def prepare(self, project: Path, record: dict) -> None:
        # materialize the workload before opening Serena
        options = ["--wide"] if self.wide else ["--depth", str(self.depth), "--fanout", "3"]
        if self.chain:
            options.append("--chain")
        subprocess.run([sys.executable, "-B", "qualification/generate.py", GRAPH, *options], cwd=project, check=True)
        record["workload"] = {
            "depth": self.depth,
            "chain": self.chain,
            "wide": self.wide,
            "expected_fields": 540 if self.wide else 2,
            "old_space_mib": self.heap_mib,
        }

    def instrument(self, environment: dict[str, str], output: Path) -> None:
        # observe the isolated language server without changing the installed heap or timeout
        observer = Path(__file__).with_name("toy_graph_sizes.cjs").as_posix()
        environment["NODE_OPTIONS"] = (environment.get("NODE_OPTIONS", "") + f' --require="{observer}"').strip()
        environment["TOY_GRAPH_LOG"] = str(output / "graph.jsonl")
        if self.heap_mib:
            environment["NODE_OPTIONS"] += f" --max-old-space-size={self.heap_mib}"

    @staticmethod
    def measure(output: Path) -> int:
        # sample thresholds are lower bounds, independent of query acceptance
        source = output / "graph.jsonl"
        if not source.exists():
            return 0
        return max(json.loads(line)["entries"] for line in source.read_text(encoding="utf8").splitlines())


@dataclass(frozen=True)
class ReleaseRoutes:
    """Service calls generated in one disposable checkout."""

    depth: int
    publishers: tuple[str, ...]
    affected: dict[str, str]
    paths: dict[str, list[list[str]]]

    ROOT = "matlab/src/+relay"
    SOURCE = ROOT + "/+live/cutoff.m"
    CASES = {"routes": "small", "routes-large": "large"}

    @classmethod
    def prepare(cls, project: Path, output: Path, record: dict) -> ReleaseRoutes:
        # keep the oracle outside the indexed project and the generated baseline out of the edit diff
        data = subprocess.check_output(
            [sys.executable, "-B", "qualification/routes.py", "generate", ".", "--size", cls.CASES[record["case"]]], cwd=project
        )
        (output / "routes.json").write_bytes(data)
        manifest = json.loads(data)
        files = manifest["files"]
        subprocess.run(["git", "add", "--", *files], cwd=project, check=True)
        record["matlab_files"].extend(files)
        return cls(
            manifest["depth"],
            tuple(row["publisher"] for row in manifest["reports"]),
            {item["test"]: name for name, item in manifest["plan"].items()},
            {name: [item["primary"], item["audit"]] for name, item in manifest["plan"].items()},
        )

    def selection(self, data: dict) -> dict[str, str]:
        """Match each test to its publisher, including both ends of its call chain."""
        observed = {}
        for test in data["impacted_tests"]:
            symbol = test["test_symbol"]
            chain = test["call_chain"]
            path = "matlab/tests/TestRelease.m"
            require(
                test["relative_path"] == path
                and test["distance"] == self.depth + 2
                and len(chain) == self.depth + 3
                and chain[0] == f"{self.SOURCE}::cutoff"
                and chain[-1] == f"{path}::{symbol}",
                f"Unexpected release route {test}",
            )
            publisher = chain[-2].split("::")[-1]
            require(chain[-2] == f"{self.ROOT}/{publisher}.m::{publisher}", f"Wrong publisher binding {chain[-2]}")
            sequence = []
            for step in reversed(chain[:-2]):
                filename, name = step.split("::")
                file = Path(filename)
                require(file.stem == name, f"Wrong release service binding {step}")
                sequence.append(".".join([*(part[1:] for part in file.parts if part.startswith("+")), name]))
            require(sequence in self.paths.get(publisher, []), f"Wrong service chain for {publisher}: {sequence}")
            observed[symbol] = publisher
        require(len(observed) == len(data["impacted_tests"]) and observed == self.affected, f"Unexpected release selection {observed}")
        return observed

    @staticmethod
    def edit(name: str, body: str) -> str:
        """Extend the shared report and opt in the selected publishers."""
        updated = body.replace("summarize(primary, audit)", "summarize(primary, audit, scores)")
        require(updated != body, f"Review the report call in {name}")
        if name == "summarize":
            updated = (
                updated.removesuffix("end")
                + "if nargin == 3\n    report.support = [nnz(scores == primary), nnz(scores == audit)];\nend\nend"
            )
        return updated


PRESSURE = {"heap-pressure": Workload(14, heap_mib=512), "map-pressure": Workload(14, heap_mib=12288)}
WORKLOADS = {
    **PRESSURE,
    "scale-small": Workload(3),
    "scale-medium": Workload(6),
    "scale-large": Workload(8),
    "chain": Workload(5, chain=True),
    "wide": Workload(0, wide=True),
}


@dataclass(frozen=True)
class Shape:
    """A source selection and the required paths from the MATLAB examples."""

    path: str
    regex: str
    required: frozenset[str]

    def check(self, data: dict) -> None:
        details = describe("get_struct_shape", data)
        paths = set(details["paths"])
        require(not details["causes"] and not details["truncated"] and not details["unresolved"], "Incomplete shape evidence")
        require(not details["partial"] and len(paths) == data["field_count"], "Incomplete field inventory")
        require(self.required <= paths, f"Missing expected paths {sorted(self.required - paths)}")
        require(paths == self.required, f"Unexpected paths {sorted(paths - self.required)[:10]}")


RECIPE = frozenset(
    [
        "cfg",
        "cfg.channel",
        "cfg.channel.cfoMaxCyclesPerSymbol",
        "cfg.channel.gains",
        "cfg.jammer",
        "cfg.jammer.tone",
        "cfg.jammer.tone.power",
        "cfg.jammer.tone.offset",
        "cfg.waveform",
        "cfg.waveform.nSymbols",
        "cfg.waveform.pilotStride",
        "spec",
        "spec.kind",
        "spec.jammer",
        "spec.jammer.power",
        "seed",
    ]
)
SHAPES = {
    "items": Shape(
        "matlab/src/+sim/computeSensitivity.m",
        r"^function (sens) =",
        frozenset(
            [
                "baseline",
                "items",
                "items.active",
                "items.highProfit",
                "items.key",
                "items.label",
                "items.lowProfit",
                "items.rank",
                "items.swing",
            ]
        ),
    ),
    "scenario": Shape(
        COMPILER,
        r"^function (scenario) =",
        frozenset(
            [
                "observation",
                "metadata",
                "metadata.channel",
                "metadata.channel.cfo",
                "metadata.channel.gains",
                "metadata.generator",
                "metadata.generator.channel",
                "metadata.generator.channel.cfo",
                "metadata.generator.channel.gains",
                "metadata.generator.waveform",
                "metadata.generator.waveform.dataIndices",
                "metadata.generator.waveform.pilotIndices",
                "metadata.generator.waveform.nSymbols",
                "metadata.jammer",
                "metadata.jammer.power",
                "metadata.jammer.offset",
                "metadata.replay",
                "metadata.seed",
                "metadata.seed.seed",
                "metadata.seed.generator",
                "metadata.seed.groupIndex",
            ]
        )
        | frozenset(f"metadata.replay.{path}" for path in RECIPE),
    ),
    "waveform": Shape("matlab/src/+aa/iqWaveform.m", r"^function (waveform) =", frozenset({"pilotIndices", "dataIndices", "nSymbols"})),
    "seed": Shape("matlab/src/+aa/+scenario/seedMetadata.m", r"^function (metadata) =", frozenset({"seed", "groupIndex", "generator"})),
    "json": Shape(
        "matlab/src/+aa/+scenario/encodeJson.m",
        r"^function json = encodeJson\((value)\)",
        frozenset({"entries", *(f"entries.{path}" for path in RECIPE)}),
    ),
}
for case, workload in WORKLOADS.items():
    expected = {"label", "signal"}
    if workload.wide:
        expected = {f"group{i:02d}{suffix}" for i in range(1, 21) for suffix in ["", *(f".value{j:02d}" for j in range(1, 27))]}
    SHAPES[case] = Shape(GRAPH, r"^function (result) =", frozenset(expected))

EXTRA_CASES = (*(case for case in SHAPES if case not in PRESSURE), "batch", "handle", "mitigation")


def check_index(index: dict, files: int) -> None:
    """Require every toy input in the workspace before the first dependent action."""
    require(
        index.get("state") == "complete"
        and index["indexed"] == index["eligible"] == files
        and index["failed"] == index["skipped"] == index["discoveryErrors"] == 0,
        f"Incomplete workspace index {index}",
    )


def failure(log: str, fallback: str) -> str:
    """Return the first specific resource failure reported by the server."""
    for reason in ("Maximum call stack size exceeded", "Map maximum size exceeded", "JavaScript heap out of memory"):
        if reason in log:
            return reason
    return fallback


def handle_targets(calls: dict) -> list[str]:
    """Require the binding and invocation at their indexed source positions."""
    require(calls["status"] == "complete" and calls.get("unresolved_sites", []) == [], "Incomplete batch dispatch")
    targets = [callee["qualified_name"] for callee in calls["workspace_callees"]]
    require(targets == ["aa.study.methodReplay"], f"Unexpected batch targets {targets}")
    sites = calls["workspace_callees"][0]["sites"]
    actual = [(s["edge_kind"], s["range"]["start"]["line"], s["range"]["start"]["character"]) for s in sites]
    require(sorted(actual) == [("direct_call", 8, 43), ("function_handle", 7, 24)], f"Unexpected batch handle sites {actual}")
    return targets


def describe(method: str, data: dict) -> dict:
    """Return comparable facts without session-specific paths or timing data."""
    if method == "find_outgoing_calls":
        return {"issues": sorted(item["issue"] for item in data["unresolved_sites"])}
    info = dict(status=data["status"], unresolved=data["unresolved_candidate_count"], causes=data["coverage_causes"])
    if method == "get_struct_shape":

        def paths(fields: dict, prefix: str = ""):
            for key, field in fields.items():
                name = prefix + key
                yield name, field["status"]
                yield from paths(field.get("children", {}), name + ".")

        statuses = dict(paths(data["fields"]))
        info.update(
            paths=sorted(statuses),
            partial=sorted(name for name, status in statuses.items() if status != "complete"),
            truncated=data["truncated_by_depth"] or data["truncated_by_field_limit"],
        )
    elif method == "find_field_path_usages":
        for role in ("producers", "readers", "existence_checks"):
            info[role] = sorted(
                [Path(file).as_posix(), item["line"], item["character"], item["match_role"]]
                for file, items in data[role]["by_file"].items()
                for item in items
            )
    return info
