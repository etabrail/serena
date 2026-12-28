"""Compare indexed MATLAB reference requests across client and server checkouts."""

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
from time import perf_counter_ns
from typing import Any, TextIO
from unittest.mock import patch


def make_project(root: Path, files: int, callers: int, sites: int) -> None:
    """Write one target, its callers and the remaining unrelated functions."""
    root.mkdir()
    for i in range(files + 1):
        name = f"caller{i:04}" if i else "callee"
        body = "    y = callee(x);\n" * sites if 0 < i <= callers else "    y = x + 1;\n"
        (root / f"{name}.m").write_bytes(f"function y = {name}(x)\n{body}end\n".encode())


def run_worker(root: Path, server: Path, callers: int, sites: int, matlab: str) -> None:
    """Bind one named target and measure complete requests through a persistent server."""
    import solidlsp
    from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer
    from solidlsp.ls_config import LanguageServerConfig, LanguageServerId
    from solidlsp.navigation import BoundNameTarget
    from solidlsp.settings import SolidLSPSettings

    assert Path(solidlsp.__file__).resolve().is_relative_to(Path(os.environ["PYTHONPATH"].split(os.pathsep)[0]))
    with TemporaryDirectory() as tmp:
        data = Path(tmp)
        if matlab:
            settings = SolidLSPSettings(
                solidlsp_dir=str(data / "ls"),
                project_data_path=str(data / "data"),
                ls_specific_settings={LanguageServerId.MATLAB: {"server_script": str(server / "out/index.js"), "matlab_path": matlab}},
            )
            ls = MatlabLanguageServer(LanguageServerConfig(ls_id=LanguageServerId.MATLAB), str(root), settings)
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
                "pathMap": {"callee": (root / "callee.m").as_uri()},
            }
            launcher = peer.write_launcher(data, fixture)
            ls = launcher.create_language_server(root)

        try:
            ls.start()
            if not matlab:
                assert not launcher.stats_path.exists(), "Use the same navigation harness with recordStats support in both checkouts"
            nav = ls.get_authoritative_navigation()
            source, _ = nav.capture_source_view("callee.m")
            target = BoundNameTarget(source=source, selector=nav.parse_named_selector("callee"))
            expected = [(f"caller{i:04}", line) for i in range(1, callers + 1) for line in range(1, sites + 1)]
            send = ls.server.send_request
            rpc_ns = 0

            def timed_send(*args: Any, **kwargs: Any) -> Any:
                nonlocal rpc_ns
                start = perf_counter_ns()
                result = send(*args, **kwargs)
                rpc_ns = perf_counter_ns() - start
                return result

            with patch.object(ls.server, "send_request", timed_send):
                print("ready", flush=True)
                for _request in sys.stdin:
                    start = perf_counter_ns()
                    result = nav.resolve_references(target)
                    total_ns = perf_counter_ns() - start

                    # compare owners, order and coverage before returning the entire result for comparison
                    assert result.coverage.status == "complete", result.coverage
                    assert result.target and result.target.name == "callee"
                    actual = [(o.owner.name if o.owner else None, o.range.start.line) for o in result.occurrences]
                    assert actual == expected, (len(actual), actual[:3])
                    print(json.dumps([total_ns, rpc_ns, total_ns - rpc_ns]))
                    print(repr(result), flush=True)
        finally:
            ls.stop(shutdown_timeout=12)


def compare(args: argparse.Namespace, output: TextIO) -> None:
    """Alternate persistent workers, or run live sessions one at a time in argument order."""
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(["files", "callers", "sites", "round", "position", "variant", "total_ms", "rpc_ms", "client_ms"])
    with TemporaryDirectory() as tmp:
        root = Path(tmp).resolve() / "project"
        make_project(root, args.files, args.callers, args.sites)
        groups = [[pair] for pair in args.pair] if args.matlab else [args.pair]
        reference = None
        for session, group in enumerate(groups, start=1):
            with ExitStack() as stack:
                workers = []
                for label, client, server in group:
                    paths = [str(Path(client).resolve() / "src"), str(Path(__file__).resolve().parents[1])]
                    env = dict(os.environ, PYTHONPATH=os.pathsep.join(paths), PYTHONUTF8="1")
                    command = [
                        sys.executable,
                        __file__,
                        "--worker",
                        str(root),
                        str(Path(server).resolve()),
                        str(args.callers),
                        str(args.sites),
                        args.matlab,
                    ]
                    worker = stack.enter_context(
                        subprocess.Popen(command, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding="utf-8")
                    )
                    assert worker.stdin and worker.stdout
                    assert worker.stdout.readline().strip() == "ready", label
                    workers.append((label, worker.stdin, worker.stdout))

                # exclude four warmups, including the initial live workspace index
                for i in range(-4, args.rounds):
                    for position, (label, request, reply) in enumerate(workers, start=1):
                        print(i, file=request, flush=True)
                        sample = json.loads(reply.readline())
                        result = reply.readline()
                        assert result and (reference is None or reference == result), (label, i)
                        reference = result
                        if i >= 0:
                            order = session if args.matlab else position
                            writer.writerow(
                                [args.files, args.callers, args.sites, i + 1, order, label, *[f"{ns / 1e6:.6f}" for ns in sample]]
                            )
                    output.flush()
                    workers.append(workers.pop(0))
            print("Compared", group, flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pair", action="append", nargs=3, metavar=("LABEL", "CLIENT", "SERVER"), required=True)
    parser.add_argument("--files", type=int, default=256, help="Number of files besides the target")
    parser.add_argument("--callers", type=int, default=256)
    parser.add_argument("--sites", type=int, default=1, help="Calls per caller")
    parser.add_argument("--rounds", type=int, default=24)
    parser.add_argument("--matlab", default="", help="Use a live MATLAB installation and built servers")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    with args.output.open("w", encoding="utf-8", newline="") as output:
        compare(args, output)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--worker"]:
        run_worker(Path(sys.argv[2]), Path(sys.argv[3]), int(sys.argv[4]), int(sys.argv[5]), sys.argv[6])
    else:
        main()
