# MATLAB reference request performance

See [MATLAB test-impact performance](matlab_impact_performance.md) for searches across several levels of callers.

A search for a function called by 256 other files took **72.8 ms**
in the median, down from **183.7 ms**. Both versions produced the same
target, owners, locations, source snapshots and coverage in every round.
The largest saving came from resolving paths during project admission.

These measurements start with a bound name and an indexed workspace.
They include the request, response and conversion to Serena's
`AuthoritativeReferencesResult`. They exclude startup, initial indexing,
target capture, body reads and display. See [cold indexing](matlab_cold_indexing.md)
for the first workspace query.

## Indexed comparisons

The control used Serena `86a0c429` and MATLAB-language-server `c65622e`.
The host ran Windows on an Intel Core Ultra 9 285H with Python 3.13.18
and Node 26.15.1. The framed stdio harness used the real reference
engine and adapter with a fixed MATLAB path map and prepared declarations.

Each cell gives the median / inclusive p95 in milliseconds. A win means
the new pair completed the same request faster in that round. Files
exclude the target. Sites count calls per calling file.

| Trial | Files | Callers | Sites | Control | New | Wins |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| tiny | 8 | 8 | 1 | 7.096 / 10.902 | 4.351 / 6.575 | 30/32 |
| many | 256 | 256 | 1 | 183.746 / 209.850 | 72.755 / 81.033 | 32/32 |
| sparse | 512 | 4 | 1 | 18.304 / 27.719 | 7.352 / 10.980 | 32/32 |
| repeat | 32 | 16 | 16 | 33.874 / 48.389 | 11.905 / 18.784 | 32/32 |
| overflow | 4608 | 4 | 1 | 134.600 / 158.086 | 85.586 / 115.766 | 12/12 |

The [individual samples](../_static/matlab-reference-timings.csv)
include execution order. Each worker ran its own Python and Node processes.
Workers shared one temporary tree. The first worker moved to the end after
each round. The driver discarded four warmups. It checked coverage, owner
order and line numbers after each request. It compared the complete result
representation with the first response outside the timer.

## Separating the changes

The `factor` trial rotated four combinations for 24 rounds on 256 callers.
The RPC column includes server work, transport and JSON conversion.
The client column gives total time minus the RPC interval for each request.
The columns show independent medians in ms.

| Pair | Total | RPC | Client |
| --- | ---: | ---: | ---: |
| Control | 183.614 | 47.611 | 134.960 |
| Server only | 146.579 | 19.074 | 127.554 |
| Client only | 101.411 | 49.548 | 52.910 |
| Both | 74.100 | 18.976 | 54.653 |

Each variant beat the control in all 24 rounds. The
[server study](https://github.com/etabrail/MATLAB-language-server/blob/main/docs/reference-scan-performance.md)
covers directory checks and URI conversions. The two repositories can
upgrade independently.

## Client trials

A separate cProfile run covered 12 requests with 256 callers. Admission
took 2.165 s of the 2.461 s spent decoding. The client normalized 3084
workspace paths and called Windows realpath 9288 times. Profiling and
harness statistics affected this run. We excluded it from latency results.

1. **Resolve less often.** Reuse the decoded source path. Resolve workspace
   roots within the response. Use the same resolved file for containment
   and duplicate detection. In the 15-round `client` trial, the client
   median fell from 136.111 to 70.437 ms with sequential lookups. Keep
   trust, authority, existence and ignore checks for each response.
2. **Overlap Windows lookups.** Four ordered batches reduced that median
   to 57.307 ms. Ignore decisions and source binding still run in wire
   order. At 32 sources (`client32`), four workers raised client time from
   6.099 to 7.340 ms. We rejected the symbol query cutoff for navigation.
3. **Choose the cutoff.** Each trial below ran 20 rounds with the same
   new server. The table gives complete request medians in ms. Source
   counts include the target. Each workspace also had one unrelated file.

| Trial | Sources | Sequential | Four workers | Parallel wins |
| --- | ---: | ---: | ---: | ---: |
| pool64 | 64 | 17.287 | 17.970 | 8/20 |
| pool128 | 128 | 44.316 | 29.103 | 18/20 |
| pool256 | 256 | 84.798 | 64.168 | 19/20 |

Use four temporary workers for Windows navigation responses with at least
128 sources. Other systems use sequential lookups. The shared symbol
query path retains its existing threshold of 32. The pilot overlapped
build and lint work. The separate confirmation ran after those tasks.
The CSV retains the exploratory variants as measurements.

## Live MATLAB confirmation

Four fresh MATLAB R2026b sessions used built servers and the same 128
callers. We ran the control, new pair, new pair and control in that order.
Each session completed four warmups and 20 measured requests. Session
medians were 105.170, 45.382, 46.229 and 95.659 ms. Every result matched.
The `live` rows use session number for position.

| Interval | Control median / p95, ms | New median / p95, ms |
| --- | ---: | ---: |
| Complete request | 100.098 / 130.135 | 45.407 / 51.747 |
| RPC | 30.977 / 38.082 | 12.010 / 15.555 |
| Client | 69.143 / 90.579 | 33.208 / 37.757 |

The median fell **54.6%** across 40 requests per pair. Each build had
only two independent sessions. Requests within a session share caches.
These functions share a directory and call a single public function.
Other layouts, network drives and complex MATLAB dispatch can give
different results.

An early timing wrapper rejected the shutdown timeout argument after
the requests completed. We fixed the wrapper and repeated both server
trials. The CSV omits that run and a six-request live pilot.

## Reproduce

Use two client and two server checkouts with dependencies installed.
Use the new Serena checkout and its Python environment. Use the same
`tests/helpers/navigationStdioHarness.ts` in each server checkout for
the indexed runs. Copy it into a disposable control checkout. This lets
both builds disable statistics writes during the benchmark. Leave Python
assertions enabled.

```powershell
$c = '../serena-control'
$b = '../server-control'
$m = '../MATLAB-language-server'
$f = 'scripts/compare_matlab_references.py'
$pair = @('--pair', 'base', $c, $b, '--pair', 'final', '.', $m)
python $f @pair --files 8 --callers 8 --rounds 32 --output tiny.csv
python $f @pair --rounds 32 --output many.csv
python $f @pair --files 512 --callers 4 --rounds 32 --output sparse.csv
python $f @pair --files 32 --callers 16 --sites 16 --rounds 32 --output repeat.csv
python $f @pair --files 4608 --callers 4 --rounds 12 --output overflow.csv
python $f --pair base $c $b --pair server $c $m --pair final . $m --pair client . $b --rounds 24 --output factor.csv
```

For the live run, build both production bundles. Set the installation
path for this machine. Each pair starts a new session.

```powershell
npm.cmd --prefix $b run package
npm.cmd --prefix $m run package
$matlab = 'C:\Program Files\MATLAB\R2026b'
python $f @pair --pair final . $m --pair base $c $b --files 128 --callers 128 --rounds 20 --matlab $matlab --output live.csv
```
