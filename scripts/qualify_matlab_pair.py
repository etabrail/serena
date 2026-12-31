"""Compare Serena MCP tools and REPL against independently specified MATLAB tasks in fresh checkouts."""

# SPDX-License-Identifier: MIT
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import platform
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import TextContent

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import qualify_matlab_toy as toy
from scripts.probe_matlab_pair import (
    CACHE,
    COMPILER,
    GROUP,
    INDOOR,
    LEGACY_REFERENCES,
    MULTIPATH_FIXTURE,
    POWER,
    RELEASE_CHECKS,
    SCENARIO_IDENTITY,
    IncompleteAnalysis,
    JamDaInventory,
    Probe,
    check_launch,
    explain_failure,
    require,
)
from scripts.stage_matlab_pair import (
    Profile,
    ReleaseStore,
    _validate_release_name,
    default_store_dir,
    matlab_batch_command,
    revision,
    venv_executable,
    write_json,
)


@dataclass(frozen=True)
class Rename:
    file: str
    old: str
    new: str
    sites: int


@dataclass(frozen=True)
class Project:
    symbol: str
    file: str
    references: dict[str, int]
    local: Rename
    focused: tuple[str, ...]
    historical_subject: str


TOY = "jam-ba-toy"
ROUTINE_PROJECTS = (TOY,)
CALIBRATION_PROJECTS = ("jam-ba", TOY)
TOY_WORKER = "matlab/scripts/toyParityWorker.m"
CALIBRATION_PRIVATE = "matlab/src/+aa/+calibration/private/gpdTailQuantile.m"
PROJECTS = {
    "jam-da": Project(
        "aa.scenario.compile",
        COMPILER,
        LEGACY_REFERENCES,
        Rename(CACHE, "findKeyIndex", "locateCacheKey", 3),
        ("TestHotPathParityAndCache",),
        "handle integer dB inputs",
    ),
    "jam-ba": Project(
        "aa.calibration.tailQuantile",
        "matlab/src/+aa/+calibration/tailQuantile.m",
        {"calibratePolicies.m": 1, "methodReplay.m": 1, "TestCalibratedPolicy.m": 2, "TestUnifiedCalibration.m": 12},
        Rename("matlab/src/+aa/+calibration/finalize.m", "tailScoreCount", "countTailScores", 2),
        ("TestUnifiedCalibration", "TestCalibratedPolicy"),
        "reuse unified-tail bin scores",
    ),
    "resell-mattress": Project(
        "sim.computeAnnualIrr",
        "matlab/+sim/computeAnnualIrr.m",
        {"simulateBatch.m": 1, "TestPilotSimulation.m": 3},
        Rename("matlab/+sim/computeAnnualIrr.m", "evalNpv", "evaluateNpv", 2),
        ("TestPilotSimulation",),
        "Fix IRR solver",
    ),
}
# The toy shares the production graph and edit contract. Its full suite includes the focused tests.
PROJECTS[TOY] = replace(PROJECTS["jam-ba"], focused=())
PUBLIC = {
    TOY: Rename("matlab/src/+sim/computeGoNoGo.m", "computeGoNoGo", "evaluateLaunchGates", 4),
    "jam-da": Rename(POWER, "dbToPower", "dbRatioToPower", 20),
    "resell-mattress": Rename(PROJECTS["resell-mattress"].file, "computeAnnualIrr", "computeAnnualReturn", 7),
}
BLOS = "matlab/tests/TestChannelBlosTwoRay.m"
HF = "matlab/tests/TestChannelHfMultipath.m"
POWER_CALLERS = {
    "generateGroupBatch.m": 4,
    "generateJammerBatch.m": 1,
    "TestDbToPower.m": 8,
    "TestGroupGenerator.m": 3,
    "TestHotPathParityAndCache.m": 1,
    "TestJammerGenerator.m": 2,
}
HISTORICAL = {
    "jam-da": ("aa.dbToPower", POWER),
    **{name: ("aa.calibration.finalize", PROJECTS[name].local.file) for name in CALIBRATION_PROJECTS},
    "resell-mattress": ("sim.computeAnnualIrr", PROJECTS["resell-mattress"].file),
}
HISTORICAL_POWER_CALLERS = {"compile.m": 1, "generateGroupBatch.m": 4, "generateJammerBatch.m": 1, "TestJammerGenerator.m": 1}
FINALIZE_CALLERS = {
    "calibratePolicies.m": 2,
    "mitigationStudy.m": 2,
    "iqRunCalibration.m": 1,
    "TestCalibrationPolicy.m": 3,
    "TestUnifiedCalibration.m": 8,
}
FINALIZE_TARGETS = {
    "finalize": ["aa.calibration.finalize/finalizeGlobal", "aa.calibration.finalize/finalizeUnified", "validateState"],
    "finalizeUnified": ["aa.calibration.finalize/snrToLogNoiseVar", "gpdTailQuantile"],
}
BIN_CASE = (
    "spec=struct('policy',string('unified-tail'),'falseAlarmRate',0.1,'faLoose',0.1,'faStrict',0.01,"
    "'strictSnrKneeDb',5,'strictGuardDb',0.5,'minBinCount',4,'exceedFraction',2e-3,"
    "'gpdConfidence',[],'binEdges',[-3;-1;1;3]); "
    "st=aa.calibration.init(spec,struct()); "
    "st=aa.calibration.observe(st,[-2*ones(100,1);0;0],[(100:-1:1)';8;12]); "
    "raw=aa.calibration.finalize(st); assert(isequal(raw.binCounts,[100;2;0])); "
    "assert(raw.cleanMax(2)==12 && raw.methods(3)==string('nearest-fill') && raw.thresholds(3)==raw.thresholds(1)); "
    "for b=1:2, st.binScores{b}=aa.calibration.prepareTailScores(st.binScores{b}); end; "
)
BIN_INVENTORY = """binCounts = zeros(nBins, 1);
for b = 1:nBins
    scores = state.binScores{b};
    prepared = isstruct(scores) && isscalar(scores) && ...
        isfield(scores, 'isPreparedTailScores') && scores.isPreparedTailScores;
    if prepared
        binCounts(b) = scores.nTotal;
    else
        binCounts(b) = numel(scores);
    end"""
BIN_MAX = """if prepared
    sortedScores = scores.sortedScoresDesc;
    cleanMaxVals(b) = sortedScores(1);
else
    cleanMaxVals(b) = max(double(scores));
end"""
SCENARIOS = ("trace", "unbound", "fields", "refuse", "local", "public", "historical", *toy.EXTRA_CASES)
IRR_INPUT = "cf=zeros(4,53); cf(:,[1 27 53])=[-100 120 -1; -100 90 -5; -100 100 0; -100 10 -50];"
IRR_BRACKET = """    % Select a descending NPV crossing close to a zero weekly rate.
    floorRate = max(-0.5, 10^(-100 / max(1, numWeeks - 1)) - 1);
    grid = [-logspace(log10(abs(floorRate)), -5, 60), 0, logspace(-5, log10(1.5), 65)];
    values = cfValid * ((1 + grid(:)).^(-timeIdx))';
    crossings = values(:, 1:end-1) >= 0 & values(:, 2:end) <= 0;
    distance = repmat(abs(grid(1:end-1) + grid(2:end)), size(cfValid, 1), 1);
    distance(~crossings) = Inf;
    [best, chosen] = min(distance, [], 2);
    bracketed = isfinite(best);
    if ~any(bracketed)
        return;
    end

    cfSolve = cfValid(bracketed, :);
    rates = grid(:);
    chosen = chosen(bracketed);
    lo = rates(chosen);
    hi = rates(chosen + 1);
    fLo = evalNpv(cfSolve, timeIdx, lo);

"""
INTERFACES = ("tools", "REPL")
FIELDS = {
    "find_field_path_usages": {"relative_path": "matlab/config/iqScenarioConfig.m", "regex": r"cfg\.channel\.(cfoMaxCyclesPerSample) ="},
    "get_struct_shape": {"relative_path": COMPILER, "regex": r"function (scenario) = compile\(", "site_mode": "counts", "max_depth": 2},
}
FIELD_OVERRIDES = (
    ("TestGroupGenerator", "rrcFollowerOnsetAlignsWithPostMfSymbolGridAndGuards"),
    ("TestGroupGenerator", "singleSymbolRrcFramesPreserveBlocks"),
    ("TestGroupGenerator", "invalidGroupConfigAndTimingBoundsAreRejected"),
    ("TestHotPathParityAndCache", "followerEmptyOrZeroActiveWindowPreservesTailGuardAndScaleOne"),
)


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=root, text=True, encoding="utf-8").strip()


def checkout(repo: Path, target: Path, rev: str) -> None:
    """Include all tracked files and isolate the work from the user's current edits."""
    git(repo, "clone", "-q", "--no-checkout", "--local", "--shared", str(repo), str(target))
    git(target, "checkout", "-q", "--detach", rev)
    config = target / ".serena/project.yml"
    if not config.exists():
        roots = [d for d in ("matlab/src", "matlab/config", "matlab/scripts", "matlab/tests") if (target / d).is_dir()]
        if not (target / "matlab/src").exists():
            roots.insert(0, "matlab")
        config.parent.mkdir(exist_ok=True)
        write_json(
            config,
            dict(
                project_name=repo.name,
                language_servers=["matlab"],
                ls_workspace_folders=["."],
                ls_additional_workspace_folders=roots,
                initial_prompt="",
                read_only=False,
                ignored_paths=[],
                excluded_tools=[],
            ),
        )


def inputs(project: Path) -> dict[str, bytes]:
    """Capture tracked files as well as new project files, excluding the Serena session cache."""
    names = git(project, "ls-files", "-z", "--cached", "--others", "--exclude-standard").split("\0")
    return {
        name: (project / name).read_bytes()
        for name in names
        if name and not name.startswith(".serena/cache/") and (project / name).is_file()
    }


def prepared_bin_edit(text: str) -> tuple[str, str]:
    """Keep the maximum calculation at its original nesting level in each calibration project."""
    count = "binCounts = double(cellfun(@numel, state.binScores));\n\nfor b = 1:nBins"
    maximum = "cleanMaxVals(b) = max(double(state.binScores{b}));"
    needle = text[text.index(count) : text.index(maximum) + len(maximum)]
    indent = needle.rsplit("\n", 1)[-1].removesuffix(maximum)
    replacement = needle.replace(count, BIN_INVENTORY).replace(maximum, BIN_MAX.replace("\n", "\n" + indent))
    return needle, replacement


def expected_changes(before: dict[str, bytes], change: Rename, public: bool) -> dict[str, bytes]:
    """Build the expected diff without reading Serena's proposed edits."""
    old, new = change.old.encode(), change.new.encode()
    files = {name: data for name, data in before.items() if (name.endswith(".m") if public else name == change.file) and old in data}
    require(sum(data.count(old) for data in files.values()) == change.sites, f"Review expected sites for {change.old}")
    expected = before.copy()
    for name, data in files.items():
        del expected[name]
        expected[name.replace(change.old, change.new)] = data.replace(old, new)
    return expected


def compare_inputs(expected: dict[str, bytes], actual: dict[str, bytes]) -> None:
    delta = sorted(k for k in expected.keys() | actual.keys() if expected.get(k) != actual.get(k))
    require(not delta, f"Unexpected changes in {delta}")


@asynccontextmanager
async def connect(params: StdioServerParameters, log: Path):
    with log.open("w", encoding="utf-8") as output:
        async with stdio_client(params, errlog=output) as stream, ClientSession(*stream) as session:
            await session.initialize()
            yield session


def development_profile(server: Path, base: Profile, client: Path | None = None) -> Profile:
    server = server.resolve()
    client = client.resolve() if client is not None else Path(__file__).resolve().parents[1]
    require(client.parent == server.parent, "Use sibling Serena and MATLAB server checkouts.")
    protocol = json.loads((server / "tests/fixtures/matlab-navigation.json").read_text(encoding="utf-8"))["protocolVersion"]
    return replace(
        base,
        name="development",
        root=str(client.parent),
        serena=revision(client),
        server=revision(server),
        launcher=str(venv_executable(client / ".venv", "serena")),
        server_script=str(server / "out/index.js"),
        protocol=protocol,
        receipt="",
    )


def configure_batch_inputs(project: Path, profile: Profile, record: dict, environment: dict[str, str]) -> None:
    """Bind the worker to an isolated reference tree. Never inherit another trial's input paths."""
    environment.pop("MATLAB_LSP_BATCH_INPUTS", None)
    reference = environment.get("JAM_BA_REFERENCE_ROOT")
    if project.name == TOY and record["case"] != "unbound":
        external = project.parent / "reference"
        for template in (project / "reference").rglob("*.m.in"):
            target = external / template.relative_to(project / "reference").with_suffix("")
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(template, target)
        worker = project / TOY_WORKER
        commit = record["revision"]
    elif project.name == "jam-ba" and reference and profile.name == "development":
        external = Path(reference).resolve()
        lock = json.loads((project / "third_party/jam-oleg-iq-hybrid.lock.json").read_text(encoding="utf8"))
        commit = lock["sourceRepository"]["commit"]
        require(revision(external) == commit, "The parity checkout must match the pinned commit")
        require(not git(external, "status", "--porcelain"), "The parity checkout must be clean")
        worker = project / "matlab/scripts/jamcbHybridParityWorker.m"
    else:
        return
    inputs = {"repoRoot": str(project), "referenceRoot": str(external)}
    record["batch_inputs"] = {"worker": worker.name, "production": record["revision"], "reference": commit}
    environment["MATLAB_LSP_BATCH_INPUTS"] = json.dumps({"worker": str(worker), "inputs": inputs, "independentInput": "referenceRoot"})


def active_profile(store: Path) -> Profile:
    raw_name = ReleaseStore(store).read_selector().active
    if not raw_name:
        raise RuntimeError(f"No active MATLAB release selected in {store}.")
    name = _validate_release_name(raw_name)
    return Profile.load(store / "releases" / name / "profile.json")


@asynccontextmanager
async def open_probe(project: Path, profile: Profile, output: Path, record: dict, active_store: Path | None = None):
    """Use the shared selector for an installed run and isolate the project history."""
    home = project.parent / "home"
    if active_store is not None:
        require(active_profile(active_store) == profile, "The active MATLAB pair changed during qualification")
        home.mkdir()
        shutil.copyfile(profile.directory / "home/serena_config.yml", home / "serena_config.yml")
        launcher = active_store / "launch.py"
        selector = ["--store", str(active_store), "launch"]
        record["selection"] = "active"
    else:
        profile.create_home(home)
        release = home / "releases" / profile.name
        release.mkdir(parents=True)
        write_json(release / "profile.json", asdict(profile))
        launcher = (
            Path(__file__).with_name("stage_matlab_pair.py")
            if profile.name == "development"
            else profile.directory.parents[1] / "launch.py"
        )
        selector = ["--store", str(home), "launch", "--candidate", profile.name]
        record["selection"] = "candidate"
    interface = record["interface"]
    options = [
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
        options += ["--context", "ide"]
    record["launcher"] = str(launcher)
    environment = dict(os.environ, PYTHONIOENCODING="utf-8")
    configure_batch_inputs(project, profile, record, environment)
    if record["case"] in toy.WORKLOADS:
        toy.WORKLOADS[record["case"]].instrument(environment, output)
        if record["case"] in toy.PRESSURE:
            options += ["--tool-timeout", "720"]
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            str(launcher),
            *selector,
            "--probe-home",
            str(home),
            "--",
            *options,
        ],
        cwd=project,
        env=environment,
    )
    log = output / "launch.log"
    start = time.perf_counter()
    async with connect(params, log) as session:
        probe = Probe(session, interface, record)
        record["startup_seconds"] = round(time.perf_counter() - start, 3)
        intro = await probe.call("initial_instructions")
        if interface == "REPL":
            probe.session_id = intro.split("Your Serena session id is " + chr(96), 1)[1].split(chr(96), 1)[0]
        record["available_tools"] = [tool.name for tool in (await session.list_tools()).tools]
        yield probe


class CoverageBlocked(Exception):
    """The task requires evidence that is unavailable for this scope."""


class Trial:
    """Run only the operations admitted by the task's analysis on this copy."""

    def __init__(self, project: Path, probe: Probe, output: Path, strict: bool):
        self.project = project
        self.spec = PROJECTS[project.name]
        self.inventory = JamDaInventory.for_project(project) if project.name == "jam-da" else None
        self.multipath = self.inventory is not None and self.inventory.multipath
        self.phase5 = self.inventory is not None and self.inventory.phase5
        self.legacy_cfo = self.inventory is not None and self.inventory.legacy_cfo
        self.release_checks = self.inventory is not None and self.inventory.release_checks
        self.scenario_v4 = self.inventory is not None and self.inventory.scenario_v4
        self.power_callers = {**POWER_CALLERS, "generateGroupBatch.m": 5} if self.legacy_cfo or self.scenario_v4 else POWER_CALLERS
        self.probe = probe
        self.output = output
        self.record = probe.record
        self.strict = strict

    async def query(self, method: str, **args: object):
        limit = 500000 if method == "get_struct_shape" and args.get("max_depth") == 8 else 150000
        params = {"max_answer_chars": limit, **args}
        if self.strict:
            params["require_complete"] = True
        try:
            answer = await self.probe.call(method, **params)
        except IncompleteAnalysis as exc:
            answer = str(exc)
            status = "unsupported" if "unsupported" in answer else "partial" if "partial" in answer else "truncated"
            self.record["operations"][-1].update(target=args, coverage=status, warning=answer, require_complete=True)
            if self.project.name == TOY and self.record.get("case", "unbound") not in (*toy.SHAPES, "batch", "handle", "fields", "unbound"):
                raise CoverageBlocked(answer) from exc
            evidence = await self.probe.call(method, **args, max_answer_chars=limit)
            self.record["operations"][-1].update(target=args, diagnostic_only=True)
            if method == "find_referencing_symbols":
                self.record.setdefault("diagnostic_references", {})[args["name_path"]] = partial_references(evidence)
            elif self.project.name == TOY and method in ("get_struct_shape", "find_field_path_usages", "find_outgoing_calls"):
                self.record["toy_evidence"] = toy.describe(method, json.loads(evidence.splitlines()[-1]))
            (self.output / f"{len(self.record['operations']):02d}-{method}.txt").write_text(evidence, encoding="utf8")
            raise CoverageBlocked(answer) from exc
        row = self.record["operations"][-1]
        row["target"] = args
        row["require_complete"] = self.strict
        (self.output / f"{len(self.record['operations']):02d}-{method}.txt").write_text(answer, encoding="utf8")
        if answer.startswith("WARNING:"):
            row.update(coverage="unsupported" if "unsupported" in answer.splitlines()[0] else "partial", warning=answer[:400])
            if method == "find_referencing_symbols":
                self.record.setdefault("diagnostic_references", {})[args["name_path"]] = partial_references(answer)
            raise CoverageBlocked(answer[:400])
        result = json.loads(answer)
        if isinstance(result, dict) and result.get("status", "complete") != "complete":
            row.update(coverage=result["status"])
            raise CoverageBlocked(answer[:400])
        row.update(coverage="complete")
        return result

    async def resolve(self, symbol: str, file: str) -> None:
        found = await self.query("find_symbol", name_path_pattern=symbol)
        require(len(found) == 1 and Path(found[0]["relative_path"]).as_posix() == file, f"Wrong target for {symbol}: {found!s}"[:450])

    async def references(self, name: str, file: str, counts: dict[str, int]) -> None:
        result = await self.query("find_referencing_symbols", name_path=name, relative_path=file)
        sites = {}
        for filename, group in result.items():
            lines = []
            for references in group.values():
                for ref in references:
                    marker = re.search(r"^\s*>\s*(\d+):(.*)$", ref["content_around_reference"], re.M)
                    if marker is None or name.split("/")[-1] not in marker[2]:
                        raise AssertionError(f"Review the reference to {name} in {filename}")
                    lines.append(int(marker[1]))
            sites[Path(filename).as_posix()] = sorted(lines)
        actual = {Path(k).name: len(lines) for k, lines in sites.items()}
        require(len(actual) == len(sites), f"Review duplicate filenames for {name}")
        require(actual == counts, f"{name} expected {counts}, found {actual}")
        if self.record["case"] != "historical" and name in (self.spec.local.old, self.spec.local.new):
            expected_lines = {"jam-da": [32, 69], "jam-ba": [64], TOY: [21], "resell-mattress": [61]}[self.project.name]
            if self.multipath:
                expected_lines = [40, 73] if self.release_checks else [38, 71]
            require(sites == {file: expected_lines}, f"Unexpected local references {sites}")
        self.record.setdefault("sites", {})[name] = sites
        self.record.setdefault("references", {})[name] = actual

    async def toy_read(self, case: str) -> None:
        """Check one independent toy contract. Keep the checkout read-only."""
        if case == "fields":
            await self.resolve("iqScenarioConfig", toy.CONFIG)
            data = await self.query("find_field_path_usages", relative_path=toy.CONFIG, regex=r"cfg\.channel\.(cfoMaxCyclesPerSymbol) =")
            facts = toy.describe("find_field_path_usages", data)
            self.record["toy_evidence"] = facts
            require(not facts["unresolved"] and not facts["causes"], "Incomplete CFO coverage")
            require(all(data[k]["status"] == "complete" for k in ("producers", "readers", "existence_checks")), "Incomplete CFO roles")
            require(facts["producers"] == [[toy.CONFIG, 1, 12, "exact"]], "Unexpected CFO default")
            require(["matlab/tests/TestScenarioFlow.m", 19, 39, "exact"] in facts["readers"], "Missing default reader")
        elif case in toy.SHAPES:
            shape = toy.SHAPES[case]
            data = await self.query("get_struct_shape", relative_path=shape.path, regex=shape.regex, max_depth=8, site_mode="counts")
            self.record["toy_evidence"] = toy.describe("get_struct_shape", data)
            shape.check(data)
        elif case == "batch":
            await self.references("RouteTable/batch", toy.ROUTES, {"TestCalibratedPolicy.m": 1})
        elif case == "handle":
            await self.references("methodReplay", "matlab/src/+aa/+study/methodReplay.m", {"RouteTable.m": 2})
            calls = await self.query(
                "find_outgoing_calls", caller_kind="name", name_path="RouteTable/batch", relative_path=toy.ROUTES, include_external=True
            )
            self.record["calls"] = toy.handle_targets(calls)

    async def release_routes(self, routes: toy.ReleaseRoutes) -> list[str]:
        """Select the impact set, extend its reports and confirm the routes after editing."""
        before = inputs(self.project)

        async def inspect() -> dict[str, str]:
            await self.resolve("relay.live.cutoff", routes.SOURCE)
            result = await self.query("find_impacted_tests", relative_paths=[routes.SOURCE], max_depth=12, max_nodes=512)
            await self.references("summarize", f"{routes.ROOT}/summarize.m", {f"{p}.m": 1 for p in routes.publishers})
            return routes.selection(result)

        # collect the complete edit plan before the first write
        selection = await inspect()
        self.record["toy_evidence"] = selection
        edits = {}
        expected = before.copy()
        for name in ["summarize", *sorted(selection.values())]:
            path = f"{routes.ROOT}/{name}.m"
            result = await self.query("find_symbol", name_path_pattern=name, relative_path=path, include_body=True)
            require(len(result) == 1 and result[0]["qualified_name"] == f"relay.{name}", f"Wrong report target {name}")
            body = result[0]["body"]
            require(before[path].rstrip() == body.encode(), f"Unexpected contents of {path}")
            edits[path] = routes.edit(name, body)
            expected[path] = before[path].replace(body.encode(), edits[path].encode())

        # publish through the selected interface and verify the complete workspace
        compare_inputs(before, inputs(self.project))
        for path, replacement in edits.items():
            await self.probe.call("replace_symbol_body", name_path=Path(path).stem, relative_path=path, body=replacement)
        compare_inputs(expected, inputs(self.project))
        require(await inspect() == selection, "The release routes changed during editing")
        self.record["changed"] = sorted(edits)
        return sorted(edits)

    async def mitigation(self) -> list[str]:
        """Add an optional improvement count in a disposable checkout."""
        before = inputs(self.project)
        name = "mitigationStudy"
        path = toy.STUDY

        async def check() -> str:
            result = await self.query("find_symbol", name_path_pattern=name, relative_path=path, include_body=True)
            require(len(result) == 1, "Expected one study entry point")
            await self.references(name, path, {"TestCalibrationPolicy.m": 1})
            calls = await self.query("find_outgoing_calls", caller_kind="name", name_path=name, relative_path=path)
            self.record["calls"] = sorted({c["qualified_name"] for c in calls["workspace_callees"]})
            require(self.record["calls"] == ["aa.calibration.finalize"], "Missing threshold calculation")
            await self.references("finalize", self.spec.local.file, FINALIZE_CALLERS)
            require(json.loads(await self.probe.call("get_diagnostics_for_file", relative_path=path)) == {}, "Study has diagnostics")
            return result[0]["body"]

        # qualify callers and perform the entire edit through Serena
        body = await check()
        head = "function delta = mitigationStudy(before, after)"
        require(body.startswith(head) and body.endswith("delta = updated.thresholds - baseline.thresholds;\nend"), "Review study body")
        new = body.replace(head, "function [delta, nImproved] = mitigationStudy(before, after)")
        new = new[:-3] + "if nargout > 1\n    nImproved = nnz(delta < 0);\nend\nend"
        expected = before.copy()
        expected[path] = before[path].replace(body.encode(), new.encode())
        compare_inputs(before, inputs(self.project))
        await self.probe.call("replace_symbol_body", name_path=name, relative_path=path, body=new)
        compare_inputs(expected, inputs(self.project))
        require(await check() == new, "Unexpected study result")
        self.record["changed"] = [path]
        return [path]

    async def trace(self) -> None:
        spec = self.spec
        await self.resolve(spec.symbol, spec.file)
        await self.resolve(spec.symbol, spec.file)
        self.record["diagnostics"] = json.loads(await self.probe.call("get_diagnostics_for_file", relative_path=spec.file))
        name = spec.symbol.split(".")[-1]
        blocked = []
        try:
            expected = self.inventory.references if self.inventory is not None else spec.references
            await self.references(name, spec.file, expected)
        except CoverageBlocked as exc:
            blocked.append(str(exc))
        try:
            calls = await self.query("find_outgoing_calls", caller_kind="name", name_path=name, relative_path=spec.file)
            targets = sorted(c["qualified_name"] for c in calls["workspace_callees"])
            self.record["calls"] = targets
            if self.inventory is not None:
                require(len(targets) == self.inventory.workspace_calls and calls["external_callees_count"] == 3, str(calls)[:220])
            if self.project.name in CALIBRATION_PROJECTS:
                require(any(t.endswith("gpdTailQuantile") for t in targets), str(targets))
            if self.project.name == TOY:
                self.check_private_target(calls, CALIBRATION_PRIVATE)
            if self.project.name == "resell-mattress":
                require(targets == ["sim.computeAnnualIrr/evalNpv"], str(targets))
        except CoverageBlocked as exc:
            blocked.append(str(exc))
        if self.project.name in CALIBRATION_PROJECTS:
            try:
                await self.references("gpdTailQuantile", CALIBRATION_PRIVATE, {"tailQuantile.m": 1, "finalize.m": 1})
            except CoverageBlocked as exc:
                blocked.append(str(exc))
        if blocked:
            raise CoverageBlocked(" ".join(blocked))

        if self.project.name == TOY:
            audit = "matlab/src/+aa/+audit/tailQuantile.m"
            await self.resolve("aa.audit.tailQuantile", audit)
            calls = await self.query("find_outgoing_calls", caller_kind="name", name_path="tailQuantile", relative_path=audit)
            self.check_private_target(calls, "matlab/src/+aa/+audit/private/gpdTailQuantile.m")
            await self.references("methodReplay", "matlab/src/+aa/+study/methodReplay.m", {"RouteTable.m": 2})

    def check_private_target(self, calls: dict, expected: str) -> None:
        targets = [(callee["kind"], Path(callee["relative_path"]).as_posix()) for callee in calls["workspace_callees"]]
        require(targets == [("private_function", expected)], f"Unexpected private binding {targets}")
        self.record.setdefault("private_bindings", {})[calls["caller"]["qualified_name"]] = expected

    async def unbound(self) -> None:
        """Require an explicit refusal for both public and private references without worker inputs."""
        for name, path in (("tailQuantile", self.spec.file), ("gpdTailQuantile", CALIBRATION_PRIVATE)):
            try:
                await self.query("find_referencing_symbols", name_path=name, relative_path=path)
            except CoverageBlocked as exc:
                require(isinstance(exc.__cause__, IncompleteAnalysis), f"Missing strict refusal for {name}")
                evidence = self.record["diagnostic_references"][name]
                sites = {(Path(c["relative_path"]).as_posix(), c["expression"]) for c in evidence["candidates"]}
                expected = {(TOY_WORKER, f"run(fullfile({root}, 'matlab', 'startup.m'))") for root in ("repoRoot", "referenceRoot")}
                require(evidence["unresolved"] == 2 and sites == expected, f"Unexpected partial sites {sites}")
            else:
                raise AssertionError(f"Accepted {name} without worker inputs")
        self.record["outcome"] = "refused"

    async def field_inventory(self, default: dict) -> list[str]:
        """Follow the default and each replacement as separate field versions."""
        evidence = [default]
        partial = []
        field = "cfoMaxCyclesPerSymbol" if self.multipath else "cfoMaxCyclesPerSample"
        selectors = {
            case: {
                "relative_path": f"matlab/tests/{cls}.m",
                "regex": rf"\.channel\.({field})\s*=",
                "containing_symbol_name_path": case,
            }
            for cls, case in FIELD_OVERRIDES
        }
        if self.multipath:
            for root in ("cfg", "cfgRep", "cfgEmpty", "cfgTxJsr", "cfgInt"):
                cls = "TestChannelNtnMultipath" if root == "cfgInt" else "TestChannelMultipath"
                selectors[f"{cls}.{root}"] = {"relative_path": f"matlab/tests/{cls}.m", "regex": rf"{root}\.channel\.({field})\s*="}
        if self.legacy_cfo:
            # Each assignment starts a distinct field version in the same test.
            invalid = selectors.pop("invalidGroupConfigAndTimingBoundsAreRejected")
            for value in ("-0.01", "uint64(2)^53", "uint64(2)^53 + uint64(1)", "intmax('uint64')"):
                selectors[f"invalid:{value}"] = {**invalid, "regex": rf"\.channel\.({field}) = {re.escape(value)};"}
            selectors["normalizeLegacyCfoField"] = {
                "relative_path": GROUP,
                "regex": rf"cfg\.channel\.({field}) = cfg\.channel\.cfoMaxCyclesPerSample;",
            }
        for case, params in selectors.items():
            method = "find_field_path_usages"
            try:
                data = await self.query(method, **params)
            except CoverageBlocked:
                partial.append(case)
                diagnostic = self.output / f"{len(self.record['operations']):02d}-{method}.txt"
                text = diagnostic.read_text(encoding="utf8")
                data = json.loads(text.split("\n", 1)[-1] if text.startswith("WARNING:") else text)
            evidence.append(data)
            self.record.setdefault("overrides", {})[case] = {"status": data["status"], "unresolved": data["unresolved_candidate_count"]}
        sites = sorted({site for reply in evidence for site in cfo_sites(reply)})
        self.record["field_sites"] = sites
        check_cfo_sites(set(sites), self.multipath, self.phase5, self.release_checks, self.legacy_cfo, self.scenario_v4)
        return partial

    async def fields(self) -> None:
        before = inputs(self.project)
        usage = "find_field_path_usages"
        params = dict(FIELDS[usage])
        if self.multipath:
            params["regex"] = r"cfg\.channel\.(cfoMaxCyclesPerSymbol) ="
        default = await self.query(usage, **params)
        write_json(self.output / f"{usage}.txt", default)
        self.record[usage] = {key: default[key] for key in ("status", "coverage_causes", "unresolved_candidate_count")}
        incomplete = await self.field_inventory(default)

        shape = "get_struct_shape"
        shallow = FIELDS[shape]
        # Check refusal independently. The truncated view cannot establish completeness.
        if self.strict:
            try:
                await self.query(shape, **shallow)
            except CoverageBlocked:
                diagnostic = self.output / f"{len(self.record['operations']):02d}-{shape}.txt"
                answer = diagnostic.read_text(encoding="utf8")
                view = json.loads(answer.split("\n", 1)[-1] if answer.startswith("WARNING:") else answer)
                check_depth_refusal(view)
                self.record["depth_2_refused"] = True
            else:
                raise AssertionError("Accepted the truncated scenario at depth two")

        full = await self.query(shape, **{**shallow, "max_depth": 8, "site_mode": "sampled"})
        write_json(self.output / "shape-depth-8.txt", full)
        require(
            full["status"] == full["produced_status"] == full["consumed_status"] == "complete"
            and not full["truncated_by_depth"]
            and not full["truncated_by_field_limit"]
            and full["unresolved_candidate_count"] == 0,
            "Incomplete scenario at depth eight",
        )
        self.record[shape] = self.record["shape_depth_8"] = {
            k: full[k]
            for k in (
                "status",
                "produced_status",
                "consumed_status",
                "field_count",
                "truncated_by_depth",
                "truncated_by_field_limit",
                "unresolved_candidate_count",
            )
        }
        fixture = json.loads(before["matlab/tests/fixtures/hotPathGoldenBaseline.json"])
        self.record["golden_shape"] = check_golden_shape(fixture["cases"], full["fields"])
        if self.multipath:
            cases = json.loads(before[MULTIPATH_FIXTURE])["cases"]
            self.record["multipath_shape"] = check_golden_shape([dict(c, kind="compile") for c in cases], full["fields"])
            self.record["multipath_paths"] = check_multipath_shape(full, self.phase5, self.legacy_cfo, self.scenario_v4)

        # The shape response samples up to three readers.
        usages = await self.query(usage, relative_path=COMPILER, regex=r"outcome\.(blockSinrDb) =")
        write_json(self.output / "block-sinr-sites.txt", usages)
        self.record["consumer_paths"] = check_consumers(full, usages, self.multipath, self.phase5, self.legacy_cfo, self.scenario_v4)
        write_json(self.output / "consumer-paths.json", self.record["consumer_paths"])
        self.record["codec_links"] = check_codec_links(
            full, self.multipath, self.phase5, self.release_checks, self.legacy_cfo, self.scenario_v4
        )
        write_json(self.output / "codec-links.json", self.record["codec_links"])
        caches = {}
        for name, output in (("iqRrcChain", "chain"), ("iqWaveform", "wf")):
            tree = await self.query(
                shape, relative_path=f"matlab/src/+aa/{name}.m", regex=rf"{output} = (cached);", max_depth=1, site_mode="sampled"
            )
            write_json(self.output / f"cache-{name}.txt", tree)
            require(
                tree["status"] == tree["produced_status"] == tree["consumed_status"] == "complete"
                and tree["unresolved_candidate_count"] == 0
                and not tree["truncated_by_depth"]
                and not tree["truncated_by_field_limit"],
                f"Incomplete cache lookup for {name}",
            )
            caches[name] = check_cache_origins(name, tree)
        self.record["cache_origins"] = caches
        write_json(self.output / "cache-origins.json", caches)
        compare_inputs(before, inputs(self.project))
        if incomplete:
            raise CoverageBlocked(", ".join(incomplete))

    async def historical(self, profile: Profile) -> list[str]:
        """Resolve the affected public function on the parent of the selected change."""
        symbol, path = HISTORICAL[self.project.name]
        name = symbol.split(".")[-1]
        await self.resolve(symbol, path)
        if self.project.name == "resell-mattress":
            return await self.historical_irr(profile)
        if self.project.name in CALIBRATION_PROJECTS:
            return await self.historical_bins(profile)

        await self.references(name, path, HISTORICAL_POWER_CALLERS)
        await self.query("find_outgoing_calls", caller_kind="name", name_path=name, relative_path=path)
        before = inputs(self.project)
        await asyncio.to_thread(check_baseline, self.project, profile, self.output)
        compare_inputs(before, inputs(self.project))
        needle = "power = 10.^(dbValue ./ 10);"
        replacement = "if isinteger(dbValue)\n    dbValue = double(dbValue);\nend\n" + needle
        require(before[path].count(needle.encode()) == 1, "Review the historical conversion expression")
        newline = "\r\n" if b"\r\n" in before[path] else "\n"
        expected = before.copy()
        expected[path] = before[path].replace(needle.encode(), replacement.replace("\n", newline).encode())
        await self.probe.call("replace_content", relative_path=path, needle=needle, repl=replacement, mode="literal")
        compare_inputs(expected, inputs(self.project))
        await self.resolve(symbol, path)
        await self.references(name, path, HISTORICAL_POWER_CALLERS)
        await self.query("find_outgoing_calls", caller_kind="name", name_path=name, relative_path=path)
        self.record["changed"] = [path]
        return [path]

    async def historical_bins(self, profile: Profile) -> list[str]:
        """Exercise the prepared-score consumer on the earlier calibration implementation."""
        symbol, path = HISTORICAL[self.project.name]
        before = inputs(self.project)

        async def check_calls() -> None:
            blocked = []
            for name, file, counts in [
                ("finalize", path, FINALIZE_CALLERS),
                ("finalizeUnified", path, {"finalize.m": 1}),
                ("gpdTailQuantile", CALIBRATION_PRIVATE, {"tailQuantile.m": 1, "finalize.m": 1}),
            ]:
                try:
                    await self.references(name, file, counts)
                except CoverageBlocked as exc:
                    blocked.append(str(exc))
            for name in ("finalize", "finalizeUnified"):
                try:
                    calls = await self.query("find_outgoing_calls", caller_kind="name", name_path=name, relative_path=path)
                    targets = sorted(c["qualified_name"] for c in calls["workspace_callees"])
                    self.record.setdefault("bin_calls", {})[name] = targets
                    if self.project.name == TOY:
                        require(targets == FINALIZE_TARGETS[name], f"Unexpected {name} calls {targets}")
                    callee = "finalizeUnified" if name == "finalize" else "gpdTailQuantile"
                    require(any(t.endswith(callee) for t in targets), str(targets))
                except CoverageBlocked as exc:
                    blocked.append(str(exc))
            if blocked:
                raise CoverageBlocked(" ".join(blocked))

        await check_calls()
        await asyncio.to_thread(check_baseline, self.project, profile, self.output)
        compare_inputs(before, inputs(self.project))
        text = before[path].decode().replace("\r\n", "\n")
        needle, replacement = prepared_bin_edit(text)
        expected = before.copy()
        new = text.replace(needle, replacement)
        expected[path] = (new.replace("\n", "\r\n") if b"\r\n" in before[path] else new).encode()
        await self.probe.call("replace_content", relative_path=path, needle=needle, repl=replacement, mode="literal")
        compare_inputs(expected, inputs(self.project))
        await self.resolve(symbol, path)
        await check_calls()
        self.record["changed"] = [path]
        return [path]

    async def historical_irr(self, profile: Profile) -> list[str]:
        """Replay the MATLAB solver change on the revision before the cache existed."""
        path = self.spec.file
        before = inputs(self.project)
        original = before[path].decode().replace("\r\n", "\n")
        start = original.index("    % Bracket weekly rate")
        end = original.index("    % 48 bisection", start)
        updated = original[:start] + IRR_BRACKET + original[end:]

        async def check_calls(body: str) -> None:
            await self.references("computeAnnualIrr", path, {"simulateBatch.m": 1, "TestPilotSimulation.m": 1})
            calls = await self.query("find_outgoing_calls", caller_kind="name", name_path="computeAnnualIrr", relative_path=path)
            require([c["qualified_name"] for c in calls["workspace_callees"]] == ["sim.computeAnnualIrr/evalNpv"], str(calls))
            lines = [i for i, line in enumerate(body.splitlines()) if "= evalNpv(" in line and not line.startswith("function")]
            await self.references("evalNpv", path, {"computeAnnualIrr.m": len(lines)})
            require(self.record["sites"]["evalNpv"][path] == lines, "Unexpected NPV call locations")

        await check_calls(original)
        await asyncio.to_thread(check_baseline, self.project, profile, self.output)
        compare_inputs(before, inputs(self.project))
        await self.probe.call("replace_content", relative_path=path, needle=original[start:end], repl=IRR_BRACKET, mode="literal")
        expected = before.copy()
        expected[path] = (updated.replace("\n", "\r\n") if b"\r\n" in before[path] else updated).encode()
        compare_inputs(expected, inputs(self.project))
        await self.resolve(self.spec.symbol, path)
        await check_calls(updated)
        self.record["changed"] = [path]
        return [path]

    async def refactor(self, case: str) -> list[str]:
        public = case == "public"
        change = PUBLIC[self.project.name] if public else self.spec.local
        if public and self.inventory is not None:
            change = replace(change, sites=self.inventory.power_sites)
        before = inputs(self.project)
        expected = expected_changes(before, change, public)
        name = change.old
        path = change.file
        if not public:
            await self.references(name, path, {Path(path).name: change.sites - 1})
        if case == "refuse":
            answer = await self.probe.call("safe_delete_symbol", name_path_pattern=name, relative_path=path)
            self.record["refusal"] = answer[:650]
            compare_inputs(before, inputs(self.project))
            require(f"Blocking references ({change.sites - 1})" in answer, answer[:450])
            for line in self.record["sites"][name][path]:
                require(f"{path}:{line}:" in answer.replace("\\", "/"), f"Missing blocking site at {path}:{line}")
            self.record["outcome"] = "refused"
            return []
        if public:
            await self.public_dependencies(change, before)
        compare_inputs(before, inputs(self.project))
        answer = await self.probe.call("rename_symbol", name_path=name, new_name=change.new, relative_path=path)
        self.record["rename"] = answer[:450]
        updated = path.replace(name, change.new)
        if public:
            if inputs(self.project) == before:
                raise CoverageBlocked(answer[:450])
            if self.project.name == "resell-mattress":
                help_line = "%   annualIrr = sim." + name + "("
                replacement = help_line.replace(name, change.new)
                code = expected.copy()
                code[updated] = code[updated].replace(replacement.encode(), help_line.encode())
                compare_inputs(code, inputs(self.project))
                await self.probe.call("replace_content", relative_path=updated, needle=help_line, repl=replacement, mode="literal")
            compare_inputs(expected, inputs(self.project))
            for doc in self.record.get("docs", []):
                params = dict(needle=change.old, repl=change.new, mode="literal")
                if doc.startswith(".serena/memories/"):
                    await self.probe.call("edit_memory", memory_name=Path(doc).stem, **params)
                else:
                    await self.probe.call("replace_content", relative_path=doc, **params)
                expected[doc] = before[doc].replace(change.old.encode(), change.new.encode())
            await self.resolve(("aa." if self.project.name == "jam-da" else "sim.") + change.new, updated)
            callers = toy.CALLERS if self.project.name == TOY else self.spec.references
            await self.references(change.new, updated, self.power_callers if self.project.name == "jam-da" else callers)
        else:
            await self.references(change.new, path, {Path(path).name: change.sites - 1})
        require(self.record["sites"][change.old] == self.record["sites"][change.new], "Reference locations changed during rename")
        compare_inputs(expected, inputs(self.project))
        changed = sorted(k for k in expected if expected[k] != before.get(k))
        self.record["changed"] = changed
        return [name for name in changed if name.endswith(".m")]

    async def public_dependencies(self, change: Rename, before: dict[str, bytes]) -> None:
        if self.project.name == TOY:
            await self.resolve("sim." + change.old, change.file)
            await self.references(change.old, change.file, toy.CALLERS)
            calls = await self.query("find_outgoing_calls", relative_path=change.file, name_path=change.old, caller_kind="name")
            require(not calls["workspace_callees"], "Review launch decision dependencies")
            matches = json.loads(
                await self.probe.call("search_for_pattern", substring_pattern=r"\bcomputeGoNoGo\.m\b", relative_path="matlab")
            )
            self.record["filename_sites"] = matches
            require(
                [Path(k).as_posix() for k in matches] == [toy.DASHBOARD] and str(matches).count("computeGoNoGo.m") == 1,
                "Review cached filename dependencies",
            )
        elif self.project.name == "jam-da":
            await self.resolve("aa." + change.old, change.file)
            await self.references(change.old, change.file, self.power_callers)
            matches = await self.probe.call("search_for_pattern", substring_pattern=change.old, relative_path="README.md")
            require(change.old in matches, "Missing README occurrence")
            docs = [name for name, data in before.items() if name.endswith(".md") and change.old.encode() in data]
            require(
                set(docs)
                == {"README.md", ".serena/memories/architecture_and_path_layout.md", ".serena/memories/signal_and_jsr_conventions.md"},
                str(docs),
            )
            for name in docs:
                if name.startswith(".serena/memories/"):
                    memory = await self.probe.call("read_memory", memory_name=Path(name).stem)
                    require(change.old in memory, f"Missing {name}")
            self.record["docs"] = docs
        else:
            await self.resolve(self.spec.symbol, change.file)
            await self.references(change.old, change.file, self.spec.references)
            sites = json.loads(
                await self.probe.call("search_for_pattern", substring_pattern=r"\bcomputeAnnualIrr\.m\b", relative_path="matlab")
            )
            self.record["filename_sites"] = sites
            if [Path(k).as_posix() for k in sites] != ["matlab/+sim/SimulationCache.m"] or str(sites).count('"computeAnnualIrr.m"') != 1:
                raise CoverageBlocked("Incomplete filename dependency inventory")
            example = await self.probe.call(
                "search_for_pattern", substring_pattern=r"%   annualIrr = sim\.computeAnnualIrr\(", relative_path=change.file
            )
            docs = await self.probe.call("search_for_pattern", substring_pattern=r"\bcomputeAnnualIrr\.m\b", relative_path="README.md")
            if example.count("sim.computeAnnualIrr(") != 1 or docs.count("computeAnnualIrr.m") != 1:
                raise CoverageBlocked("Incomplete documentation inventory")
            self.record["docs"] = ["README.md"]


def partial_references(evidence: str) -> dict:
    """Compare confirmed sites even when the unresolved set prevents a write."""
    lines = evidence.splitlines()
    confirmed = json.loads(lines[1])
    extra = json.loads(lines[-1]) if len(lines) > 2 else {}
    return {
        "confirmed": confirmed,
        "unresolved": extra.get("unresolved_candidates_total"),
        "candidates": extra.get("unresolved_candidates", []),
        "scope": extra.get("symbol_scope"),
    }


def check_golden_shape(cases: list[dict], fields: dict) -> dict:
    """Compare each observed nested field with its production status. Keep static coverage independent."""

    def observed(value: dict, prefix: str = "") -> set[str]:
        names = set()
        if value["kind"] == "struct":
            for entry in value["fields"]:
                name = prefix + entry["name"]
                names.add(name)
                names.update(observed(entry["value"], name + "."))
        return names

    def reported(tree: dict, prefix: str = "") -> dict[str, str]:
        result = {}
        for key, node in tree.items():
            result[prefix + key] = node["produced"]
            result.update(reported(node.get("children", {}), prefix + key + "."))
        return result

    captures = [observed(c["output"]) for c in cases if c["kind"] == "compile"]
    require(bool(captures), "No compiler outputs in the golden fixture")
    paths = set.union(*captures)
    common = set.intersection(*captures)
    statuses = reported(fields)
    missing = sorted(k for k in paths if statuses.get(k, "never") == "never")
    contradicted = sorted(k for k, value in statuses.items() if value == "always" and k not in common)
    require(not missing and not contradicted, f"Missing produced paths {missing}. Incorrect unconditional paths {contradicted}")
    return dict(cases=len(captures), observed=len(paths), common=len(common), additional=sorted(statuses.keys() - paths))


def check_cache_origins(name: str, tree: dict) -> dict:
    """Check each field returned on a cache hit against the independent producer on a miss."""
    locations = {
        "iqRrcChain": (64, 6, "txRRC rxRRC L beta span numTaps delaySamples gain"),
        "iqWaveform": (
            43,
            3,
            "nSymbols pilotStride pilotIndex pilotSampleIndex nPilots rotationRad rotation pilotBits pilotReference symbolPower",
        ),
    }
    start, column, names = locations[name]
    keys = names.split()
    require(sorted(tree["fields"]) == sorted(keys), f"Review {name} cache members {sorted(tree['fields'])}")
    origins = {}
    for line, key in enumerate(keys, start):
        node = tree["fields"][key]
        require(node["producer_count"] == len(node.get("producers", [])) == 1, f"Review {name}.{key} cache producer count")
        site = node["producers"][0]
        context = tree["site_contexts"][site["context_id"]]
        location = (Path(context["relative_path"]).as_posix(), site["line"], site["character"])
        require(location == (f"matlab/src/+aa/{name}.m", line, column), f"Review {name}.{key} cache origin {location}")
        origins[key] = location
    return {"status": tree["status"], "unresolved": tree["unresolved_candidate_count"], "sources": origins}


def codec_origins(multipath: bool = False, phase5: bool = False, legacy_cfo: bool = False) -> dict[str, list[tuple[str, int, int]]]:
    """Independent zero-based source positions for the channel and waveform branches."""
    generator = "matlab/src/+aa/generateGroupBatch.m"
    channel = {
        "jammerMeanPower": [(327, 5), (435, 5)],
        "refSamplePower": [(328, 5), (436, 5)],
        "sinrDb": [(329, 5), (437, 5)],
        "pSignal": [(329, 23), (437, 23)],
        "pNoise": [(329, 38), (437, 38)],
        "pJammer": [(329, 52), (437, 52)],
        "txJsrDb": [(330, 5), (438, 5)],
        "rrcGain": [(432, 39)],
        "rrcDelay": [(433, 5)],
        "psSamplePower": [(433, 37)],
        "nSampTx": [(434, 5)],
    }
    expected = {
        "metadata.channel.guardSymbols": [(COMPILER, 102, 9)],
        "metadata.generator.channel.samplesPerSymbol": [(generator, 326, 16), (generator, 432, 16)],
    }
    if multipath:
        channel = {
            "jammerMeanPower": [(388, 5), (555, 5)],
            "refSamplePower": [(389, 5), (556, 5)],
            "sinrDb": [(390, 5), (557, 5)],
            "pSignal": [(390, 23), (557, 23)],
            "pNoise": [(390, 38), (557, 38)],
            "pJammer": [(390, 52), (557, 52)],
            "txJsrDb": [(391, 5), (558, 5)],
            "rrcGain": [(552, 39)],
            "rrcDelay": [(553, 5)],
            "psSamplePower": [(553, 37)],
            "nSampTx": [(554, 5)],
        }
        expected = {
            "metadata.channel.guardSymbols": [(COMPILER, 103, 9)],
            "metadata.generator.channel.samplesPerSymbol": [(generator, 387, 16), (generator, 552, 16)],
        }
    if phase5:
        # The two generator branches gained four and eight lines respectively.
        channel = {name: [(line + (4 if line < 500 else 8), col) for line, col in sites] for name, sites in channel.items()}
        expected["metadata.generator.channel.samplesPerSymbol"] = [(generator, 391, 16), (generator, 560, 16)]
    waveform = "nSymbols pilotStride pilotIndex pilotSampleIndex nPilots rotationRad rotation pilotBits pilotReference symbolPower"
    for prefix in ("metadata", "metadata.generator"):
        for field, sources in channel.items():
            expected[f"{prefix}.channel.{field}"] = [(generator, line, col) for line, col in sources]
        for line, field in enumerate(waveform.split(), 43):
            expected[f"{prefix}.waveform.{field}"] = [("matlab/src/+aa/iqWaveform.m", line, 3)]
    if legacy_cfo:
        # The compatibility helper and validation precede both channel construction branches.
        for key, origins in expected.items():
            expected[key] = [(file, line + 49 if file == GROUP else line, col) for file, line, col in origins]
    return expected


CODEC = "matlab/tests/+testutil/typedJsonCodec.m"
PARITY = "matlab/tests/+testutil/verifyScenarioParity.m"
SCENARIO_TESTS = "matlab/tests/TestScenarioCompiler.m"
RECURSIVE_READERS = [(CODEC, 70, 48), (PARITY, 36, 48)]
RECURSIVE_CHECKS = [(CODEC, 65, 5), (PARITY, 27, 16)]


NTN = "matlab/tests/TestChannelNtnMultipath.m"
CHANNEL_TEST = "matlab/tests/TestChannelMultipath.m"
PHASE2_READERS = [(CODEC, 65, 48), (PARITY, 36, 48)]
PHASE2_CHECKS = [(CODEC, 60, 5), (PARITY, 27, 16)]


def release_test_line(file: str, line: int) -> int:
    """Account for the RNG save and restore in the three replay test files."""
    if file == BLOS:
        return line + (4 if line >= 696 else 2 if line >= 246 else 0)
    if (file == INDOOR and line >= 502) or (file == HF and line >= 518):
        return line + 2
    return line


def check_codec_links(
    tree: dict,
    multipath: bool = False,
    phase5: bool = False,
    release_checks: bool = False,
    legacy_cfo: bool = False,
    scenario_v4: bool = False,
) -> dict:
    """Check both recursive traversals and all other readers on the selected paths."""
    tests = {
        "metadata.channel.guardSymbols": [(SCENARIO_TESTS, 31, 59)],
        "metadata.generator.channel.jammerMeanPower": [(SCENARIO_TESTS, 33, 52)],
        "metadata.generator.channel.refSamplePower": [(SCENARIO_TESTS, 35, 52)],
    }
    paths = {}
    if multipath:
        tests.update(
            {
                "metadata.channel.refSamplePower": [(NTN, 953, 42)],
                "metadata.channel.sinrDb": [(NTN, 1260, 56), (NTN, 1411, 54)],
                "metadata.channel.pSignal": [
                    (CHANNEL_TEST, 145, 34),
                    (NTN, 478, 56),
                    (NTN, 484, 59),
                    (NTN, 929, 51),
                    (NTN, 949, 66),
                    (NTN, 1259, 59),
                    (NTN, 1280, 62),
                ],
                "metadata.channel.pNoise": [(CHANNEL_TEST, 145, 48)],
                "metadata.channel.rrcDelay": [(NTN, 1334, 45), (NTN, 1335, 46), (NTN, 1335, 87)],
                "metadata.channel.nSampTx": [(NTN, 1333, 44)],
            }
        )
    if phase5:
        tests["metadata.channel.rrcDelay"].insert(0, (INDOOR, 541, 44))
        tests["metadata.channel.nSampTx"] = [
            (BLOS, 298, 43),
            (BLOS, 729, 79),
            (BLOS, 734, 77),
            (BLOS, 775, 45),
            (HF, 635, 40),
            (HF, 835, 46),
            (INDOOR, 540, 44),
            (NTN, 1333, 44),
            (BLOS, 731, 81),
            (BLOS, 865, 81),
        ]
    if release_checks:
        for key, entries in tests.items():
            tests[key] = [(file, release_test_line(file, line), col) for file, line, col in entries]
    origins = codec_origins(multipath, phase5, legacy_cfo)
    if scenario_v4:
        # The v4 generator removed the model selection and two branch-specific lines.
        origins["metadata.channel.guardSymbols"] = [(COMPILER, 80, 9)]
        for key, sites in origins.items():
            origins[key] = [(file, line - (24 if line < 500 else 26) if file == GROUP else line, col) for file, line, col in sites]
        tests.update(
            {
                "metadata.channel.refSamplePower": [(NTN, 944, 42)],
                "metadata.channel.sinrDb": [(NTN, 1247, 56), (NTN, 1395, 54)],
                "metadata.channel.pSignal": [
                    (CHANNEL_TEST, 84, 34),
                    (NTN, 475, 56),
                    (NTN, 481, 59),
                    (NTN, 921, 51),
                    (NTN, 940, 66),
                    (NTN, 1246, 59),
                    (NTN, 1266, 62),
                ],
                "metadata.channel.pNoise": [(CHANNEL_TEST, 84, 48)],
                "metadata.channel.rrcDelay": [(INDOOR, 542, 44), (NTN, 1319, 45), (NTN, 1320, 46), (NTN, 1320, 87)],
                "metadata.channel.nSampTx": [
                    (BLOS, 300, 43),
                    (BLOS, 728, 79),
                    (BLOS, 733, 77),
                    (BLOS, 774, 45),
                    (HF, 552, 43),
                    (HF, 637, 40),
                    (HF, 834, 46),
                    (INDOOR, 541, 44),
                    (NTN, 1318, 44),
                    (BLOS, 730, 81),
                    (BLOS, 866, 81),
                ],
                "metadata.generator.channel.refSamplePower": [
                    (SCENARIO_TESTS, 35, 52),
                    (SCENARIO_TESTS, 91, 52),
                    (SCENARIO_TESTS, 112, 24),
                ],
                "metadata.generator.channel.pSignal": [(SCENARIO_TESTS, 93, 57), (SCENARIO_TESTS, 114, 29)],
            }
        )
    for path, sources in origins.items():
        node = field_at(tree["fields"], path)
        sites = {}
        readers = tests.get(path, []) + (PHASE2_READERS if multipath else RECURSIVE_READERS)
        checks = PHASE2_CHECKS if multipath else RECURSIVE_CHECKS
        for role, expected in (("producer", sources), ("reader", readers), ("existence_check", checks)):
            found = []
            for site in node.get(role + "s", []):
                context = tree["site_contexts"][site["context_id"]]
                found.append((Path(context["relative_path"]).as_posix(), site["line"], site["character"]))
                if found[-1][0] in (CODEC, PARITY):
                    require(context["conditional"], f"Expected a conditional recursive {role} at {path}")
            sample = sorted(expected[:3]) if role == "reader" else sorted(expected)
            require(
                node[role + "_count"] == len(expected) and sorted(found) == sample,
                f"Review {path} {role} sites. Expected {expected}. Got {found}",
            )
            sites[role + "s"] = sorted(found)
        paths[path] = {"status": node["status"], **sites}
    return paths


def check_consumers(
    tree: dict, block_usages: dict, multipath: bool = False, phase5: bool = False, legacy_cfo: bool = False, scenario_v4: bool = False
) -> dict:
    """Verify the source and consumer of each selected field, including both train-count origins."""
    config = "matlab/config/iqScenarioConfig.m"
    tests = SCENARIO_TESTS
    generator = "matlab/src/+aa/generateJammerBatch.m"
    expected = {
        "metadata.model.name": ([("matlab/config/iqScenarioModel.m", 4, 6)], [(tests, 17, 57)]),
        "metadata.axes.snrReference": ([("matlab/src/+aa/+scenario/axesMetadata.m", 4, 9)], [(tests, 20, 56)]),
        "metadata.cfo": ([(COMPILER, 64, 9)], [(tests, 70, 55)]),
        "metadata.outcome.blockSinrDb": ([(COMPILER, 122, 8)], [(tests, 38, 58), (tests, 71, 63)]),
        "metadata.jammer.parameters.toneFreqJitterCyclesPerSample": ([(config, 51, 20)], [(generator, 147, 13)]),
        "metadata.jammer.parameters.trainCountRange": (
            [(config, 55, 9), ("matlab/tests/+testutil/goldenCaseRegistry.m", 26, 24)],
            [(generator, 124, 13)],
        ),
    }
    paths = {}
    if multipath:
        expected["metadata.model.name"][0].append(("matlab/config/iqScenarioModelV3.m", 4, 6))
        expected["metadata.cfo"] = ([(COMPILER, 65, 9)], [(tests, 70, 55)])
        expected["metadata.outcome.blockSinrDb"] = (
            [(COMPILER, 132, 8)],
            [
                (tests, 38, 58),
                (tests, 71, 63),
                (NTN, 480, 59),
                (NTN, 485, 68),
                (NTN, 950, 62),
                (NTN, 1261, 68),
                (NTN, 1263, 56),
                (NTN, 1281, 71),
                (NTN, 1412, 66),
                (NTN, 1580, 68),
                (NTN, 1596, 66),
            ],
        )
        expected["metadata.jammer.parameters.toneFreqJitterCyclesPerSample"] = (
            [(config, 50, 20)],
            [(generator, 162 if legacy_cfo or scenario_v4 else 158 if phase5 else 154, 13)],
        )
        expected["metadata.jammer.parameters.trainCountRange"] = (
            [(config, 54, 9), ("matlab/tests/+testutil/goldenCaseRegistry.m", 26, 24)],
            [(generator, 139 if legacy_cfo or scenario_v4 else 135 if phase5 else 131, 13)],
        )
    if scenario_v4:
        expected["metadata.model.name"] = ([(SCENARIO_IDENTITY, 4, 6)], [(tests, 17, 57)])
        expected["metadata.cfo"] = ([(COMPILER, 42, 9)], [(tests, 70, 55)])
        expected["metadata.outcome.blockSinrDb"] = (
            [(COMPILER, 102, 8)],
            [
                (tests, 38, 58),
                (tests, 71, 63),
                (NTN, 477, 59),
                (NTN, 482, 68),
                (NTN, 941, 62),
                (NTN, 1248, 68),
                (NTN, 1250, 56),
                (NTN, 1267, 71),
                (NTN, 1396, 66),
                (NTN, 1563, 68),
                (NTN, 1578, 66),
            ],
        )
        expected["metadata.jammer.parameters.toneFreqJitterCyclesPerSample"][0][0] = (config, 49, 20)
        expected["metadata.jammer.parameters.trainCountRange"][0][0] = (config, 53, 9)
    for path, (sources, readers) in expected.items():
        node = field_at(tree["fields"], path)
        readers = readers + (PHASE2_READERS if multipath else RECURSIVE_READERS)
        sites = {}
        for role, locations in (("producer", sources), ("reader", readers)):
            actual = []
            for site in node[role + "s"]:
                ctx = tree["site_contexts"][site["context_id"]]
                actual.append((Path(ctx["relative_path"]).as_posix(), site["line"], site["character"]))
            if path == "metadata.outcome.blockSinrDb" and role == "reader":
                exact = [
                    (Path(file).as_posix(), site["line"], site["character"])
                    for file, group in block_usages["readers"]["by_file"].items()
                    for site in group
                    if site["match_role"] == "exact"
                ]
                require(len(set(actual)) == 3 and set(actual) <= set(exact), f"Review {path} reader sample")
                actual = exact
            require(
                node[role + "_count"] == len(locations) and sorted(actual) == sorted(locations),
                f"Review {path} {role} sites. Expected {locations}. Got {actual}",
            )
            sites[role + "s"] = sorted(actual)
        checks = [
            (Path(tree["site_contexts"][s["context_id"]]["relative_path"]).as_posix(), s["line"], s["character"])
            for s in node.get("existence_checks", [])
        ]
        require((CODEC, 60 if multipath else 65, 5) in checks, f"Missing JSON key enumeration for {path}")
        if node["existence_check_count"] <= 2:
            require((PARITY, 27, 16) in checks, f"Missing parity enumeration for {path}")
        paths[path] = {"status": node["status"], "existence_checks": sorted(checks), **sites}
    return paths


def field_at(fields: dict, path: str) -> dict:
    for part in path.split("."):
        require(part in fields, f"Missing consumer path {path}")
        node = fields[part]
        fields = node.get("children", {})
    return node


def cfo_sites(data: dict) -> set[tuple]:
    """Coordinates use Serena's zero-based lines and UTF-16 columns."""
    return {
        (role, Path(name).as_posix(), s["line"], s["character"], s["match_role"])
        for role in ("producers", "readers", "existence_checks")
        for name, items in data[role]["by_file"].items()
        for s in items
    }


def check_depth_refusal(view: dict) -> None:
    """Accept only a depth-limited view with complete evidence for the visible fields."""
    require(
        view["truncated_by_depth"]
        and not view["truncated_by_field_limit"]
        and view["unresolved_candidate_count"] == 0
        and view["status"] == view["produced_status"] == view["consumed_status"] == "complete"
        and not view["coverage_causes"],
        "Depth-two refusal was not solely due to the depth limit",
    )


def check_multipath_shape(tree: dict, phase5: bool = False, legacy_cfo: bool = False, scenario_v4: bool = False) -> dict:
    """Check the field inventory and both copies of the jammer metadata."""

    def paths(fields: dict, prefix: str = ""):
        for name, field in fields.items():
            yield prefix + name, field
            yield from paths(field.get("children", {}), prefix + name + ".")

    nodes = dict(paths(tree["fields"]))
    total, produced, first, optional_reads = (333, 255, 953, 13) if phase5 else (285, 244, 886, 11)
    if scenario_v4:
        first = 925
    elif legacy_cfo:
        first += 49
    require(len(nodes) == tree["field_count"] == total, "Review the scenario field inventory")
    require(sum(n["produced"] != "never" for n in nodes.values()) == produced, "Review the producer inventory")
    require(all(n["status"] == "complete" for n in nodes.values()), "Partial scenario fields")
    require(tree["unresolved_candidate_count"] == 0, "Unresolved scenario sites")
    jammer_fields = [
        "channelType",
        "profile",
        "coherenceMode",
        "standardRef",
        "pathDelaysSec",
        "pathDelaysSymbols",
        "averagePathGainsDb",
        "rmsDelaySpreadSec",
        "kFactorDb",
        "maxDopplerHz",
        "maxDopplerCyclesPerSymbol",
        "bulkDopplerShiftHz",
        "bulkDopplerRateHzPerSec",
        "channelFilterDelaySamples",
        "channelFilterTapEnergy",
        "channelFilterPassbandGain",
        "nBlocks",
        "excessAttenuationDb",
        "markovState",
        "pathGains",
        "rngSeeds",
    ]
    origins = {}
    for prefix in ("metadata.channel", "metadata.generator.channel"):
        for line, key in enumerate(jammer_fields, first):
            path = f"{prefix}.jammerChannel.{key}"
            node = nodes[path]
            require(node["produced"] == "conditional" and node["producer_count"] == 1, f"Review {path}")
            site = node["producers"][0]
            file = Path(tree["site_contexts"][site["context_id"]]["relative_path"]).as_posix()
            require((file, site["line"], site["character"]) == ("matlab/src/+aa/generateGroupBatch.m", line, 9), f"Review {path} source")
            origins[path] = (file, line, 9)
    optional = nodes["metadata.jammer.parameters.channel.kFactorDb"]
    require(
        optional["produced"] == "never" and optional["consumed"] == "optional" and optional["reader_count"] == optional_reads,
        "Review optional jammer K-factor access",
    )
    return {"paths": len(nodes), "produced": sum(n["produced"] != "never" for n in nodes.values()), "jammer_origins": origins}


def scenario_v4_cfo_sites() -> set[tuple]:
    """The v4 contract rejects legacy units. Each of the ten assignments starts a new version."""
    config = "matlab/config/iqScenarioConfig.m"
    group_tests = "matlab/tests/TestGroupGenerator.m"
    producers = [
        (config, 33, 12),
        (group_tests, 78, 24),
        (group_tests, 164, 24),
        (group_tests, 275, 35),
        ("matlab/tests/TestHotPathParityAndCache.m", 353, 28),
        (CHANNEL_TEST, 383, 24),
        (CHANNEL_TEST, 461, 27),
        (CHANNEL_TEST, 493, 29),
        (CHANNEL_TEST, 538, 29),
        (NTN, 1412, 27),
    ]
    readers = [
        (GROUP, 59, 28),
        (GROUP, 311, 51),
        (INDOOR, 739, 57),
        (group_tests, 237, 37),
        (group_tests, 240, 37),
        ("matlab/tests/TestScenarioModelContract.m", 51, 49),
    ]
    ancestors = [
        (GROUP, 65, 37),
        (GROUP, 205, 24),
        (GROUP, 289, 0),
        (GROUP, 427, 12),
        (RELEASE_CHECKS, 97, 34),
        (RELEASE_CHECKS, 98, 35),
        ("matlab/tests/+testutil/runGoldenCase.m", 18, 39),
        (BLOS, 301, 53),
        (BLOS, 311, 30),
        (BLOS, 728, 23),
        (BLOS, 775, 50),
        (BLOS, 788, 50),
        (HF, 554, 20),
        (HF, 642, 26),
        (INDOOR, 570, 51),
        (CHANNEL_TEST, 307, 24),
        (CHANNEL_TEST, 315, 54),
        (CHANNEL_TEST, 319, 54),
        (CHANNEL_TEST, 323, 54),
        (CHANNEL_TEST, 631, 26),
        (CHANNEL_TEST, 816, 47),
        ("matlab/tests/fixtures/captureMultipathGoldenBaseline.m", 44, 32),
    ]
    return {
        *(("producers", *site, "exact") for site in producers),
        *(("readers", *site, "exact") for site in readers),
        *(("readers", *site, "ancestor_access") for site in ancestors),
        ("existence_checks", "matlab/src/+aa/+channel/resolveProfile.m", 38, 20, "exact"),
        ("existence_checks", GROUP, 227, 24, "exact"),
        ("existence_checks", GROUP, 289, 0, "ancestor_access"),
        ("existence_checks", GROUP, 308, 26, "exact"),
    }


def check_cfo_sites(
    sites: set[tuple],
    multipath: bool = False,
    phase5: bool = False,
    release_checks: bool = False,
    legacy_cfo: bool = False,
    scenario_v4: bool = False,
) -> None:
    if scenario_v4:
        reviewed = scenario_v4_cfo_sites()
        require(sites == reviewed, f"Review v4 CFO site changes {sites ^ reviewed}")
        return
    generator = "matlab/src/+aa/generateGroupBatch.m"
    expected = {
        ("producers", "matlab/config/iqScenarioConfig.m", 34, 12, "exact"),
        ("producers", "matlab/tests/TestGroupGenerator.m", 78, 24, "exact"),
        ("producers", "matlab/tests/TestGroupGenerator.m", 164, 24, "exact"),
        ("producers", "matlab/tests/TestGroupGenerator.m", 240, 35, "exact"),
        ("producers", "matlab/tests/TestHotPathParityAndCache.m", 377, 28, "exact"),
        ("readers", COMPILER, 42, 22, "ancestor_access"),
        ("readers", COMPILER, 42, 48, "ancestor_access"),
        ("readers", generator, 52, 21, "exact"),
        ("readers", generator, 185, 24, "ancestor_access"),
        ("readers", generator, 234, 42, "ancestor_access"),
        ("readers", generator, 254, 51, "exact"),
        ("readers", "matlab/tests/fixtures/captureGoldenBaseline.m", 46, 45, "ancestor_access"),
        ("readers", "matlab/tests/TestHotPathParityAndCache.m", 36, 58, "ancestor_access"),
        ("existence_checks", COMPILER, 38, 52, "ancestor_access"),
        ("existence_checks", generator, 234, 42, "ancestor_access"),
        ("existence_checks", generator, 251, 26, "exact"),
    }
    if multipath:
        expected = {
            ("producers", "matlab/config/iqScenarioConfig.m", 34, 12, "exact"),
            ("producers", "matlab/tests/TestGroupGenerator.m", 78, 24, "exact"),
            ("producers", "matlab/tests/TestGroupGenerator.m", 164, 24, "exact"),
            ("producers", "matlab/tests/TestGroupGenerator.m", 240, 35, "exact"),
            ("producers", "matlab/tests/TestHotPathParityAndCache.m", 352, 28, "exact"),
            ("producers", CHANNEL_TEST, 452, 24, "exact"),
            ("producers", CHANNEL_TEST, 532, 27, "exact"),
            ("producers", CHANNEL_TEST, 565, 29, "exact"),
            ("producers", CHANNEL_TEST, 612, 29, "exact"),
            ("producers", NTN, 1428, 27, "exact"),
            ("readers", COMPILER, 24, 36, "ancestor_access"),
            ("readers", COMPILER, 46, 0, "ancestor_access"),
            ("readers", generator, 54, 28, "exact"),
            ("readers", generator, 60, 37, "ancestor_access"),
            ("readers", generator, 202, 24, "ancestor_access"),
            ("readers", generator, 315, 0, "ancestor_access"),
            ("readers", generator, 331, 51, "exact"),
            ("readers", generator, 449, 12, "ancestor_access"),
            ("readers", "matlab/tests/+testutil/runGoldenCase.m", 18, 39, "ancestor_access"),
            ("readers", CHANNEL_TEST, 375, 24, "ancestor_access"),
            ("readers", CHANNEL_TEST, 383, 54, "ancestor_access"),
            ("readers", CHANNEL_TEST, 387, 54, "ancestor_access"),
            ("readers", CHANNEL_TEST, 391, 54, "ancestor_access"),
            ("readers", CHANNEL_TEST, 707, 26, "ancestor_access"),
            ("readers", CHANNEL_TEST, 894, 47, "ancestor_access"),
            ("readers", "matlab/tests/fixtures/captureMultipathGoldenBaseline.m", 44, 32, "ancestor_access"),
            ("existence_checks", "matlab/src/+aa/+channel/resolveProfile.m", 32, 20, "exact"),
            ("existence_checks", COMPILER, 46, 0, "ancestor_access"),
            ("existence_checks", generator, 315, 0, "ancestor_access"),
            ("existence_checks", generator, 328, 26, "exact"),
        }
    if phase5:
        offsets = {202: 203, 315: 319, 328: 332, 331: 335, 449: 453}
        profile = "matlab/src/+aa/+channel/resolveProfile.m"
        expected = {
            (role, file, offsets.get(line, line) if file == generator else line, col, match) for role, file, line, col, match in expected
        }
        expected.remove(("existence_checks", profile, 32, 20, "exact"))
        expected.update(
            {
                ("existence_checks", profile, 38, 20, "exact"),
                ("existence_checks", generator, 225, 24, "exact"),
                ("readers", BLOS, 299, 53, "ancestor_access"),
                ("readers", BLOS, 309, 30, "ancestor_access"),
                ("readers", BLOS, 729, 23, "ancestor_access"),
                ("readers", BLOS, 776, 50, "ancestor_access"),
                ("readers", BLOS, 789, 50, "ancestor_access"),
                ("readers", HF, 552, 20, "ancestor_access"),
                ("readers", HF, 640, 26, "ancestor_access"),
                ("readers", INDOOR, 570, 51, "ancestor_access"),
                ("readers", INDOOR, 742, 57, "exact"),
            }
        )
    if release_checks:
        expected = {(role, file, release_test_line(file, line), col, match) for role, file, line, col, match in expected}
        expected.update({("readers", RELEASE_CHECKS, 96, 34, "ancestor_access"), ("readers", RELEASE_CHECKS, 97, 35, "ancestor_access")})
    if legacy_cfo:
        test = "matlab/tests/TestGroupGenerator.m"
        expected.remove(("producers", test, 240, 35, "exact"))
        expected.remove(("readers", generator, 335, 51, "exact"))
        expected.remove(("existence_checks", generator, 332, 26, "exact"))
        moved = {54: 60, 60: 66, 203: 209, 225: 231, 319: 325, 453: 502}
        expected = {(role, file, moved[line] if file == generator else line, col, match) for role, file, line, col, match in expected}
        expected.update(("producers", test, line, 35, "exact") for line in (298, 300, 303, 305))
        expected.update(
            {
                ("readers", test, 236, 41, "exact"),
                ("readers", test, 239, 41, "exact"),
                ("readers", test, 302, 26, "exact"),
                ("existence_checks", generator, 338, 40, "exact"),
                ("existence_checks", generator, 361, 30, "exact"),
                ("producers", generator, 362, 20, "exact"),
                ("readers", generator, 344, 55, "exact"),
                ("readers", generator, 352, 36, "exact"),
            }
        )
    require(sites == expected, f"Review CFO site changes {sites ^ expected}")


def toy_worker_check(mode: str) -> str:
    """Check the worker result and the actual package file bound in this MATLAB process."""
    expected = "referenceRoot" if mode == "reference" else "pwd"
    return (
        " referenceRoot=fullfile(fileparts(pwd),'reference'); "
        f"value=toyParityWorker('{mode}',pwd,referenceRoot); assert(value==5); "
        f"assert(strcmpi(which('aa.fixtureOffset'),fullfile({expected},'matlab','src','+aa','fixtureOffset.m'))); "
        f"disp('Verified {mode} worker binding');"
    )


def check_baseline(project: Path, profile: Profile, output: Path) -> None:
    command = (
        "run('matlab/startup.m'); assert(strcmpi(which('aa.dbToPower'),fullfile(pwd,'matlab','src','+aa','dbToPower.m'))); "
        "assert(aa.dbToPower(0)==1); y=aa.dbToPower(int16(-3)); assert(~isa(y,'double') || abs(y-10^(-0.3))>1e-12);"
    )
    if project.name == "resell-mattress":
        command = (
            "addpath('matlab'); assert(strcmpi(which('sim.computeAnnualIrr'),fullfile(pwd,'matlab','+sim','computeAnnualIrr.m'))); "
            + IRR_INPUT
            + "y=sim.computeAnnualIrr(cf); fprintf('Baseline IRR %.15g\\n',y); assert(isnan(y(1)) && isnan(y(2)));"
        )
    if project.name in CALIBRATION_PROJECTS:
        command = (
            "run('matlab/startup.m'); " + BIN_CASE + "failed=false; try, aa.calibration.finalize(st); catch err, "
            "fprintf('Prepared baseline %s\\n',err.identifier); failed=contains(err.message,'struct'); end; assert(failed);"
        )
    if project.name == TOY:
        command += toy_worker_check("reference")
    with (output / "baseline.log").open("w", encoding="utf8") as f:
        subprocess.run(
            matlab_batch_command(profile.matlab, command),
            cwd=project,
            stdout=f,
            stderr=subprocess.STDOUT,
            check=True,
        )


async def verify(project: Path, changed: list[str], profile: Profile, output: Path, record: dict) -> None:
    """Check the edited MATLAB files independently, then test in a separate MATLAB process."""
    params = StdioServerParameters(
        command=shutil.which("matlab-mcp-server") or "matlab-mcp-server",
        args=[
            "--disable-telemetry=true",
            "--matlab-display-mode=nodesktop",
            "--matlab-session-mode=new",
            "--matlab-root=" + profile.matlab,
            "--initial-working-folder=" + str(project),
        ],
        cwd=project,
    )
    async with connect(params, output / "mathworks.log") as session:
        for name in changed:
            reply = await session.call_tool("check_matlab_code", {"script_path": str(project / name)})
            diagnostic = "\n".join(part.text for part in reply.content if isinstance(part, TextContent))
            record.setdefault("check_matlab_code", {})[name] = diagnostic
            require(not reply.is_error and not json.loads(diagnostic)["code_issues"], diagnostic[:300])
    await asyncio.to_thread(run_tests, project, changed, profile, output, record)


def run_tests(project: Path, changed: list[str], profile: Profile, output: Path, record: dict) -> None:
    spec = PROJECTS[project.name]
    commands = [
        "addpath('matlab');" if project.name == "resell-mattress" else "run('matlab/startup.m');",
        "addpath(fullfile(pwd,'matlab','tests'));",
        "fprintf('Installed products %s\\n',jsonencode({ver().Name}));",
    ]
    if project.name == "resell-mattress":
        irr = "computeAnnualReturn" if "matlab/+sim/computeAnnualReturn.m" in changed else "computeAnnualIrr"
        commands += [
            IRR_INPUT,
            f"fprintf('IRR %.15g\\n',sim.{irr}(cf));",
        ]
        if record["case"] == "public":
            commands.append(
                "cv=sim.SimulationCache.computeCodeVersion(); assert(contains(cv,'computeAnnualReturn.m:')); "
                "assert(~contains(cv,'computeAnnualReturn.m:missing') && ~contains(cv,'computeAnnualIrr.m:'));"
            )
    for name in changed:
        path = Path(name)
        symbol = ".".join(s.lstrip("+") for s in path.with_suffix("").parts if s.startswith("+") or s == path.stem)
        commands.append(f"assert(strcmpi(which('{symbol}'),fullfile(pwd,'{name.replace('/', os.sep)}')),'{symbol}');")
    if project.name == TOY and record["case"] in toy.ReleaseRoutes.CASES:
        manifest = (output / "routes.json").as_posix().replace("'", "''")
        commands.extend(
            [
                f"routes = jsondecode(fileread('{manifest}'));",
                "eval(fileread('qualification/verifyRoutes.m.in'));",
            ]
        )
    if project.name == TOY and record["case"] == "mitigation":
        commands.append(
            "a=sampleState(); b=a; b.binScores={ [1;2]; 3; [9;10] }; "
            "[d,n]=aa.study.mitigationStudy(a,b); assert(isequal(d,[-4;0;3]) && isequal(n,1)); "
            "[~,n]=aa.study.mitigationStudy(a,a); assert(isequal(n,0));"
        )
    if project.name == "jam-da":
        commands.append("assert(~contains(path,fullfile(pwd,'matlab','benchmarks')));")
    historical = record["case"] == "historical"
    if historical and project.name in CALIBRATION_PROJECTS:
        commands.append(BIN_CASE + "prepared=aa.calibration.finalize(st); assert(isequaln(raw,prepared)); disp('Prepared parity passed');")
    if historical and project.name == "jam-da":
        commands.append(
            "for x={int16([-3 2]),uint16([3 9]),single([-3 9]),double([-3 9])}, "
            "v=x{1}; y=aa.dbToPower(v); if isinteger(v), v=double(v); end; "
            "assert(isa(y,class(v))); assert(all(abs(double(y)-10.^(double(v)./10))<1e-6)); end;"
        )
    for focus in ("TestJammerGenerator",) if historical and project.name == "jam-da" else spec.focused:
        commands.append(f"t=runtests('matlab/tests/{focus}.m'); assert(~isempty(t)); assertSuccess(t); assert(all([t.Passed]));")
    commands += [
        "s=testsuite('matlab/tests'); r=run(s); assert(~isempty(r) && numel(s)==numel(r));",
        "fprintf('Qualification results %s\\n',jsonencode(struct('total',numel(r),'passed',sum([r.Passed]),"
        "'incomplete',{{r([r.Incomplete]).Name}}))); assertSuccess(r); assert(all([r.Passed]));",
    ]
    if project.name == TOY:
        commands.append(toy_worker_check("production"))
    with (output / "matlab.log").open("w", encoding="utf8") as log:
        process = subprocess.run(
            matlab_batch_command(profile.matlab, " ".join(commands)),
            cwd=project,
            stdout=log,
            stderr=subprocess.STDOUT,
            check=False,
        )
    summary = (output / "matlab.log").read_text(encoding="utf8", errors="replace")
    results = re.findall(r"Qualification results (.*)", summary)
    if results:
        record["matlab_results"] = json.loads(results[-1])
    process.check_returncode()
    record["installed_products"] = json.loads(re.findall(r"Installed products (.*)", summary)[-1])
    record["tests"] = record["matlab_results"]["passed"]
    if project.name == TOY:
        expected_count = 20 if historical else 28
        if record["case"] in toy.ReleaseRoutes.CASES:
            expected_count += len(json.loads((output / "routes.json").read_bytes())["reports"])
        require(record["tests"] == expected_count, f"Expected all {expected_count} toy tests, got {record['tests']}")
    if project.name == "jam-da" and not historical:
        expected_tests = JamDaInventory.for_project(project).tests
        require(record["tests"] == expected_tests, "Review the expected test inventory")
    if project.name == "resell-mattress":
        reference = project.parent / "oracle" if historical else project
        uv = ["uv", "run", "--project", str(reference), "--extra", "dev"]
        with (output / "python.log").open("w", encoding="utf8") as log:
            subprocess.run([*uv, "pytest", "-v", "python/tests"], cwd=project, stdout=log, stderr=subprocess.STDOUT, check=True)
        record["python"] = "passed"
        oracle = (
            "import numpy as np; from resell_mattress.engine import compute_annual_irr; "
            "cf=np.zeros((4,53)); cf[:,[0,26,52]]=[[-100,120,-1],[-100,90,-5],[-100,100,0],[-100,10,-50]]; "
            "print(*compute_annual_irr(cf))"
        )
        py = [float(v) for v in subprocess.check_output([*uv, "python", "-c", oracle], cwd=reference, text=True).split()]
        matlab = [float(v) for v in re.findall(r"^IRR (\S+)", summary, re.M)]
        require(
            len(py) == len(matlab) == 4
            and all((math.isnan(a) and math.isnan(b)) or math.isclose(a, b, abs_tol=1e-9) for a, b in zip(py, matlab, strict=True)),
            f"IRR mismatch {py} {matlab}",
        )
        record["irr"] = [str(v) for v in matlab]


async def execute(
    repo: Path, rev: str, profile: Profile, interface: str, case: str, output: Path, active_store: Path | None = None
) -> dict:
    start = time.perf_counter()
    output.mkdir(parents=True, exist_ok=False)
    record = {
        "repository": repo.name,
        "revision": rev,
        "profile": profile.name,
        "interface": interface,
        "case": case,
        "operations": [],
        "status": "failed",
    }
    log = output / "launch.log"
    with tempfile.TemporaryDirectory(prefix="smq-", ignore_cleanup_errors=True) as tmp:
        project = Path(tmp) / repo.name
        checkout(repo, project, rev)
        record["matlab_files"] = git(project, "ls-files", "--", "*.m").splitlines()
        if case in toy.WORKLOADS:
            toy.WORKLOADS[case].prepare(project, record)
            record["matlab_files"].append(toy.GRAPH)
        routes = toy.ReleaseRoutes.prepare(project, output, record) if case in toy.ReleaseRoutes.CASES else None
        record["stage5_configured"] = bool(os.environ.get("JAM_BA_FROZEN_STAGE5"))
        if case == "trace":
            text_start = time.perf_counter()
            hits = git(project, "grep", "-n", "-F", PROJECTS[repo.name].symbol, "--", "*.m")
            record["text_search"] = {"seconds": round(time.perf_counter() - text_start, 3), "characters": len(hits)}
            read_start = time.perf_counter()
            body = (project / PROJECTS[repo.name].file).read_text(encoding="utf-8")
            record["file_read"] = {"seconds": round(time.perf_counter() - read_start, 5), "characters": len(body)}
        before = inputs(project)
        changed = []
        try:
            async with open_probe(project, profile, output, record, active_store) as probe:
                ready = inputs(project)
                # Serena initializes these two files when the checkout has no project settings,
                # and may append missing schema-default keys when loading a tracked project.yml.
                if not git(project, "ls-files", "--", ".serena/project.yml"):
                    for key in (".serena/project.yml", ".serena/.gitignore"):
                        if key in ready:
                            before[key] = ready[key]
                elif (
                    ".serena/project.yml" in before
                    and ".serena/project.yml" in ready
                    and before[".serena/project.yml"] != ready[".serena/project.yml"]
                ):
                    import yaml

                    old_cfg = yaml.safe_load(before[".serena/project.yml"].decode("utf-8"))
                    new_cfg = yaml.safe_load(ready[".serena/project.yml"].decode("utf-8"))
                    if (
                        isinstance(old_cfg, dict)
                        and isinstance(new_cfg, dict)
                        and all(k in new_cfg and new_cfg[k] == v for k, v in old_cfg.items())
                    ):
                        before[".serena/project.yml"] = ready[".serena/project.yml"]
                compare_inputs(before, ready)
                (output / "project.yml").write_bytes((project / ".serena/project.yml").read_bytes())
                record["strict"] = active_store is not None or profile.name == "development" or repo.name == TOY
                trial = Trial(project, probe, output, record["strict"])
                try:
                    if repo.name == TOY:
                        # wait for a workspace lookup before opening individual documents
                        await trial.resolve(trial.spec.symbol, trial.spec.file)
                        startup = log.read_text(encoding="utf8", errors="replace")
                        record["launch"] = check_launch(startup, profile, project)
                        counts = re.findall(r"Workspace index counts (\{.*?\})", startup)
                        require(bool(counts), "Missing workspace index inventory")
                        record["initial_index"] = json.loads(counts[-1])
                        toy.check_index(record["initial_index"], len(record["matlab_files"]))
                    if case == "trace":
                        await trial.trace()
                    elif case == "unbound":
                        await trial.unbound()
                    elif case == "historical":
                        changed = await trial.historical(profile)
                    elif routes is not None:
                        changed = await trial.release_routes(routes)
                    elif case == "mitigation":
                        changed = await trial.mitigation()
                    elif repo.name == TOY and (case == "fields" or case in toy.EXTRA_CASES or case in toy.PRESSURE):
                        await trial.toy_read(case)
                    elif case == "fields":
                        await trial.fields()
                    else:
                        changed = await trial.refactor(case)
                except CoverageBlocked as blocked:
                    # distinguish a preflight refusal from a failed check on an edited copy
                    if inputs(project) != before:
                        raise RuntimeError(f"Coverage lost after editing the checkout: {blocked}") from blocked
                    record.update(status="blocked", reason=str(blocked))
            record["launch"] = check_launch(log.read_text(encoding="utf8", errors="replace"), profile, project)
            if changed:
                edited = inputs(project)
                if repo.name == "resell-mattress" and case == "historical":
                    record["oracle_revision"] = revision(repo)
                    checkout(repo, project.parent / "oracle", record["oracle_revision"])
                await verify(project, changed, profile, output, record)
                compare_inputs(edited, inputs(project))
            else:
                compare_inputs(before, inputs(project))
            if record["status"] != "blocked":
                record["status"] = "preflight_only" if record.get("outcome") == "preflight_only" else "passed"
        except Exception as exc:
            details = log.read_text(encoding="utf8", errors="replace") if log.exists() else ""
            record.update(status="failed", failure=explain_failure(details, exc))
        finally:
            record["elapsed_seconds"] = round(time.perf_counter() - start, 3)
            record["tool_calls"] = len(record["operations"])
            record["response_characters"] = sum(row["characters"] for row in record["operations"])
            content = log.read_text(encoding="utf8", errors="replace") if log.exists() else ""
            record["candidate_counts"] = [json.loads(s) for s in re.findall(r"Field candidate counts (\{.*?\})", content)]
            record["workspace_index"] = [json.loads(s) for s in re.findall(r"Workspace index counts (\{.*?\})", content)]
            if case in toy.WORKLOADS:
                if record["status"] == "failed":
                    record["failure"] = toy.failure(content, record["failure"])
                record["graph_entries_observed"] = toy.Workload.measure(output)
            if repo.name == TOY and record["status"] != "failed":
                index = record["workspace_index"][-1] if record["workspace_index"] else {}
                try:
                    toy.check_index(index, len(record["matlab_files"]))
                except RuntimeError as exc:
                    record.update(status="failed", failure=str(exc))
            added = set(inputs(project)) - set(before)
            if added:
                git(project, "add", "-N", "--", *sorted(added))
            diff_args = ["git", "diff"] if routes is not None else ["git", "diff", "HEAD"]
            diff = await asyncio.to_thread(subprocess.check_output, diff_args, cwd=project)
            (output / "changes.diff").write_bytes(diff)
            write_json(output / "result.json", record)
        return record


async def run_matrix(args: argparse.Namespace, profile: Profile, output: Path, active_store: Path | None = None) -> list[dict]:
    slots = asyncio.Semaphore(args.jobs)
    summary: list[dict] = []

    async def run_case(repo: Path, rev: str, interface: str, case: str, repeat: int) -> None:
        dest = output / repo.name / interface / case / str(repeat)
        async with slots:
            result = await execute(repo, rev, profile, interface, case, dest, active_store)
            row = {
                key: result[key]
                for key in (
                    "repository",
                    "interface",
                    "case",
                    "status",
                    "outcome",
                    "reason",
                    "failure",
                    "tests",
                    "tool_calls",
                    "elapsed_seconds",
                    "response_characters",
                )
                if key in result
            }
            row["run"] = repeat
            print(row, flush=True)
            summary.append(row)
            write_json(output / "summary.json", summary)

    async with asyncio.TaskGroup() as tasks:
        for name in args.project or ROUTINE_PROJECTS:
            repo = args.root.resolve() / name
            rev = revision(repo)
            for case in args.case or SCENARIOS:
                if (
                    case == "unbound" or case in toy.EXTRA_CASES or case in toy.PRESSURE or case in toy.ReleaseRoutes.CASES
                ) and name != TOY:
                    continue
                if (case == "fields" and name not in (TOY, "jam-da")) or (case == "public" and name not in PUBLIC):
                    continue
                source = rev
                if case == "historical":
                    change = git(repo, "log", "-1", "--fixed-strings", "--grep=" + PROJECTS[name].historical_subject, "--format=%H", rev)
                    require(bool(change), f"Missing historical task for {name}")
                    source = git(repo, "rev-parse", change + "^")
                for interface in args.interface or INTERFACES:
                    for repeat in range(1, args.repeats + 1):
                        tasks.create_task(run_case(repo, source, interface, case, repeat))
    return summary


def compare_runs(output: Path) -> list[str]:
    """Require identical evidence and edits on matching inputs, independent of display wording."""
    groups = {}
    discrepancies = []
    timings = {}
    for receipt in sorted(output.glob("*/*/*/*/result.json")):
        run = json.loads(receipt.read_text(encoding="utf8"))
        key = run["repository"] + "/" + run["case"]
        decision = [(r["operation"], r["coverage"]) for r in run["operations"] if "coverage" in r]
        facts = {
            k: run.get(k)
            for k in (
                "revision",
                "status",
                "outcome",
                "sites",
                "diagnostic_references",
                "calls",
                "diagnostics",
                "changed",
                "filename_sites",
                "docs",
                "check_matlab_code",
                "tests",
                "matlab_results",
                "golden_shape",
                "multipath_shape",
                "multipath_paths",
                "consumer_paths",
                "codec_links",
                "cache_origins",
                "shape_depth_8",
                "depth_2_refused",
                "python",
                "irr",
                "oracle_revision",
                "batch_inputs",
                "toy_evidence",
                "workload",
                "private_bindings",
                "bin_calls",
                "field_sites",
                "overrides",
                *FIELDS,
            )
        }
        diff = (receipt.parent / "changes.diff").read_bytes()
        signature = (facts, decision, diff)
        if signature != groups.setdefault(key, signature):
            discrepancies.append(str(receipt.relative_to(output)))
        label = key + "/" + run["interface"]
        times = timings.setdefault(label, {})
        for field in ("elapsed_seconds", "startup_seconds", "tool_calls", "response_characters"):
            if field in run:
                times.setdefault(field, []).append(run[field])
        for i, op in enumerate(run["operations"]):
            times.setdefault(f"{i + 1}-{op['operation']}", []).append(op["seconds"])
    write_json(
        output / "comparison.json",
        dict(
            discrepancies=discrepancies,
            timings={
                key: {
                    metric: dict(n=len(values), median=statistics.median(values), minimum=min(values), maximum=max(values))
                    for metric, values in times.items()
                }
                for key, times in timings.items()
            },
        ),
    )
    return discrepancies


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--profile", type=Path, help="Pin a release profile. The default uses the active installation.")
    parser.add_argument("--server", type=Path, help="Use the paired development checkout and this server build.")
    parser.add_argument(
        "--project",
        choices=list(PROJECTS),
        action="append",
        help=f"Default: {', '.join(ROUTINE_PROJECTS)}. Select other projects explicitly for integration.",
    )
    parser.add_argument("--interface", choices=INTERFACES, action="append")
    parser.add_argument(
        "--case",
        choices=(*SCENARIOS, *toy.PRESSURE, *toy.ReleaseRoutes.CASES),
        action="append",
        help="Select routes or routes-large explicitly. Run heap-pressure or map-pressure separately in serial.",
    )
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--jobs", type=int, default=1, help="Concurrent isolated sessions. Use one for timing comparisons.")
    args = parser.parse_args()
    if args.jobs != 1 and any(case in toy.PRESSURE for case in args.case or []):
        parser.error("Run pressure experiments with --jobs 1.")
    if args.jobs < 1 or args.repeats < 1:
        parser.error("Use a positive number of jobs and repetitions.")
    store = default_store_dir()
    active_store = store if args.profile is None and args.server is None else None
    profile = Profile.load(args.profile) if args.profile is not None else active_profile(store)
    if args.server:
        profile = development_profile(args.server.resolve(), profile)
    else:
        profile.check_evidence()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    write_json(output / "profile.json", asdict(profile))
    write_json(
        output / "host.json",
        dict(
            platform=platform.platform(),
            cpu=platform.processor(),
            cores=os.cpu_count(),
            jobs=args.jobs,
            python=sys.executable,
            client="MCP ClientSession",
        ),
    )
    summary = asyncio.run(run_matrix(args, profile, output, active_store))
    if active_store is not None:
        require(active_profile(active_store) == profile, "The active MATLAB pair changed during qualification")
        profile.check_evidence()
    if compare_runs(output) or not summary or any(r["status"] != "passed" for r in summary):
        sys.exit(1)


if __name__ == "__main__":
    main()
