"""Time paired MATLAB workspace queries against an indexed package tree."""

# SPDX-License-Identifier: MIT

import argparse
import json
import subprocess
from collections import defaultdict
from pathlib import Path
from statistics import median, quantiles
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from typing import Any
from unittest.mock import Mock

from solidlsp.language_servers.matlab_language_server import MATLAB_ANALYSIS_PROTOCOL_VERSION, MatlabLanguageServer
from solidlsp.language_servers.matlab_symbol_query import MatlabSymbolQuery
from solidlsp.ls import SymbolQuery, SymbolQueryAllSelector, SymbolQueryResult
from solidlsp.ls_config import LanguageServerConfig, LanguageServerId
from solidlsp.settings import SolidLSPSettings
from solidlsp.symbol_source import OpenSourceEvidence


def package_file(root: Path, package: str, fixture: dict[str, Any]) -> dict[str, Any]:
    """Place the server's callee fixture in a separate MATLAB package."""
    path = root / f"+{package}" / fixture["relativePath"]
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(fixture["source"].encode())
    scope = {"variableDefinitions": [], "variableReferences": [], "functionOrUnboundReferences": [], "globals": []}
    function = {
        **scope,
        "declarationNameId": {"name": fixture["declarationName"], "range": fixture["selectionRange"]},
        "range": fixture["declarationRange"],
        "isPublic": True,
        "isPrototype": False,
        "isConstructor": False,
        "isStaticMethod": False,
        "nestedScopes": [],
        "inputArgs": [],
        "outputArgs": [],
        "argumentsBlocks": [],
    }
    return {
        "uri": path.as_uri(),
        "normalizedSourceText": fixture["source"],
        "rawByteSha256": fixture["sha256"],
        "codeInfo": {
            "package": package,
            "sections": [],
            "classReferences": [],
            "conditionalBlocks": [],
            "hasClassInfo": False,
            "globalScope": {**scope, "functionScopes": [function]},
        },
    }


class SymbolBenchmark:
    """Run the adapter and the server's stdio fixture in one persistent session."""

    def __init__(
        self, server: Path, root: Path, process: subprocess.Popen[str], count: int, *, nested: bool = False, open_edits: bool = False
    ) -> None:
        self.process = process
        self.samples: dict[str, list[float]] = defaultdict(list)
        self.ls = MatlabLanguageServer(
            LanguageServerConfig(ls_id=LanguageServerId.MATLAB),
            str(root),
            SolidLSPSettings(
                solidlsp_dir=str(root.parent / "solidlsp"),
                project_data_path=str(root.parent / "data"),
                ls_specific_settings={LanguageServerId.MATLAB: {"server_script": str(server / "out/index.js"), "matlab_path": str(server)}},
            ),
        )
        self.ls.server_started = True
        self.ls._protocol_session = self.ls._MatlabAnalysisProtocolSession(version=MATLAB_ANALYSIS_PROTOCOL_VERSION, index_workspace=True)
        self.ls.server = Mock()
        self.ls.server.send_request = self.send_request

        # build a real file tree before timing the indexed queries
        fixtures = json.loads((server / "tests/fixtures/matlab-navigation.json").read_text(encoding="utf-8"))["fixtures"]
        callee = fixtures["basic_function"]["callee"]
        folder = root / "model tools" / "test suite" / "calc-\u00e9" / "+shared" / "+math" if nested else root
        folder.mkdir(parents=True, exist_ok=True)
        prefix = "shared.math." if nested else ""
        self.names = [f"{prefix}pkg{i}.callee" for i in range(count)]
        self.open_version = 0
        self.revisions: list[dict[str, Any]] = []
        first = callee
        if open_edits:
            # both bodies have the same declaration and selection ranges as callee
            self.revisions = [fixtures["outgoing_races"][key] for key in ("helperV1", "helperV2")]
            first = {**callee, **self.revisions[0], "declarationName": "helper"}
            self.names[0] = f"{prefix}pkg0.helper"
        self.files = [package_file(folder, f"pkg{i}", first if i == 0 else callee) for i in range(count)]
        self.exchange({"op": "init", "workspaceFolderUris": [root.as_uri()], "files": self.files})
        self.all_symbols = SymbolQuery(scope_kind="workspace", selector=SymbolQueryAllSelector())

    def exchange(self, command: dict[str, Any]) -> dict[str, Any]:
        assert self.process.stdin and self.process.stdout
        self.process.stdin.write(json.dumps(command) + "\n")
        self.process.stdin.flush()
        reply = json.loads(self.process.stdout.readline())
        assert reply["ok"], reply
        return reply

    def send_request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        assert method == "matlab/querySymbols"
        start = perf_counter_ns()
        self.response = self.exchange({"op": "query", "params": params})["result"]
        self.exchange_ms = (perf_counter_ns() - start) / 1e6
        return self.response

    def measure(self, label: str, query: SymbolQuery, expected: list[str]) -> SymbolQueryResult:
        start = perf_counter_ns()
        result = self.ls.request_symbol_query(query)
        elapsed = (perf_counter_ns() - start) / 1e6
        self.samples[label].append(elapsed)
        if label == "all":
            self.samples["client"].append(elapsed - self.exchange_ms)

        # check coverage, root count and exact qualified names outside the timer
        assert result.coverage.status == "complete", result.coverage
        assert len(result.matched_root_ids) == len(expected)
        assert sorted(s.qualified_name or "" for f in result.files for s in f.symbols) == sorted(expected)
        return result

    def run_lookups(self, i: int) -> list[SymbolQueryResult]:
        """Commit a parse and time exact lookups in the changed file and its neighbor."""
        index = 0 if self.revisions else i % len(self.files)
        file = self.files[index]
        if self.revisions:
            self.open_version += 1
            revision = self.revisions[self.open_version % len(self.revisions)]
            file = {
                **file,
                "openDocument": {"version": self.open_version, "text": revision["source"]},
                "normalizedSourceText": revision["source"],
                "textUtf8Sha256": revision["sha256"],
            }

        # time the write separately from each query
        start = perf_counter_ns()
        self.exchange({"op": "setFile", "file": file})
        self.samples["commit"].append((perf_counter_ns() - start) / 1e6)
        results = []
        for offset, label in enumerate(("reindexed", "warm")):
            name = self.names[(index + offset) % len(self.names)]
            query = SymbolQuery(scope_kind="workspace", selector=self.ls.parse_symbol_query_selector("/" + name))
            results.append(self.measure(label, query, [name]))
            self.samples[label + "_rpc"].append(self.exchange_ms)

        if self.revisions:
            evidence = results[0].files[0].snapshot.evidence
            assert isinstance(evidence, OpenSourceEvidence) and evidence.open_version == self.open_version
        return results

    def run_round(self, i: int) -> list[SymbolQueryResult]:
        """Time one revision change, two lookups and a full catalog request."""
        results = self.run_lookups(i)

        # replay exactly the same response to isolate wire decoding from disk admission
        results.append(self.measure("all", self.all_symbols, self.names))
        decoder = MatlabSymbolQuery(self.ls, self.all_symbols)
        start = perf_counter_ns()
        catalog = decoder._decode_catalog(self.response)
        self.samples["catalog"].append((perf_counter_ns() - start) / 1e6)
        assert len(catalog.symbols_by_id) == len(self.names)
        return results

    def run(self, rounds: int) -> None:
        for i in range(-4, rounds):
            if i == 0:
                self.samples.clear()
            self.run_round(i)

        for name, values in self.samples.items():
            p95 = quantiles(values, n=100, method="inclusive")[94]
            print(f"{len(self.files):4} {name:10} median {median(values):8.3f} ms  p95 {p95:8.3f} ms", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", type=Path, required=True)
    parser.add_argument("--files", type=int, nargs="+", default=[32, 512])
    parser.add_argument("--rounds", type=int, default=30)
    args = parser.parse_args()
    server = args.server.resolve()
    command = ["node", "node_modules/tsx/dist/cli.mjs", "tests/helpers/querySymbolsHarness.ts"]
    for count in args.files:
        with (
            TemporaryDirectory() as temp,
            subprocess.Popen(command, cwd=server, stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding="utf-8") as process,
        ):
            root = Path(temp).resolve() / "workspace"
            root.mkdir()
            SymbolBenchmark(server, root, process, count).run(args.rounds)


if __name__ == "__main__":
    main()
