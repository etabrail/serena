"""Measure new MATLAB sessions through attachment or the first complete Serena workspace query."""

import argparse
import csv
import json
import logging
import sys
from pathlib import Path
from time import perf_counter

from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer
from solidlsp.ls import SymbolQuery, SymbolQueryAllSelector
from solidlsp.ls_config import LanguageServerConfig, LanguageServerId
from solidlsp.settings import SolidLSPSettings

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.compare_matlab_references import temporary_project


class StartupTrace(logging.Handler):
    """Collect server milestones on the same clock as the client query."""

    def __init__(self) -> None:
        super().__init__()
        self.start = perf_counter()
        self.attached_ms: int | None = None
        self.times: dict[str, int] = {"retries": 0}

    def elapsed_ms(self) -> int:
        return round(1000 * (perf_counter() - self.start))

    def emit(self, record: logging.LogRecord) -> None:
        message = record.getMessage()
        if "Launching MATLAB..." in message:
            self.times["launch_ms"] = self.elapsed_ms()
        elif "Started MATLAB (session" in message:
            self.times["connection_ms"] = self.elapsed_ms()
        elif "MVM attach success" in message:
            self.attached_ms = self.elapsed_ms()
        elif "Retrying attach" in message:
            self.times["retries"] += 1
        elif "Workspace parse counts " in message:
            counts, _ = json.JSONDecoder().raw_decode(message.split("Workspace parse counts ", 1)[1])
            self.times.update(
                parsed=counts["parsed"], batches=counts["batches"], matlab_ms=counts["matlabMs"], lookup_ms=counts["lookupMs"]
            )
            if "grouped" in counts:
                self.times["grouped"] = counts["grouped"]
            if "handlerMs" in counts:
                self.times.update(
                    source_ms=counts["sourceMs"],
                    handler_ms=counts["handlerMs"],
                    first_batch_ms=counts["firstBatchMs"],
                    first_handler_ms=counts["firstHandlerMs"],
                    decode_ms=counts["decodeMs"],
                )
        elif "Workspace index counts " in message:
            counts, _ = json.JSONDecoder().raw_decode(message.split("Workspace index counts ", 1)[1])
            self.times.update(index_ms=counts["elapsedMs"], indexed=counts["indexed"])


def measure(server: Path, matlab: Path, project: Path, data: Path, expected: dict[str, list[str]] | None) -> dict[str, int]:
    settings = SolidLSPSettings(
        solidlsp_dir=str(data / "ls"),
        project_data_path=str(data / "data"),
        ls_specific_settings={
            LanguageServerId.MATLAB: {"server_script": str(server), "matlab_path": str(matlab), "index_workspace": expected is not None}
        },
    )
    logger = logging.getLogger(MatlabLanguageServer.__module__)
    trace = StartupTrace()
    logger.addHandler(trace)
    try:
        ls = MatlabLanguageServer(LanguageServerConfig(ls_id=LanguageServerId.MATLAB), str(project), settings)
        try:
            ls.start()
            trace.times["ready_ms"] = trace.elapsed_ms()
            if expected is None:
                if trace.attached_ms is None:
                    raise AssertionError("Startup returned without MVM attachment")
                trace.times["attached_ms"] = trace.attached_ms
                trace.times["launch_to_attach_ms"] = trace.attached_ms - trace.times["launch_ms"]
                return trace.times
            result = ls.request_symbol_query(SymbolQuery(scope_kind="workspace", selector=SymbolQueryAllSelector()))
            trace.times["first_ms"] = trace.elapsed_ms()
            catalog = {Path(file.snapshot.relative_path).as_posix(): [symbol.name for symbol in file.symbols] for file in result.files}
            if result.coverage.status != "complete" or len(result.files) != len(expected) or catalog != expected:
                raise AssertionError(f"Unexpected catalog with {result.coverage.status} coverage and {len(result.files)} files")
            return trace.times
        finally:
            ls.stop(shutdown_timeout=12)
    finally:
        logger.removeHandler(trace)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--servers", nargs="+", type=Path, required=True, help="Built server scripts in comparison order")
    parser.add_argument("--matlab", type=Path, required=True, help="MATLAB installation root")
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--files", type=int, default=200)
    parser.add_argument("--folders", type=int, default=1, help="Distribute the functions across this many folders")
    parser.add_argument(
        "--ready-only", action="store_true", help="Disable workspace indexing and stop each fresh session after MVM attachment"
    )
    parser.add_argument("--cold-only", action="store_true", help="Start every session with an empty parse cache")
    parser.add_argument("--workload", choices=("simple", "branches", "mixed"), default="simple")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    logging.getLogger(MatlabLanguageServer.__module__).setLevel(logging.INFO)
    fields = [
        "round",
        "server",
        "cache",
        "files",
        "launch_ms",
        "connection_ms",
        "retries",
        "ready_ms",
        "parsed",
        "batches",
        "matlab_ms",
        "lookup_ms",
        "indexed",
        "index_ms",
        "first_ms",
        "workload",
        "source_ms",
        "handler_ms",
        "first_batch_ms",
        "first_handler_ms",
        "decode_ms",
        "grouped",
        "folders",
        "position",
    ]
    if args.ready_only:
        fields = [
            "round",
            "server",
            "position",
            "files",
            "folders",
            "workload",
            "launch_ms",
            "connection_ms",
            "attached_ms",
            "launch_to_attach_ms",
            "ready_ms",
            "retries",
        ]
    with temporary_project() as project, args.output.open("w", newline="", encoding="utf-8") as output:
        writer = csv.DictWriter(output, fields, lineterminator="\n")
        writer.writeheader()
        project.mkdir()
        folders = [project]
        if args.folders > 1:
            folders = [project / f"part{i}" for i in range(args.folders)]
            for folder in folders:
                folder.mkdir()
        expected = {}
        for i in range(args.files):
            body = "    v = x .* x;\n"
            encoding, newline = "utf-8", "\r\n"
            if args.workload == "branches" or (args.workload == "mixed" and i % 4 == 1):
                body += "    % Temperature in \u00b0C \U0001f321\n"
                for step in range(6):
                    body += f"    if sum(v) > {step}\n        v = v + {step};\n    else\n        v = abs(v);\n    end\n"
                encoding = ("utf-8", "utf-8-sig")[i % 2]
                newline = ("\r\n", "\n", "\r")[i % 3]

            # keep one quarter of the mixed files on the individual parser
            header = "% Utility function\n" if args.workload == "mixed" and i % 4 == 2 else ""
            path = folders[i % len(folders)] / f"calc{i}.m"
            path.write_text(f"{header}function y = calc{i}(x)\n{body}    y = sum(v) + {i};\nend\n", encoding=encoding, newline=newline)
            expected[path.relative_to(project).as_posix()] = [path.stem]

        servers = list(enumerate(args.servers, start=1))
        for iteration in range(1, args.rounds + 1):
            for position, (number, server) in enumerate(servers, 1):
                data = project.parent / f"round{iteration}-server{number}"
                sessions = ("empty",) if args.cold_only or args.ready_only else ("empty", "saved")
                for cache in sessions:
                    timings = measure(server.resolve(), args.matlab.resolve(), project, data, None if args.ready_only else expected)
                    if args.ready_only:
                        if "indexed" in timings or "parsed" in timings:
                            raise AssertionError(f"Unexpected workspace activity {timings}")
                    elif len(expected) != timings["indexed"] or (
                        "parsed" in timings and timings["parsed"] != (len(expected) if cache == "empty" else 0)
                    ):
                        raise AssertionError(f"Unexpected {cache} cache coverage {timings}")
                    row = dict(
                        round=iteration,
                        server=number,
                        files=args.files,
                        workload=args.workload,
                        folders=args.folders,
                        position=position,
                        **timings,
                    )
                    if not args.ready_only:
                        row["cache"] = cache
                    writer.writerow(row)
                    output.flush()
                    print(iteration, number, cache, timings, flush=True)
            servers.reverse()


if __name__ == "__main__":
    main()
