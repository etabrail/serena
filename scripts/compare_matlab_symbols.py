"""Compare MATLAB symbol queries across checkout pairs in alternating order."""

# SPDX-License-Identifier: MIT

import argparse
import csv
import json
import os
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from time import perf_counter_ns
from typing import TYPE_CHECKING, TextIO

if TYPE_CHECKING:
    from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer

EDIT_METRICS = ("commit", "reindexed", "reindexed_rpc", "warm", "warm_rpc")
LIVE_METRICS = ("warm", "suffix", "miss", "all")
METRICS = ("reindexed", "warm", "all", "client", "catalog")


def run_worker(root: Path, server: Path, count: int, layout: str, edits: str) -> None:
    """Run the selected client and its persistent server against a shared fixture tree."""
    from benchmark_matlab_symbols import SymbolBenchmark

    import solidlsp

    assert Path(solidlsp.__file__).resolve().is_relative_to(Path(os.environ["PYTHONPATH"]))

    command = ["node", "--import", "tsx", "tests/helpers/querySymbolsHarness.ts"]
    with subprocess.Popen(command, cwd=server, stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding="utf-8") as node:
        benchmark = SymbolBenchmark(server, root, node, count, nested=layout == "nested", open_edits=edits == "open")
        run_round = benchmark.run_lookups if edits else benchmark.run_round
        print("ready", flush=True)
        for line in sys.stdin:
            results = run_round(int(line))
            print(json.dumps({key: values[-1] for key, values in benchmark.samples.items()}))
            print(repr(results), flush=True)


def live_names(count: int, folders: int) -> list[str]:
    """Give each function a unique name under two package levels."""
    return [f"model.part{i % folders}.calc{i}" for i in range(count)]


def run_live_edits(ls: "MatlabLanguageServer", root: Path, names: list[str], edits: str) -> None:
    """Time an editor change through the first result with the submitted document version."""
    from solidlsp.ls import SymbolQuery
    from solidlsp.symbol_source import OpenSourceEvidence

    package, part, name = names[0].split(".")
    path = root / f"+{package}" / f"+{part}" / f"{name}.m"
    uri = path.as_uri()
    source = path.read_text(encoding="utf-8")
    ls.server.notify.did_open_text_document({"textDocument": {"uri": uri, "languageId": "matlab", "version": 1, "text": source}})
    targets = [names[0], names[1 % len(names)]]
    queries = [SymbolQuery(scope_kind="workspace", selector=ls.parse_symbol_query_selector("/" + target)) for target in targets]
    ls.request_symbol_query(queries[0])
    print("ready", flush=True)
    for version, _ in enumerate(sys.stdin, start=2):
        if edits == "fresh":
            # request a new nested declaration on every edit
            local = f"step{version}"
            text = f"function y = {name}(x)\n    y = {local}(x);\n    function z = {local}(v)\n        z = v + {version};\n    end\nend\n"
            targets[0] = f"{names[0]}/{local}"
            queries[0] = SymbolQuery(scope_kind="workspace", selector=ls.parse_symbol_query_selector("/" + targets[0]))
        else:
            text = source.replace("x + 1", "x + 2") if edits == "open" and version % 2 == 0 else source

        start = perf_counter_ns()
        ls.server.notify.did_change_text_document({"textDocument": {"uri": uri, "version": version}, "contentChanges": [{"text": text}]})
        first = ls.request_symbol_query(queries[0])
        elapsed = perf_counter_ns() - start

        start = perf_counter_ns()
        warm = ls.request_symbol_query(queries[1])
        warm_elapsed = perf_counter_ns() - start

        # verify the changed buffer and both qualified results outside the timed intervals
        evidence = first.files[0].snapshot.evidence
        assert isinstance(evidence, OpenSourceEvidence) and evidence.open_version == version
        for result, target in zip((first, warm), targets, strict=True):
            assert result.coverage.status == "complete" and len(result.matched_root_ids) == 1
            assert [s.qualified_name for f in result.files for s in f.symbols] == [target]
        print(json.dumps({"change_to_result": elapsed / 1e6, "warm": warm_elapsed / 1e6}))
        print(repr([first, warm]), flush=True)


def run_live_worker(root: Path, server: Path, count: int, matlab: Path, folders: int, edits: str) -> None:
    """Measure requests after the first complete index in a persistent MATLAB session."""
    from tempfile import TemporaryDirectory

    import solidlsp
    from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer
    from solidlsp.ls import SymbolQuery, SymbolQueryAllSelector, SymbolQueryQualifiedNameSelector
    from solidlsp.ls_config import LanguageServerConfig, LanguageServerId
    from solidlsp.settings import SolidLSPSettings

    assert Path(solidlsp.__file__).resolve().is_relative_to(Path(os.environ["PYTHONPATH"]))
    names = live_names(count, folders)
    all_names = sorted(names)
    catalog = SymbolQuery(scope_kind="workspace", selector=SymbolQueryAllSelector())

    with TemporaryDirectory(dir=root.parent) as data:
        settings = SolidLSPSettings(
            solidlsp_dir=str(Path(data) / "ls"),
            project_data_path=str(Path(data) / "data"),
            ls_specific_settings={LanguageServerId.MATLAB: {"server_script": str(server / "out/index.js"), "matlab_path": str(matlab)}},
        )
        ls = MatlabLanguageServer(LanguageServerConfig(ls_id=LanguageServerId.MATLAB), str(root), settings)
        try:
            ls.start()
            first = ls.request_symbol_query(catalog)
            assert first.coverage.status == "complete" and len(first.files) == count
            if edits:
                run_live_edits(ls, root, names, edits)
                return
            print("ready", flush=True)
            for line in sys.stdin:
                name = names[int(line) % count]
                suffix = name.split(".", 1)[1]
                queries = [
                    ("warm", SymbolQuery(scope_kind="workspace", selector=ls.parse_symbol_query_selector("/" + name)), [name]),
                    (
                        "suffix",
                        SymbolQuery(
                            scope_kind="workspace", selector=SymbolQueryQualifiedNameSelector(qualified_path=suffix, match_mode="suffix")
                        ),
                        [name],
                    ),
                    ("miss", SymbolQuery(scope_kind="workspace", selector=ls.parse_symbol_query_selector("/" + name + "Missing")), []),
                    ("all", catalog, all_names),
                ]
                samples = {}
                results = []
                for label, query, expected in queries:
                    start = perf_counter_ns()
                    result = ls.request_symbol_query(query)
                    samples[label] = (perf_counter_ns() - start) / 1e6
                    assert result.coverage.status == "complete", result.coverage
                    assert len(result.matched_root_ids) == len(expected)
                    assert sorted(s.qualified_name or "" for f in result.files for s in f.symbols) == expected
                    results.append(result)
                print(json.dumps(samples))
                print(repr(results), flush=True)
        finally:
            ls.stop(shutdown_timeout=12)


def measurement_columns(matlab: Path | None, edits: str) -> tuple[str, ...]:
    """Select timings for the live or pre-indexed workload."""
    if matlab:
        return ("change_to_result", "warm") if edits else LIVE_METRICS
    return EDIT_METRICS if edits else METRICS


def compare(
    pairs: list[list[str]],
    count: int,
    layout: str,
    rounds: int,
    output: TextIO,
    matlab: Path | None = None,
    folders: int = 1,
    edits: str = "",
) -> None:
    """Rotate the first worker and compare all result fields outside the timers."""
    from compare_matlab_references import temporary_project

    metrics = measurement_columns(matlab, edits)
    writer = csv.writer(output, lineterminator="\n")
    with temporary_project() as root, ExitStack() as stack:
        root.mkdir()
        if matlab:
            for qualified in live_names(count, folders):
                package, part, name = qualified.split(".")
                folder = root / f"+{package}" / f"+{part}"
                folder.mkdir(parents=True, exist_ok=True)
                (folder / f"{name}.m").write_text(f"function y = {name}(x)\n    y = x + 1;\nend\n", encoding="utf-8")
        workers = []
        for label, client, server in pairs:
            # load each checkout in a separate interpreter using the same dependencies
            env = dict(os.environ, PYTHONPATH=str(Path(client).resolve() / "src"), PYTHONUTF8="1")
            mode = "--live-worker" if matlab else "--worker"
            command = [sys.executable, __file__, mode, str(root), str(Path(server).resolve()), str(count)]
            command.extend([str(matlab.resolve()), str(folders)] if matlab else [layout])
            command.append(edits)
            process = stack.enter_context(
                subprocess.Popen(command, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding="utf-8")
            )
            assert process.stdout and process.stdin
            assert process.stdout.readline().strip() == "ready", label
            workers.append((label, process.stdin, process.stdout))

        for i in range(-4, rounds):
            reference = None
            for position, (label, request, reply) in enumerate(workers, start=1):
                print(i, file=request, flush=True)
                sample = json.loads(reply.readline())
                result = reply.readline()
                assert result and (reference is None or reference == result), (label, i)
                reference = result
                if i >= 0:
                    writer.writerow([count, layout, i + 1, position, label, *[f"{sample[k]:.6f}" for k in metrics]])
            output.flush()
            workers.append(workers.pop(0))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pair", action="append", nargs=3, metavar=("LABEL", "CLIENT", "SERVER"), required=True)
    parser.add_argument("--files", nargs="+", type=int, default=[32, 512])
    parser.add_argument("--layout", choices=("simple", "nested"), default="simple")
    parser.add_argument(
        "--edits",
        choices=("reparse", "open", "fresh"),
        default="",
        help="Recommit the same text, alternate open buffers or query a new nested function on each live MATLAB edit",
    )
    parser.add_argument("--matlab", type=Path, help="Run built servers with a local MATLAB installation instead of the source harness")
    parser.add_argument("--folders", type=int, default=1, help="Number of packages in each live workspace")
    parser.add_argument("--rounds", type=int, default=32)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.edits == "fresh" and not args.matlab:
        parser.error("--edits fresh requires --matlab to parse each new declaration")
    with args.output.open("w", encoding="utf-8", newline="") as output:
        writer = csv.writer(output, lineterminator="\n")
        writer.writerow(["files", "layout", "round", "position", "variant", *measurement_columns(args.matlab, args.edits)])
        layout = f"live-{args.folders}" if args.matlab else args.layout
        for count in args.files:
            compare(args.pair, count, layout, args.rounds, output, args.matlab, args.folders, args.edits)
            print(f"Compared {args.rounds} rounds on {count} files ({layout})", flush=True)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--live-worker"]:
        run_live_worker(Path(sys.argv[2]), Path(sys.argv[3]), int(sys.argv[4]), Path(sys.argv[5]), int(sys.argv[6]), sys.argv[7])
    elif sys.argv[1:2] == ["--worker"]:
        run_worker(Path(sys.argv[2]), Path(sys.argv[3]), int(sys.argv[4]), sys.argv[5], sys.argv[6])
    else:
        main()
