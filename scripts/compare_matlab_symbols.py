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
from tempfile import TemporaryDirectory
from typing import TextIO

METRICS = ("reindexed", "warm", "all", "client", "catalog")


def run_worker(root: Path, server: Path, count: int, layout: str) -> None:
    """Run the selected client and its persistent server against a shared fixture tree."""
    from benchmark_matlab_symbols import SymbolBenchmark

    import solidlsp

    assert Path(solidlsp.__file__).resolve().is_relative_to(Path(os.environ["PYTHONPATH"]))

    command = ["node", "--import", "tsx", "tests/helpers/querySymbolsHarness.ts"]
    with subprocess.Popen(command, cwd=server, stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding="utf-8") as node:
        benchmark = SymbolBenchmark(server, root, node, count, nested=layout == "nested")
        print("ready", flush=True)
        for line in sys.stdin:
            results = benchmark.run_round(int(line))
            print(json.dumps({key: values[-1] for key, values in benchmark.samples.items()}))
            print(repr(results), flush=True)


def compare(pairs: list[list[str]], count: int, layout: str, rounds: int, output: TextIO) -> None:
    """Rotate the first worker and compare all result fields outside the timers."""
    with ExitStack() as stack:
        root = Path(stack.enter_context(TemporaryDirectory())).resolve() / "workspace"
        root.mkdir()
        workers = []
        for label, client, server in pairs:
            # load each checkout in a separate interpreter using the same dependencies
            env = dict(os.environ, PYTHONPATH=str(Path(client).resolve() / "src"), PYTHONUTF8="1")
            command = [sys.executable, __file__, "--worker", str(root), str(Path(server).resolve()), str(count), layout]
            process = stack.enter_context(
                subprocess.Popen(command, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding="utf-8")
            )
            assert process.stdout and process.stdin
            assert process.stdout.readline().strip() == "ready", label
            workers.append((label, process.stdin, process.stdout))

        writer = csv.writer(output, lineterminator="\n")
        for i in range(-4, rounds):
            reference = None
            for position, (label, request, reply) in enumerate(workers, start=1):
                print(i, file=request, flush=True)
                sample = json.loads(reply.readline())
                result = reply.readline()
                assert result and (reference is None or reference == result), (label, i)
                reference = result
                if i >= 0:
                    writer.writerow([count, layout, i + 1, position, label, *[f"{sample[k]:.6f}" for k in METRICS]])
            output.flush()
            workers.append(workers.pop(0))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pair", action="append", nargs=3, metavar=("LABEL", "CLIENT", "SERVER"), required=True)
    parser.add_argument("--files", nargs="+", type=int, default=[32, 512])
    parser.add_argument("--layout", choices=("simple", "nested"), default="simple")
    parser.add_argument("--rounds", type=int, default=32)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    with args.output.open("w", encoding="utf-8", newline="") as output:
        writer = csv.writer(output, lineterminator="\n")
        writer.writerow(["files", "layout", "round", "position", "variant", *METRICS])
        for count in args.files:
            compare(args.pair, count, args.layout, args.rounds, output)
            print(f"Compared {args.rounds} rounds on {count} files ({args.layout})", flush=True)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--worker"]:
        run_worker(Path(sys.argv[2]), Path(sys.argv[3]), int(sys.argv[4]), sys.argv[5])
    else:
        main()
