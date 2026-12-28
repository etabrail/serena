"""Measure new MATLAB sessions through the first complete Serena workspace query."""

import argparse
import csv
import json
import logging
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer
from solidlsp.ls import SymbolQuery, SymbolQueryAllSelector
from solidlsp.ls_config import LanguageServerConfig, LanguageServerId
from solidlsp.settings import SolidLSPSettings


class StartupTrace(logging.Handler):
    """Collect server milestones on the same clock as the client query."""

    def __init__(self) -> None:
        super().__init__()
        self.start = perf_counter()
        self.times: dict[str, int] = {"retries": 0}

    def elapsed_ms(self) -> int:
        return round(1000 * (perf_counter() - self.start))

    def emit(self, record: logging.LogRecord) -> None:
        message = record.getMessage()
        if "Launching MATLAB..." in message:
            self.times["launch_ms"] = self.elapsed_ms()
        elif "Started MATLAB (session" in message:
            self.times["connection_ms"] = self.elapsed_ms()
        elif "Retrying attach" in message:
            self.times["retries"] += 1
        elif "Workspace parse counts " in message:
            counts, _ = json.JSONDecoder().raw_decode(message.split("Workspace parse counts ", 1)[1])
            self.times.update(
                parsed=counts["parsed"], batches=counts["batches"], matlab_ms=counts["matlabMs"], lookup_ms=counts["lookupMs"]
            )
        elif "Workspace index counts " in message:
            counts, _ = json.JSONDecoder().raw_decode(message.split("Workspace index counts ", 1)[1])
            self.times.update(index_ms=counts["elapsedMs"], indexed=counts["indexed"])


def measure(server: Path, matlab: Path, project: Path, data: Path, expected: set[str]) -> dict[str, int]:
    settings = SolidLSPSettings(
        solidlsp_dir=str(data / "ls"),
        project_data_path=str(data / "data"),
        ls_specific_settings={LanguageServerId.MATLAB: {"server_script": str(server), "matlab_path": str(matlab)}},
    )
    logger = logging.getLogger(MatlabLanguageServer.__module__)
    trace = StartupTrace()
    logger.addHandler(trace)
    try:
        ls = MatlabLanguageServer(LanguageServerConfig(ls_id=LanguageServerId.MATLAB), str(project), settings)
        try:
            ls.start()
            trace.times["ready_ms"] = trace.elapsed_ms()
            result = ls.request_symbol_query(SymbolQuery(scope_kind="workspace", selector=SymbolQueryAllSelector()))
            trace.times["first_ms"] = trace.elapsed_ms()
            names = {symbol.name for file in result.files for symbol in file.symbols}
            if result.coverage.status != "complete" or len(result.files) != len(expected) or names != expected:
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
    ]
    with TemporaryDirectory() as tmp, args.output.open("w", newline="", encoding="utf-8") as output:
        writer = csv.DictWriter(output, fields, lineterminator="\n")
        writer.writeheader()
        project = Path(tmp) / "project"
        project.mkdir()
        expected = {f"calc{i}" for i in range(args.files)}
        for i in range(args.files):
            (project / f"calc{i}.m").write_text(
                f"function y = calc{i}(x)\n    v = x .* x;\n    y = sum(v) + {i};\nend\n", encoding="utf-8", newline="\r\n"
            )
        servers = list(enumerate(args.servers, start=1))
        for iteration in range(1, args.rounds + 1):
            for number, server in servers:
                data = Path(tmp) / f"round{iteration}-server{number}"
                for cache in ("empty", "saved"):
                    timings = measure(server.resolve(), args.matlab.resolve(), project, data, expected)
                    writer.writerow(dict(round=iteration, server=number, cache=cache, files=args.files, **timings))
                    output.flush()
                    print(iteration, number, cache, timings, flush=True)
            servers.reverse()


if __name__ == "__main__":
    main()
