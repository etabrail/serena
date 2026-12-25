"""Exercise a candidate or selected profile through real MCP sessions on disposable source copies."""

# SPDX-License-Identifier: MIT

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import TextContent

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.stage_matlab_pair import (
    Profile,
    ReleaseStore,
    _validate_release_name,
    default_store_dir,
    matlab_batch_command,
    revision,
    write_json,
)

COMPILER = "matlab/src/+aa/+scenario/compile.m"
CACHE = "matlab/src/+aa/+internal/cache.m"
POWER = "matlab/src/+aa/dbToPower.m"
LEGACY_REFERENCES = {"benchmarkHotPath.m": 4, "TestHotPathParityAndCache.m": 1, "TestScenarioCompiler.m": 7, "captureGoldenBaseline.m": 1}
MULTIPATH_FIXTURE = "matlab/tests/fixtures/multipathGoldenBaseline.json"
MULTIPATH_REFERENCES = {
    "benchmarkHotPath.m": 5,
    "runGoldenCase.m": 1,
    "TestChannelMultipath.m": 8,
    "TestChannelNtnMultipath.m": 20,
    "TestScenarioCompiler.m": 7,
    "captureMultipathGoldenBaseline.m": 1,
}
PHASE5_REFERENCES = {
    **MULTIPATH_REFERENCES,
    "benchmarkHotPath.m": 10,
    "TestChannelBlosTwoRay.m": 19,
    "TestChannelHfMultipath.m": 11,
    "TestChannelIndoorWlan.m": 4,
    "TestChannelNtnMultipath.m": 22,
    "TestScenarioCompiler.m": 8,
}
MULTIPATH_TESTS = 82
PHASE5_TESTS = 111
INDOOR = "matlab/tests/TestChannelIndoorWlan.m"
RELEASE_CHECKS = "matlab/src/+aa/releaseChecks.m"
SCENARIO_IDENTITY = "matlab/src/+aa/+internal/scenarioIdentity.m"
GROUP = "matlab/src/+aa/generateGroupBatch.m"


@dataclass(frozen=True)
class JamDaInventory:
    """Reviewed compiler callers and MATLAB checks for each supported source layout."""

    references: dict[str, int]
    tests: int
    multipath: bool = False
    phase5: bool = False
    release_checks: bool = False
    legacy_cfo: bool = False
    scenario_v4: bool = False

    @property
    def workspace_calls(self) -> int:
        return 5 if self.scenario_v4 else 10 if self.multipath else 7

    @property
    def power_sites(self) -> int:
        return 21 if self.legacy_cfo or self.scenario_v4 else 20

    @classmethod
    def for_project(cls, project: Path) -> JamDaInventory:
        if not (project / MULTIPATH_FIXTURE).is_file():
            return cls(LEGACY_REFERENCES, 58)
        if (project / RELEASE_CHECKS).is_file():
            legacy = "function cfg = normalizeLegacyCfoField(cfg)" in (project / GROUP).read_text(encoding="utf8")
            refs = {**PHASE5_REFERENCES, "releaseChecks.m": 2}
            if (project / SCENARIO_IDENTITY).is_file():
                refs.update(
                    {
                        "TestChannelMultipath.m": 7,
                        "TestGroupGenerator.m": 1,
                        "TestHotPathParityAndCache.m": 2,
                        "TestScenarioModelContract.m": 2,
                    }
                )
                return cls(refs, 118, multipath=True, phase5=True, release_checks=True, scenario_v4=True)
            return cls(refs, 118 if legacy else 116, multipath=True, phase5=True, release_checks=True, legacy_cfo=legacy)
        if (project / INDOOR).is_file():
            return cls(PHASE5_REFERENCES, PHASE5_TESTS, multipath=True, phase5=True)
        return cls(MULTIPATH_REFERENCES, MULTIPATH_TESTS, multipath=True)


def require(ok: bool, message: str) -> None:
    if not ok:
        raise RuntimeError(message)


def complete_field_answer(answer: str) -> bool:
    """Read the coverage status from a full, labelled or budget-limited field result."""
    heading, _, body = answer.partition("\n")
    if heading in ("Field-path usage counts per file:", "Compact field-path usages:", "Compact struct shape (sites omitted):"):
        answer = body
    if answer.startswith("{"):
        return json.loads(answer)["status"] == "complete"
    return answer.partition(" ")[0] == "complete"


def snapshot(project: Path) -> dict[str, bytes]:
    """Capture project inputs, including the golden fixture and documentation."""
    return {
        path.relative_to(project).as_posix(): path.read_bytes()
        for path in project.rglob("*")
        if path.is_file()
        and ".git" not in path.parts
        and (".serena" not in path.parts or "memories" in path.parts or path.name == "project.yml")
    }


def expected_rename(before: dict[str, bytes], local: bool, power_sites: int = 20) -> dict[str, bytes]:
    """Construct the reviewed source diff independently of the server edit plan."""
    old, new = ("findKeyIndex", "locateCacheKey") if local else ("dbToPower", "dbRatioToPower")
    expected = before.copy()
    counts: dict[str, int] = {}
    for path, content in before.items():
        if not path.endswith(".m") or (local and path != CACHE):
            continue
        count = content.count(old.encode())
        if count:
            counts[path] = count
            expected.pop(path)
            expected[path.replace(old, new)] = content.replace(old.encode(), new.encode())
    require((len(counts), sum(counts.values())) == ((1, 3) if local else (7, power_sites)), f"Review source changes first: {counts}")
    return expected


def run_matlab(project: Path, matlab: str, changed: list[str], log: Path, tests: int) -> None:
    """Verify bindings in a new MATLAB process and require the assessed suite to pass."""
    commands = ["run('matlab/startup.m');", "addpath(fullfile(pwd,'matlab','tests'));"]
    for filename in changed:
        name = ".".join(p.lstrip("+") for p in Path(filename).with_suffix("").parts[2:])
        commands.append(f"assert(strcmpi(which('{name}'),fullfile(pwd,'{filename.replace('/', os.sep)}')),'{name}');")
    commands += [
        "results=runtests('matlab/tests');",
        f"assert(numel(results)=={tests});",
        "assertSuccess(results);",
        "assert(all([results.Passed]));",
        f"disp('{tests}/{tests} passed');",
    ]
    with log.open("w", encoding="utf-8") as output:
        subprocess.run(
            matlab_batch_command(matlab, " ".join(commands)),
            cwd=project,
            stdout=output,
            stderr=subprocess.STDOUT,
            check=True,
        )


class IncompleteAnalysis(RuntimeError):
    """The strict Serena API rejected a required query."""


class Probe:
    def __init__(self, session: ClientSession, interface: str, record: dict):
        self.session = session
        self.interface = interface
        self.record = record
        self.session_id = ""

    async def call(self, method: str, **params: object) -> str:
        """Measure protocol calls without including the initial instructions in the receipt."""
        tool = method
        args = params
        if self.interface == "REPL" and method != "initial_instructions":
            body = ", ".join(f"{key}={value!r}" for key, value in params.items())
            tool = "serena_repl"
            facade = {
                "search_for_pattern": "fs",
                "read_memory": "mem",
                "edit_memory": "mem",
                "replace_content": "edit",
                "replace_symbol_body": "edit",
            }.get(method, "lsp")
            args = {"session": self.session_id, "code": f"s.{facade}.{method}({body})"}
        start = time.perf_counter()
        reply = await self.session.call_tool(tool, args)
        text = "\n".join(part.text for part in reply.content if isinstance(part, TextContent))
        row = {
            "operation": method,
            "wire": tool,
            "scope": params.get("relative_path", "workspace"),
            "seconds": round(time.perf_counter() - start, 3),
            "characters": len(text),
        }
        if "require_complete" in params:
            row["require_complete"] = params["require_complete"]
        if "max_answer_chars" in params:
            row["budget"] = params["max_answer_chars"]
        self.record["operations"].append(row)
        print(self.interface, row, flush=True)
        if params.get("require_complete") and "IncompleteCoverageError:" in text and not text.startswith(("{", "[")):
            raise IncompleteAnalysis(text[text.rindex("IncompleteCoverageError:") :].splitlines()[0])
        require(
            not reply.is_error
            and not text.startswith(
                ("Exception:", "Error executing tool", "Traceback", "AttributeError:", "SolidLSPException:", "TimeoutError:")
            ),
            text[:500],
        )
        return text

    async def find(self, name: str, file: str, scope: str = "workspace") -> None:
        params = {"name_path_pattern": name}
        if scope == "file":
            params["relative_path"] = file
        answer = await self.call("find_symbol", **params)
        row = self.record["operations"][-1]
        row["symbol"] = name
        warning = answer.split("\n", 1)[0]
        if warning.startswith("WARNING:"):
            row.update(coverage="unsupported" if "unsupported" in warning else "partial", warning=warning)
            raise RuntimeError(warning)
        symbols = json.loads(answer)
        row.update(coverage="complete", confirmed=len(symbols))
        require(len(symbols) == 1 and Path(symbols[0]["relative_path"]).as_posix() == file, str(symbols)[:400])
        row["resolved_file"] = file

    async def check(self, symbol: str, filename: str, inventory: JamDaInventory | None, scope: str = "workspace") -> None:
        intro = await self.call("initial_instructions")
        if self.interface == "REPL":
            self.session_id = intro.split("Your Serena session id is " + chr(96), 1)[1].split(chr(96), 1)[0]
        if inventory is not None:
            require(self.interface != "tools" or len(intro) <= 12000, f"Instructions too long: {len(intro)}")
            require(
                all(term in intro for term in ("site_mode", "Stop on a refused", "assertSuccess", "unresolved sites")),
                "Missing project operating rules",
            )
        await self.find(symbol, filename, scope)
        diagnostics = json.loads(await self.call("get_diagnostics_for_file", relative_path=filename))
        self.record["diagnostics"] = diagnostics
        if inventory is None:
            return
        require(diagnostics == {}, str(diagnostics))

        # count references in each file independently of the compact display
        refs = json.loads(await self.call("find_referencing_symbols", name_path="compile", relative_path=COMPILER, require_complete=True))
        counts = {Path(k).name: sum(len(group) for group in value.values()) for k, value in refs.items()}
        require(counts == inventory.references, str(counts))
        self.record["confirmed_references"] = counts
        self.record["operations"][-1].update(confirmed=sum(counts.values()), coverage="complete")
        reference_budget = 850 if inventory.scenario_v4 else 650
        short = await self.call(
            "find_referencing_symbols",
            name_path="compile",
            relative_path=COMPILER,
            require_complete=True,
            max_answer_chars=reference_budget,
        )
        require("Reference counts per file:" in short and len(short) <= reference_budget, short)
        per_file = json.JSONDecoder().raw_decode(short.split("Reference counts per file:", 1)[1].strip())[0]
        require({Path(k).name: v for k, v in per_file.items()} == counts, short)
        self.record["operations"][-1].update(confirmed=sum(counts.values()), coverage="complete")
        edges = json.loads(
            await self.call("find_outgoing_calls", relative_path=COMPILER, caller_kind="name", name_path="compile", require_complete=True)
        )
        self.record["outgoing"] = {
            "coverage": edges["status"],
            "workspace": len(edges["workspace_callees"]),
            "external": edges["external_callees_count"],
        }
        require(
            self.record["outgoing"] == {"coverage": "complete", "workspace": inventory.workspace_calls, "external": 3},
            str(self.record["outgoing"]),
        )
        self.record["operations"][-1].update(self.record["outgoing"])
        shape = await self.call(
            "get_struct_shape",
            relative_path=COMPILER,
            regex=r"function (scenario) = compile\(",
            site_mode="counts",
            max_depth=8,
            require_complete=True,
            max_answer_chars=1200,
        )
        cfo = "cfoMaxCyclesPerSymbol" if inventory.multipath else "cfoMaxCyclesPerSample"
        fields = await self.call(
            "find_field_path_usages",
            relative_path="matlab/config/iqScenarioConfig.m",
            regex=rf"cfg\.channel\.({cfo}) =",
            require_complete=True,
            max_answer_chars=1200,
        )
        for row, (name, answer) in zip(self.record["operations"][-2:], [("shape", shape), ("fields", fields)], strict=True):
            require(len(answer) <= 1200, answer[:280])
            require(complete_field_answer(answer), answer[:280])
            row.update(coverage="complete")
            self.record[name] = "complete"

    async def edit(self, project: Path, inventory: JamDaInventory) -> list[str]:
        local = self.interface == "tools"
        before = snapshot(project)
        expected = expected_rename(before, local, inventory.power_sites)
        if local:
            refusal = await self.call("safe_delete_symbol", name_path_pattern="findKeyIndex", relative_path=CACHE)
            require("Blocking references (2)" in refusal and snapshot(project) == before, refusal)
            self.record["delete"] = "refused, 2 references, no writes"
        old, new, path = ("findKeyIndex", "locateCacheKey", CACHE) if local else ("dbToPower", "dbRatioToPower", POWER)
        answer = await self.call("rename_symbol", name_path=old, relative_path=path, new_name=new)
        require(snapshot(project) == expected, f"Unexpected rename diff for {old}: {answer[:300]}")
        await self.find("aa.internal.cache/locateCacheKey" if local else "aa.dbRatioToPower", path.replace(old, new))
        changed = sorted(k for k in expected if expected[k] != before.get(k))
        self.record["rename"] = {"from": old, "to": new, "files": changed, "sites": 3 if local else inventory.power_sites}
        if not local:
            self.record["review_documents"] = sorted(k for k, v in before.items() if k.endswith(".md") and old.encode() in v)
        return changed


def copy_inputs(repo: Path, project: Path) -> None:
    """Work with current files including pending changes to the project instructions."""
    tracked = subprocess.check_output(["git", "ls-files", "-z", "--", "*.m", "*.json", ".serena", "README.md"], cwd=repo)
    for name in tracked.decode().split("\0")[:-1]:
        dest = project / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(repo / name, dest)
    config = project / ".serena/project.yml"
    if not config.exists():
        config.parent.mkdir(exist_ok=True)
        roots = (
            ["matlab/src", "matlab/config", "matlab/scripts", "matlab/tests"]
            if (project / "matlab/src").is_dir()
            else ["matlab", "matlab/tests"]
        )
        write_json(
            config,
            {
                "project_name": repo.name,
                "language_servers": ["matlab"],
                "ls_workspace_folders": ["."],
                "ls_additional_workspace_folders": [p for p in roots if (project / p).is_dir()],
                "initial_prompt": "",
                "read_only": True,
                "ignored_paths": [],
                "excluded_tools": [],
            },
        )


def check_launch(log: str, profile: Profile, project: Path) -> dict:
    """Check the actual adapter and negotiated session reported by the child process."""

    def event(tag: str) -> dict:
        match = re.search(r"MATLAB " + tag + r" (\{.*\})", log)
        if match is None:
            raise RuntimeError(f"No MATLAB {tag} diagnostic")
        return json.loads(match[1])

    launch = event("launch")
    negotiated = event("negotiated")
    require(Path(launch["module"]).resolve().is_relative_to((profile.directory / "serena").resolve()), str(launch))
    require(
        Path(launch["server"]).resolve() == Path(profile.server_script).resolve()
        and Path(launch["node"]).resolve() == Path(profile.node).resolve(),
        str(launch),
    )
    require(launch["requested"] == negotiated["accepted"] == profile.protocol, str(negotiated))
    require(
        Path(negotiated["project"]).resolve() == project.resolve()
        and Path(negotiated["matlab"]).resolve() == Path(profile.matlab).resolve(),
        str(negotiated),
    )
    return {**launch, **negotiated, "release": profile.matlab_release}


def clone_release(repo: Path, project: Path, revision: str) -> None:
    """Preserve Git metadata for the release integration tests."""
    subprocess.run(["git", "clone", "-q", "--shared", "--no-checkout", str(repo), str(project)], check=True)
    subprocess.run(["git", "checkout", "-q", "--detach", revision], cwd=project, check=True)


async def trial(profile: Profile, args: argparse.Namespace, record: dict, temp: Path, output: Path) -> None:
    interface = record["interface"]
    project = temp / args.repository.name
    if args.release:
        await asyncio.to_thread(clone_release, args.repository, project, record["revision"])
    else:
        copy_inputs(args.repository, project)
    inventory = JamDaInventory.for_project(project) if args.release else None
    record["vendor_sources_copied"] = sum(1 for _ in (project / "vendor").rglob("*.m"))
    home = temp / "home"
    profile.create_home(home)
    selector = ["--candidate", profile.name] if args.candidate else []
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
    params = StdioServerParameters(
        command=sys.executable,
        args=[str(args.store / "launch.py"), "--store", str(args.store), "launch", *selector, "--probe-home", str(home), "--", *options],
        cwd=project,
        env=dict(os.environ, PYTHONIOENCODING="utf-8"),
    )
    logfile = output / f"{interface}-launch.log"
    started = time.perf_counter()
    with logfile.open("w", encoding="utf-8") as stream:
        async with stdio_client(params, errlog=stream) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                probe = Probe(session, interface, record)
                record["startup_seconds"] = round(time.perf_counter() - started, 3)
                await probe.check(args.symbol, args.file, inventory, args.scope)
                record["launch"] = check_launch(logfile.read_text(encoding="utf-8", errors="replace"), profile, project)
                if inventory is not None:
                    changed = await probe.edit(project, inventory)
    if inventory is not None:
        fixtures = ["matlab/tests/fixtures/hotPathGoldenBaseline.json"]
        if inventory.multipath:
            fixtures.append(MULTIPATH_FIXTURE)
        run_matlab(project, profile.matlab, changed, output / f"{interface}-matlab.log", inventory.tests)
        for path in fixtures:
            require((project / path).read_bytes() == (args.repository / path).read_bytes(), f"Golden fixture changed: {path}")
        record["tests"] = {"golden_unchanged": True, "fixtures": fixtures, "passed": inventory.tests, "failed": 0, "incomplete": 0}
    record["status"] = "passed"


def explain_failure(log: str, exc: BaseException) -> str:
    """Separate a failed module import from a server that reached negotiation."""
    for line in log.splitlines():
        if "Cannot find module" in line:
            return "module load: " + line[line.index("Cannot find module") :][:350]
        if "experimental.matlabAnalysisProtocol" in line and any(
            key in line.lower() for key in ("unsupported", "malformed", "does not support")
        ):
            return "protocol mismatch: " + line[-350:]
    while isinstance(exc, BaseExceptionGroup):
        exc = exc.exceptions[0]
    return f"trial: {exc}"[:500]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--store", type=Path, default=default_store_dir())
    parser.add_argument("--candidate", help="Omit to verify the selected profile.")
    parser.add_argument("--repository", required=True, type=Path)
    parser.add_argument("--interface", choices=["tools", "REPL", "both"], default="both")
    parser.add_argument(
        "--scope", choices=["workspace", "file"], default="workspace", help="Limit the symbol search to --file or use the full workspace."
    )
    parser.add_argument("--symbol", default="aa.scenario.compile")
    parser.add_argument("--file", default=COMPILER)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--release", action="store_true", help="Run the two isolated jam-da refactorings and full suites.")
    args = parser.parse_args()
    args.repository = args.repository.resolve()
    args.store = args.store.resolve()
    if args.release and (
        args.scope != "workspace" or args.interface != "both" or args.symbol != "aa.scenario.compile" or args.file != COMPILER
    ):
        parser.error("The jam-da release trial needs both interfaces and the workspace compiler query.")
    raw_name = args.candidate if args.candidate is not None else ReleaseStore(args.store).read_selector().active
    if not raw_name:
        raise RuntimeError(f"No active MATLAB release selected in {args.store}.")
    name = _validate_release_name(raw_name)
    profile = Profile.load(args.store / "releases" / name / "profile.json")
    output = args.output.resolve() if args.output else profile.directory
    output.mkdir(parents=True, exist_ok=True)
    receipt = output / ("live.json" if args.release else "smoke.json")
    report = {
        "profile": asdict(profile),
        "suite": "release" if args.release else "smoke",
        "repository": str(args.repository),
        "revision": revision(args.repository),
        "runs": [],
        "status": "failed",
    }
    write_json(receipt, report)
    for interface in ["tools", "REPL"] if args.interface == "both" else [args.interface]:
        record = {"interface": interface, "operations": [], "status": "failed", "revision": report["revision"]}
        report["runs"].append(record)
        temp = Path(tempfile.mkdtemp(prefix="serena-matlab-"))
        log = output / f"{interface}-launch.log"
        log.write_text("", encoding="utf-8")
        try:
            asyncio.run(trial(profile, args, record, temp, output))
        except Exception as exc:
            record["trial_directory"] = str(temp)
            record["failure"] = explain_failure(log.read_text(encoding="utf-8", errors="replace"), exc)
            raise
        else:
            shutil.rmtree(temp, ignore_errors=True)
        finally:
            write_json(receipt, report)
    report["status"] = "passed"
    write_json(receipt, report)
    print(f"Passed: {receipt}")


if __name__ == "__main__":
    main()
