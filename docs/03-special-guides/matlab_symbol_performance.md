# MATLAB workspace symbol performance

See the [follow-up on file changes and large responses](matlab_symbol_trials.md).

See [MATLAB startup, parsing and the first workspace index](matlab_startup_performance.md) for measurements from a fresh process.

Returning all 512 qualified functions took a median of 127.881 ms, down
from 238.481 ms. Serena's work outside the stdio exchange fell from
222.106 ms to 123.770 ms. Resolving each file and workspace root repeatedly
accounted for much of the client time.

## Measurements

Baseline revisions were Serena `13b5b47e` and MATLAB-language-server `b646007`.
The test ran on Windows with an Intel Core Ultra 9 285H, CPython 3.13.18 and
Node 26.15.1. It used a trusted workspace with one root and one `callee.m`
fixture per MATLAB package. It supplied parsed declarations through the
server's `querySymbolsHarness.ts`. Serena used real files, the public symbol
request, project admission and coverage checks.

Each cell gives the median and the inclusive 95th percentile in milliseconds.
The last column counts rounds in which the final pair took less time.

| Files | Measurement | Baseline | Final | Faster rounds |
| ---: | --- | ---: | ---: | ---: |
| 32 | Exact after one recommit | 2.415 / 3.941 | 2.008 / 2.996 | 25/32 |
| 32 | Warm exact | 2.113 / 2.914 | 1.259 / 1.755 | 32/32 |
| 32 | All symbols | 12.279 / 13.651 | 6.488 / 8.557 | 32/32 |
| 32 | Client portion of all symbols | 10.732 / 12.387 | 6.107 / 8.016 | 32/32 |
| 32 | Catalog replay | 0.794 / 0.869 | 0.626 / 0.721 | 32/32 |
| 512 | Exact after one recommit | 15.924 / 20.746 | 10.287 / 15.457 | 30/32 |
| 512 | Warm exact | 14.162 / 20.302 | 1.594 / 2.324 | 32/32 |
| 512 | All symbols | 238.481 / 362.775 | 127.881 / 197.015 | 32/32 |
| 512 | Client portion of all symbols | 222.106 / 340.366 | 123.770 / 181.821 | 32/32 |
| 512 | Catalog replay | 16.569 / 26.557 | 15.677 / 24.069 | 18/32 |

## Hypotheses and decisions

1. **Range checks might dominate decoding.** Each symbol passed two ranges
   through validation twice. The first trial compared the validated endpoints
   directly. The server also reduced URI conversions. Small catalog replay
   fell from 0.794 to 0.643 ms. Large replay rose from 16.569 to 17.770 ms.
   The large client median rose to 270.664 ms and beat baseline in only
   16 rounds. Keep the single validation pass. The data give no consistent
   large-workspace gain from this change alone.
2. **Path resolution might dominate file admission.** A separate cProfile run
   recorded 3,598 admitted files and 10,856 calls to Windows realpath across
   seven rounds and setup. File admission consumed 2.19 s of the 2.55 s in
   response decoding. Resolve each workspace folder once per response.
   Reuse the resolved file for duplicate detection. Pass the canonical path
   straight to scope matching. The second trial also reused the server catalog.
   The large client median fell to 147.109 ms and beat baseline in all 32 rounds.
   Each file still undergoes project, ignore and containment checks.
3. **Reindexing might benefit from keeping parse identity.** The final server
   also reused the URI and key for each unchanged parse. The large first
   query fell from 13.968 to 10.287 ms against the second trial. The two
   variants used the same client. Their client times show the remaining
   run-to-run variation. See the [server study](https://github.com/etabrail/MATLAB-language-server/blob/main/docs/workspace-symbol-performance.md)
   for the memory cost and invalidation rules.

## Repeat the workload

Install dependencies in both sibling checkouts. Build the server bundle.
Run the benchmark from Serena.

```powershell
npm.cmd --prefix ..\MATLAB-language-server run package
.\.venv\Scripts\python.exe scripts\benchmark_matlab_symbols.py --server ..\MATLAB-language-server --files 32 512 --rounds 32
```

The command measures the current pair. To measure a baseline, use separate
checkouts at the revisions above. Copy the same benchmark script into the
baseline Serena checkout. Use each checkout's own Python environment.

The benchmark warms up for four rounds. It recommits one fixture before
each round to advance the index revision. The first query selects that
package's function. The next selects another package. The third requests
all symbols. Timers exclude the recommit, setup and result assertions.
The client interval subtracts the stdio exchange, including JSON conversion,
from the full request. Catalog replay measures a separate decode of the
all-symbol response before file admission. These intervals overlap in scope.
Do not add them.

The [individual timings](../_static/matlab-symbol-timings.csv) include the
baseline and all three cumulative trials. Sequential pilot runs varied
substantially. For the recorded comparison, one Python driver used the same
temporary tree for all four variants. Each variant kept its own Node process.
The first round ran `base`, `first`, `second`, `final`. Each round rotated
the first variant to the end. The driver checked equality of the three
complete query results across variants outside the timers. The standalone
benchmark checks coverage, root counts and qualified names.

These measurements cover indexed workspace queries. They exclude MATLAB
startup, parsing, symbol bodies and rendering. The fixture has one symbol
per file. Large classes and projects with many workspace roots can have
different costs.
