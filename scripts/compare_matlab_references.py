"""Compare MATLAB reference and test-impact requests across client and server checkouts."""

# SPDX-License-Identifier: MIT

import argparse
import csv
import gc
import json
import os
import random
import shutil
import subprocess
import sys
from collections.abc import Iterator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
from time import monotonic, perf_counter_ns, sleep
from typing import Any, TextIO
from unittest.mock import patch


@dataclass(frozen=True)
class BenchmarkPair:
    """One client and server with optional logical CPUs for the timed requests."""

    label: str
    client: str
    server: str
    client_cpu: int | None
    server_cpu: int | None

    def bind(self, worker_pid: int) -> None:
        """Set and verify affinity after startup so the server can use a different CPU."""
        if self.client_cpu is None and self.server_cpu is None:
            return

        import psutil

        # follow the launch shell to this worker's Node process
        worker = psutil.Process(worker_pid)
        if self.server_cpu is not None:
            (server,) = (
                p for p in worker.children(recursive=True) if p.name().lower() in {"node", "node.exe"} and "--stdio" in p.cmdline()
            )
            server.cpu_affinity([self.server_cpu])
            assert server.cpu_affinity() == [self.server_cpu]
        if self.client_cpu is not None:
            worker.cpu_affinity([self.client_cpu])
            assert worker.cpu_affinity() == [self.client_cpu]


def caller_indices(callers: int, spread_over: int) -> list[int]:
    """Place sparse matches across the directory or at the start."""
    return [i * (spread_over or callers) // callers for i in range(1, callers + 1)]


def sweep_callers(files: int) -> dict[str, list[int]]:
    """Space ten distinct callers across four targets with one to four hits."""
    indices = iter(caller_indices(10, files))
    return {name: [next(indices) for _ in range(count)] for count, name in enumerate(("callee", "pairFn", "tripleFn", "fourFn"), 1)}


def stream_names(count: int) -> list[str]:
    """Return the ordered function names for one pass through the callers."""
    return ["callee", *(f"target{i:04}" for i in range(1, count))]


def make_project(
    root: Path,
    files: int,
    callers: int,
    sites: int,
    impact: bool,
    local_seeds: int,
    indirect: bool,
    vary_columns: bool,
    alternate: bool = False,
    spread: bool = False,
    mixed: bool = False,
    sweep: bool = False,
    stream: int = 0,
    second_spread_over: int = 0,
) -> None:
    """Write the target, its callers, optional test scripts and unrelated functions."""
    root.mkdir()
    selected: dict[int, str] = {}
    if sweep:
        for target, indices in sweep_callers(files).items():
            if target != "callee":
                (root / f"{target}.m").write_bytes(f"function y = {target}(x)\n    y = x + 1;\nend\n".encode())
            selected.update(dict.fromkeys(indices, target))
    else:
        selected = dict.fromkeys(caller_indices(callers, files if spread else 0), "callee")
    extra_targets = stream_names(stream)[1:]
    for target in extra_targets:
        (root / f"{target}.m").write_bytes(f"function y = {target}(x)\n    y = x + 1;\nend\n".encode())
    second: set[int] = set()
    if alternate:
        second = set(caller_indices(callers, second_spread_over))
        (root / "second.m").write_bytes(b"function y = second(x)\n    y = x + 2;\nend\n")
    for i in range(files + 1):
        name = f"caller{i:04}" if i else "callee"
        indent = " " * (i + 3 if vary_columns else 4)
        body = f"{indent}y = {selected[i]}(x);\n" * sites if i in selected else "    y = x + 1;\n"
        if mixed and i and i % 128 == 1 and i not in selected:
            body = "    folder = fileparts(mfilename('fullpath'));\n    y = x + numel(folder);\n    clear('folder');\n"
        if stream and i in selected:
            body += "".join(f"{indent}y = {target}(x);\n" * sites for target in extra_targets)
        if i in second:
            # place the second call at the same offset in shared and separate callers
            if i not in selected:
                body = "\n" * sites
            body += f"{indent}y = second(x);\n" * sites
        source = f"function y = {name}(x)\n{body}end\n"
        if impact and i == 0:
            source += "".join(f"function y = helper{j}(x)\n    y = x;\nend\n" for j in range(local_seeds))
        (root / f"{name}.m").write_bytes(source.encode())
        if impact and i in selected:
            call = f"feval('{name}', 1)" if indirect else f"{name}(1)"
            (root / f"test_{name}.m").write_bytes(f"y = {call};\nassert(y == 2);\n".encode())


def run_worker(
    root: Path,
    server: Path,
    callers: int,
    sites: int,
    matlab: str,
    impact: bool,
    local_seeds: int,
    trusted: bool,
    vary_columns: bool,
    trace_gc: bool,
    alternate: bool,
    spread_over: int = 0,
    sweep: bool = False,
    cold: str = "reuse",
    stream: int = 0,
    second_spread_over: int = 0,
    trace_cpu: bool = False,
    ignored_paths: list[str] | None = None,
) -> None:
    """Measure requests through one server instance."""
    import solidlsp
    from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer
    from solidlsp.ls_config import LanguageServerConfig, LanguageServerId
    from solidlsp.navigation import BoundNameTarget
    from solidlsp.settings import SolidLSPSettings
    from solidlsp.test_impact import TestImpactSeedSpec

    assert Path(solidlsp.__file__).resolve().is_relative_to(Path(os.environ["PYTHONPATH"].split(os.pathsep)[0]))
    # time Python collections in the worker, including the JSON reader thread
    pauses: list[int] = []
    started_ns = 0

    def measure_gc(phase: str, info: dict[str, int]) -> None:
        nonlocal started_ns
        if phase == "start":
            started_ns = perf_counter_ns()
        else:
            pauses[info["generation"]] += perf_counter_ns() - started_ns

    with TemporaryDirectory() as tmp:
        data = Path(tmp)
        if matlab:
            settings = SolidLSPSettings(
                solidlsp_dir=str(data / "ls"),
                project_data_path=str(data / "data"),
                ls_specific_settings={LanguageServerId.MATLAB: {"server_script": str(server / "out/index.js"), "matlab_path": matlab}},
            )
            config = LanguageServerConfig(ls_id=LanguageServerId.MATLAB, is_project_trusted=trusted, ignored_paths=ignored_paths or [])
            ls = MatlabLanguageServer(config, str(root), settings)
        else:
            from test.solidlsp.matlab.contract_stdio import PairedMatlabServer

            # isolate the real navigation provider from MATLAB and harness statistics writes
            peer = PairedMatlabServer(
                harness="navigation",
                repo=server,
                package_json=server / "package.json",
                entrypoint=server / "tests/helpers/navigationStdioHarness.ts",
            )
            fixture = {
                "workspaceRootUri": root.as_uri(),
                "indexWorkspace": True,
                "recordStats": False,
                "files": [
                    {"uri": f.as_uri(), "source": f.read_text(encoding="utf-8"), "lifecycleState": "closed"}
                    for f in sorted(root.glob("*.m"))
                ],
                "pathMap": {f.stem: f.as_uri() for f in root.glob("*.m")},
            }
            launcher = peer.write_launcher(data, fixture)
            ls = launcher.create_language_server(root, is_project_trusted=trusted, ignored_paths=ignored_paths)

        try:
            started = perf_counter_ns()
            ls.start()
            ready = perf_counter_ns()

            # optionally complete workspace analysis without making a reference request
            if cold == "indexed":
                reply = ls.server.send_request(
                    "matlab/querySymbols",
                    {
                        "scope": {"kind": "workspace"},
                        "selector": {"kind": "namePath", "segments": [{"name": "callee"}], "matchMode": "exact"},
                        "view": "physical",
                        "depth": 0,
                    },
                )
                assert isinstance(reply, dict) and reply["outcome"] == "analyzed", reply
            indexed = perf_counter_ns()
            if not matlab:
                assert not launcher.stats_path.exists(), "Use the same navigation harness with recordStats support in both checkouts"
            if impact:
                provider = ls.get_authoritative_test_impact()
                names = ["callee", *(f"helper{j}" for j in range(local_seeds))]
                seeds = [TestImpactSeedSpec(relative_path="callee.m", name_path=name) for name in names]
                chains = [("callee.m", f"caller{i:04}.m", f"test_caller{i:04}.m") for i in caller_indices(callers, spread_over)]
            else:
                nav = ls.get_authoritative_navigation()
                queries = []
                targets = sweep_callers(spread_over) if sweep else {"callee": caller_indices(callers, spread_over)}
                if alternate:
                    targets["second"] = caller_indices(callers, second_spread_over)
                if stream:
                    targets = dict.fromkeys(stream_names(stream), targets["callee"])
                for position, (name, indices) in enumerate(targets.items()):
                    offset = sites * position if alternate or stream else 0
                    source, _ = nav.capture_source_view(f"{name}.m")
                    target = BoundNameTarget(source=source, selector=nav.parse_named_selector(name))
                    expected = [
                        (f"caller{i:04}", offset + line, i + 7 if vary_columns else 8) for i in indices for line in range(1, sites + 1)
                    ]
                    queries.append((name, target, expected))

            # sample the calling thread at the boundaries of the request and the reply
            current_cpu = None
            if trace_cpu and sys.platform == "win32":
                import ctypes

                current_cpu = ctypes.windll.kernel32.GetCurrentProcessorNumber
            reply_cpu = 0
            send = ls.server.send_request
            rpc_ns = 0

            def timed_send(*args: Any, **kwargs: Any) -> Any:
                nonlocal rpc_ns, reply_cpu
                start = perf_counter_ns()
                result = send(*args, **kwargs)
                rpc_ns = perf_counter_ns() - start
                if current_cpu is not None:
                    reply_cpu = current_cpu()
                return result

            if trace_gc:
                pauses = [0, 0, 0]
                gc.callbacks.append(measure_gc)
            with patch.object(ls.server, "send_request", timed_send):
                # report the interpreter PID even when a virtual environment uses a launcher
                print(os.getpid(), flush=True)
                for _request in sys.stdin:
                    if trace_gc:
                        pauses[:] = [0, 0, 0]
                    if not impact:
                        name, target, expected = queries[int(_request) % len(queries)]
                    start_cpu = current_cpu() if current_cpu is not None else 0
                    start = perf_counter_ns()
                    if impact:
                        report = provider.resolve_test_impact(seeds, max_depth=4, max_nodes=1024)
                    else:
                        result = nav.resolve_references(target)
                    total_ns = perf_counter_ns() - start
                    cpus = [start_cpu, reply_cpu, current_cpu()] if current_cpu is not None else []
                    sample = [total_ns, rpc_ns, total_ns - rpc_ns, *pauses]

                    if impact:
                        # check every seed and every path to a runnable test
                        assert report.outcome == "analyzed" and not report.gaps and not report.limitations, report.gaps
                        assert not report.failed_files and not report.skipped_files
                        assert not report.omitted_roots_count and not report.omitted_selections_count
                        assert report.analyzed_non_test_count == len(names) + callers
                        assert report.visited_symbol_count == len(names) + 2 * callers, report.visited_symbol_count
                        assert [[root.name for root in item.roots] for item in report.seed_results] == [[n] for n in names]
                        assert all(item.runnable and item.kind == "test_file" for item in report.selections)
                        assert sorted(tuple(e.relative_path for e in item.chain) for item in report.selections) == chains
                        representation = repr(report)
                    else:
                        # compare owners, order and coverage before returning the entire result for comparison
                        assert result.coverage.status == "complete", result.coverage
                        assert result.target and result.target.name == name
                        actual = [
                            (o.owner.name if o.owner else None, o.range.start.line, o.range.start.character) for o in result.occurrences
                        ]
                        assert actual == expected, (len(actual), actual[:3])
                        representation = repr(result)
                    if cold != "reuse":
                        sample.extend([ready - started, indexed - ready if cold == "indexed" else 0, start + total_ns - started])
                    print(json.dumps([sample, cpus]))
                    print(representation, flush=True)
        finally:
            if measure_gc in gc.callbacks:
                gc.callbacks.remove(measure_gc)
            ls.stop(shutdown_timeout=12)


@contextmanager
def temporary_project() -> Iterator[Path]:
    """Provide a project directory for all workers in one comparison."""
    parent = Path(mkdtemp()).resolve()
    try:
        yield parent / "project"
    finally:
        # MATLAB can hold the working directory open briefly on Windows after shutdown
        deadline = monotonic() + 30
        while True:
            try:
                shutil.rmtree(parent)
                break
            except PermissionError as error:
                if sys.platform != "win32" or error.winerror != 32 or monotonic() >= deadline:
                    raise
                sleep(0.1)


def compare(args: argparse.Namespace, pairs: list[BenchmarkPair], output: TextIO) -> None:
    """Compare full results across fresh or persistent sessions."""
    writer = csv.writer(output, lineterminator="\n")
    workload = {"files": args.files, "callers": args.callers, "sites": args.sites}
    if args.impact:
        workload["local_seeds"] = args.local_seeds
        workload["indirect"] = int(args.indirect)
    if args.fresh:
        workload["fresh"] = 1
        workload["after_index"] = int(args.after_index)
    if args.warmups != 4:
        workload["warmups"] = args.warmups
    if args.sweep:
        workload["sweep"] = 1
    if args.stream:
        names = stream_names(args.stream)
        visit_order = list(range(args.stream))
        if args.shuffle_seed is not None:
            random.Random(args.shuffle_seed).shuffle(visit_order)
            workload["shuffle_seed"] = args.shuffle_seed
        workload["targets"] = args.stream
        workload["target"] = ""
    if args.ignore:
        workload["ignored_paths"] = json.dumps(args.ignore)
    if args.mixed:
        workload["mixed"] = 1
    if args.spread:
        workload["spread"] = 1
    alternate = args.alternate or args.alternate_layouts
    spread_second = not args.spread if args.alternate_layouts else args.spread
    second_spread_over = args.files if spread_second else 0
    if alternate:
        workload["alternate"] = 1
        if args.alternate_layouts:
            workload["spread"] = int(args.spread)
            workload["target"] = ""
    workload["vary_columns"] = int(args.vary_columns)
    workload["trusted"] = int(not args.untrusted)
    gc_columns = ["gc0_ms", "gc1_ms", "gc2_ms"] if args.trace_gc else []
    startup_columns = ["start_ms", "barrier_ms", "first_result_ms"] if args.fresh else []
    affinity = [name for name in ("client_cpu", "server_cpu") if getattr(args, name)]
    trace_columns = ["start_cpu", "reply_cpu", "end_cpu"] if args.trace_cpu else []
    writer.writerow(
        [
            *workload,
            *affinity,
            "round",
            "position",
            "variant",
            "total_ms",
            "rpc_ms",
            "client_ms",
            *gc_columns,
            *startup_columns,
            *trace_columns,
        ]
    )

    with temporary_project() as root:
        make_project(
            root,
            args.files,
            args.callers,
            args.sites,
            args.impact,
            args.local_seeds,
            args.indirect,
            args.vary_columns,
            alternate,
            args.spread,
            args.mixed,
            args.sweep,
            args.stream,
            second_spread_over,
        )
        # start fresh workers sequentially so a competitor cannot index during the timed request
        separate_sessions = args.matlab and not args.interleave_live
        if args.fresh:
            groups = [[pairs[(i + position) % len(pairs)]] for i in range(args.rounds) for position in range(len(pairs))]
        else:
            groups = [[pair] for pair in pairs] if separate_sessions else [pairs]
        references: dict[int, str] = {}
        for session, group in enumerate(groups, start=1):
            with ExitStack() as stack:
                workers = []
                for pair in group:
                    paths = [str(Path(pair.client).resolve() / "src"), str(Path(__file__).resolve().parents[1])]
                    env = dict(os.environ, PYTHONPATH=os.pathsep.join(paths), PYTHONUTF8="1")
                    command = [
                        sys.executable,
                        __file__,
                        "--worker",
                        str(root),
                        str(Path(pair.server).resolve()),
                        str(args.callers),
                        str(args.sites),
                        args.matlab,
                        "impact" if args.impact else "references",
                        str(args.local_seeds),
                        "untrusted" if args.untrusted else "trusted",
                        "vary" if args.vary_columns else "fixed",
                        "gc" if args.trace_gc else "plain",
                        "alternate" if alternate else "repeat",
                        str(args.files if args.spread or args.sweep else 0),
                        "sweep" if args.sweep else "fixed",
                        "indexed" if args.after_index else "fresh" if args.fresh else "reuse",
                        str(args.stream),
                        str(second_spread_over),
                        "cpu" if args.trace_cpu else "plain",
                        *args.ignore,
                    ]
                    worker = stack.enter_context(
                        subprocess.Popen(command, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding="utf-8")
                    )
                    assert worker.stdin and worker.stdout
                    interpreter = worker.stdout.readline()
                    assert interpreter, pair.label
                    pair.bind(int(interpreter))
                    workers.append((pair, worker.stdin, worker.stdout))

                # optionally include the first search and its workspace preparation
                trial, slot = divmod(session - 1, len(pairs))
                rounds = range(trial, trial + 1) if args.fresh else range(-args.warmups, args.rounds)
                for i in rounds:
                    # reverse the sequence so each hit count sees both launch positions
                    if args.sweep:
                        query = (0, 1, 2, 3, 3, 2, 1, 0)[i % 8]
                        workload["callers"] = query + 1
                    elif args.stream:
                        query = visit_order[i % args.stream]
                        workload["target"] = names[query]
                    else:
                        query = i % 2 if alternate else 0
                        if args.alternate_layouts:
                            workload["spread"] = int(spread_second if query else args.spread)
                            workload["target"] = "second" if query else "callee"
                    for position, (pair, request, reply) in enumerate(workers, start=1):
                        print(query, file=request, flush=True)
                        sample, cpus = json.loads(reply.readline())
                        if args.trace_cpu and pair.client_cpu is not None:
                            assert cpus == [pair.client_cpu] * 3, (pair, cpus)
                        result = reply.readline()
                        assert result and references.setdefault(query, result) == result, (pair.label, i)
                        if i >= 0 or args.include_warmups:
                            order = slot + 1 if args.fresh else session if separate_sessions else position
                            assigned = [getattr(pair, name) for name in affinity]
                            durations = [f"{ns / 1e6:.6f}" for ns in sample]
                            writer.writerow([*workload.values(), *assigned, i + 1, order, pair.label, *durations, *cpus])
                    output.flush()
                    workers.append(workers.pop(0))
            print("Compared", group, flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pair", action="append", nargs=3, metavar=("LABEL", "CLIENT", "SERVER"), required=True)
    parser.add_argument("--files", type=int, default=256, help="Number of functions besides the target, excluding tests and local seeds")
    parser.add_argument("--callers", type=int, default=256)
    parser.add_argument("--sites", type=int, default=1, help="Calls per caller")
    parser.add_argument("--mixed", action="store_true", help="Include unrelated functions with path lookups and clear calls")
    parser.add_argument("--spread", action="store_true", help="Space caller names evenly across the directory")
    parser.add_argument("--vary-columns", action="store_true", help="Indent each caller differently to give every call a unique range")
    operation = parser.add_mutually_exclusive_group()
    operation.add_argument("--sweep", action="store_true", help="Rotate one to four spread callers per target in one workspace")
    operation.add_argument("--stream", type=int, default=0, metavar="N", help="Cycle through N distinct functions called by the same files")
    operation.add_argument("--alternate", action="store_true", help="Alternate two targets with distinct sites in the same callers")
    operation.add_argument(
        "--alternate-layouts", action="store_true", help="Alternate clustered and spread callers. Use --spread to reverse the layouts."
    )
    operation.add_argument("--impact", action="store_true", help="Add a test script per caller and trace impact from callee")
    parser.add_argument("--indirect", action="store_true", help="Call each wrapper through feval in the test scripts for --impact")
    parser.add_argument("--ignore", action="append", default=[], metavar="PATTERN", help="Apply a client ignore pattern to the fixture")
    parser.add_argument("--untrusted", action="store_true", help="Apply the path checks for an untrusted project")
    parser.add_argument("--local-seeds", type=int, default=0, help="Additional named local functions in callee.m for --impact")
    parser.add_argument("--client-cpu", type=int, action="append", help="Logical CPU for Python. Specify once or once per pair.")
    parser.add_argument("--server-cpu", type=int, action="append", help="Logical CPU for Node. Specify once or once per pair.")
    parser.add_argument("--trace-cpu", action="store_true", help="Record the Windows calling thread CPU at request, reply and completion")
    parser.add_argument("--trace-gc", action="store_true", help="Measure Python collection time by generation in each request")
    parser.add_argument("--shuffle-seed", type=int, help="Shuffle the stream visit order with a fixed seed")
    parser.add_argument("--include-warmups", action="store_true", help="Include warmups with nonpositive round numbers")
    parser.add_argument("--warmups", type=int, default=4, help="Number of warmup requests per worker")
    parser.add_argument("--fresh", action="store_true", help="Start one worker per query with no warmups, rotating launch order")
    parser.add_argument("--after-index", action="store_true", help="Wait for a workspace symbol query before the first live reference")
    parser.add_argument("--rounds", type=int, default=24)
    parser.add_argument("--matlab", default="", help="Use a live MATLAB installation and built servers")
    parser.add_argument("--interleave-live", action="store_true", help="Keep one MATLAB session per pair and rotate queries each round")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.trace_cpu and sys.platform != "win32":
        parser.error("--trace-cpu requires Windows")

    def assignments(cpus: list[int] | None) -> Sequence[int | None]:
        if not cpus:
            return [None] * len(args.pair)
        if len(cpus) == 1:
            return cpus * len(args.pair)
        if len(cpus) != len(args.pair):
            parser.error("Specify each CPU option once or once per --pair")
        return cpus

    # keep CPU assignments with each pair across launch and request rotations
    pairs = [
        BenchmarkPair(label, client, server, client_cpu, server_cpu)
        for (label, client, server), client_cpu, server_cpu in zip(
            args.pair, assignments(args.client_cpu), assignments(args.server_cpu), strict=True
        )
    ]
    if args.after_index and not (args.fresh and args.matlab):
        parser.error("--after-index requires --fresh and --matlab")
    if args.fresh:
        args.warmups = 0
    with args.output.open("w", encoding="utf-8", newline="") as output:
        compare(args, pairs, output)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--worker"]:
        run_worker(
            Path(sys.argv[2]),
            Path(sys.argv[3]),
            int(sys.argv[4]),
            int(sys.argv[5]),
            sys.argv[6],
            sys.argv[7] == "impact",
            int(sys.argv[8]),
            sys.argv[9] == "trusted",
            sys.argv[10] == "vary",
            sys.argv[11] == "gc",
            sys.argv[12] == "alternate",
            int(sys.argv[13]),
            sys.argv[14] == "sweep",
            sys.argv[15],
            int(sys.argv[16]),
            int(sys.argv[17]),
            sys.argv[18] == "cpu",
            sys.argv[19:],
        )
    else:
        main()
