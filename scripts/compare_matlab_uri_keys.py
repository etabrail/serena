"""Compare lexical MATLAB source keys in one Python process without filesystem admission."""

# SPDX-License-Identifier: MIT

import argparse
import csv
import gc
import importlib.util
import sys
import tracemalloc
from pathlib import Path
from time import perf_counter_ns

from solidlsp.language_servers.matlab_sources import MatlabSourceTable


def baseline_table(checkout: Path) -> type[MatlabSourceTable]:
    """Load the earlier table with the same Python dependencies."""
    path = checkout / "src/solidlsp/language_servers/matlab_sources.py"
    spec = importlib.util.spec_from_file_location("baseline_sources", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module.MatlabSourceTable


def file_uris(count: int, group: str) -> list[str]:
    """Generate absolute local URIs with escaped spaces and Unicode."""
    folder = Path.cwd() / "model \u00e9" / group
    return [(folder / f"caller{i:04}.m").as_uri() for i in range(count)]


def retained_bytes(table: type[MatlabSourceTable]) -> int:
    """Measure allocations retained after one pass through 4,096 unique URIs."""
    gc.collect()
    tracemalloc.start()
    for uri in file_uris(4096, "memory"):
        table.checked_file_key(uri)
    gc.collect()
    used, _ = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    return used


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    tables = [("base", baseline_table(args.baseline)), ("new", MatlabSourceTable)]
    for name, table in tables:
        print(name, retained_bytes(table), "retained bytes")

    # alternate which version first sees the same URIs and check every lexical key
    with args.output.open("w", encoding="utf-8", newline="") as output:
        writer = csv.writer(output, lineterminator="\n")
        writer.writerow(["files", "mode", "round", "first", "base_ms", "new_ms"])
        for count, mode in [(32, "repeat"), (128, "repeat"), (256, "repeat"), (256, "fresh"), (4352, "repeat")]:
            for i in range(-3, 25):
                uris = file_uris(count, f"{mode}{count}_{i if mode == 'fresh' else 0}")
                samples = {}
                keys = {}
                for name, table in tables:
                    lookup = table.checked_file_key
                    start = perf_counter_ns()
                    keys[name] = [lookup(uri) for uri in uris]
                    samples[name] = (perf_counter_ns() - start) / 1e6
                assert keys["base"] == keys["new"]
                writer.writerow([count, mode, i, tables[0][0], samples["base"], samples["new"]])
                tables.reverse()


if __name__ == "__main__":
    main()
