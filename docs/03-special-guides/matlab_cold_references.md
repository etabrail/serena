# Cold MATLAB reference searches with one to four hits

A first search on a populated index took **65.2% less time at
2,048 functions** and **76.5% less at 8,192**. The updated server
won all 32 paired requests. With MATLAB startup and indexing, the median rose from
55.106 to 59.625 seconds. Each build won two of four live pairs.

The [previous study](matlab_few_hits.md) measured a one-hit first
request followed by other names in the same session. Here every
hit count gets its own fresh process. The [server study](https://github.com/etabrail/MATLAB-language-server/blob/84eac630ee7996ebc56200791dc3a54b765e5c52/docs/cold-references.md)
describes the attempts, including a larger MATLAB indexing batch
that we rejected. The production change defers line and scope
analysis and uses the existing workspace revision check. The
Serena change affects the benchmark driver only.

## First request on a populated index

Each pair used the same files and target. The indexed stdio
harness runs the navigation provider with a fixed path map.
The clock covers `resolve_references` after source capture.
Times show median / inclusive p95 in ms. Reductions compare
medians. A win means a lower total time in the same round.

| Functions | Hits | Base | New | Reduction | Wins |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 2,048 | 1 | 51.037 / 63.019 | 16.137 / 16.526 | 68.4% | 4/4 |
| 2,048 | 2 | 50.861 / 60.580 | 18.664 / 20.144 | 63.3% | 4/4 |
| 2,048 | 3 | 51.881 / 56.752 | 20.733 / 22.964 | 60.0% | 4/4 |
| 2,048 | 4 | 51.483 / 53.448 | 17.861 / 21.512 | 65.3% | 4/4 |
| 8,192 | 1 | 133.071 / 140.542 | 30.277 / 38.200 | 77.2% | 4/4 |
| 8,192 | 2 | 119.313 / 127.913 | 32.266 / 38.668 | 73.0% | 4/4 |
| 8,192 | 3 | 119.304 / 121.428 | 27.622 / 28.217 | 76.8% | 4/4 |
| 8,192 | 4 | 114.336 / 121.647 | 26.693 / 33.010 | 76.7% | 4/4 |

Four observations per cell give limited evidence about tails.
Pooling individual requests at each size gives these medians.
The RPC includes transport and JSON. Client time is the remainder
of each request. The median paired saving subtracts within each
round before taking the median.

| Trial | Total ms, base / new | RPC ms, base / new | Client ms, base / new | Paired saving ms |
| --- | ---: | ---: | ---: | ---: |
| medium | 51.530 / 17.912 | 49.226 / 15.358 | 2.288 / 2.242 | 33.064 |
| large | 119.304 / 27.987 | 116.874 / 25.558 | 2.355 / 2.393 | 89.338 |

At 8,192 functions the request median fell from 116.776 to
31.316 ms among workers launched first. Among those launched
second it fell from 121.363 to 27.200 ms. The saving persisted
in both positions. Including harness startup reduced the relative
gain. Start to first result fell from 674.721 to 631.799 ms at
2,048 functions (13/16 wins) and from 871.359 to 747.575 ms at
8,192 (14/16). At 8,192 the p95 for this wider interval rose from
909.715 to 962.567 ms.

## From a cold MATLAB start

We launched a new production server and MATLAB process for every
request. Each used an empty data directory. No workspace symbol
query preceded the reference. We retained the operating system's
file cache. The request interval includes any remaining indexing
and the first live path lookups. The last column includes startup.
Times are in seconds. Each cell gives base / new.

| Hits | First launch | Start | Request | Start to first result |
| ---: | --- | ---: | ---: | ---: |
| 1 | Base | 21.125 / 21.477 | 39.586 / 42.528 | 60.716 / 64.016 |
| 2 | New | 8.020 / 19.360 | 41.472 / 40.066 | 49.497 / 59.429 |
| 3 | Base | 23.449 / 24.553 | 54.931 / 35.259 | 78.388 / 59.822 |
| 4 | New | 14.020 / 10.794 | 28.176 / 31.280 | 42.210 / 42.092 |

The median from start to first result **rose from 55.106 to
59.625 s**. New won two of four pairs. The median paired change
was 1.591 s slower. For the request alone, the median fell from
40.529 to 37.662 s, also with two wins. Taking differences within
pairs gives a median of 0.767 s slower for the request. The
three-hit pair accounts for the largest improvement. With one
pair per count we cannot attribute differences to hit count.

Startup ranged from 8.020 to 24.553 s. That variation far exceeds
the 33 ms median paired saving on the populated index of this
size. These runs show no consistent improvement in time to first
result from a fresh MATLAB start. Neither startup nor the parser
changed. The live bundles used the same logic as the final source.
A lint fix split a scope assignment and its return into two statements.

All eight live requests passed result comparison. Windows held
the empty project directory open after the last shutdown. The
driver exited with a sharing violation during cleanup. We removed
the empty directory after release. The driver now retries that
Windows error for up to ten seconds outside the timer. We held a
test project's working directory open in a child process for
1.2 s and confirmed removal after the child exited.
A separate check with the rebuilt server and `--files 1024 --callers
2 --spread --fresh --after-index --rounds 1` also exited cleanly
with live MATLAB. Startup took 14.332 s, the symbol request took
13.813 s and the two-hit reference took 1.731 s. This single check
is outside the paired measurements.

## Controls

| Trial | Workload | Base median / p95 ms | New median / p95 ms | Wins |
| --- | --- | ---: | ---: | ---: |
| mixed | Cold, 4,096 with path calls | 83.421 / 93.978 | 27.070 / 30.760 | 8/8 |
| oneFile | Cold, four sites in one file among 4,096 | 83.522 / 112.294 | 18.748 / 20.838 | 4/4 |
| warm | Repeated sweep, 4,096 | 4.701 / 24.976 | 3.781 / 5.529 | 61/96 |
| wide | Repeated search, 256 hits in 256 files | 35.592 / 79.938 | 42.936 / 81.323 | 16/48 |
| impact | Repeated impact request, 32 indirect callers | 20.471 / 143.716 | 17.550 / 69.161 | 30/48 |

The mixed trial put `fileparts`, `mfilename` and `clear` in
every 128th file starting with the first. It skipped selected
callers. These files still require full analysis. All 44 cold
indexed pairs improved across the four workloads. The impact
control had a lower total median but its RPC median rose from
11.305 to 12.722 ms. We draw no conclusion about impact speed
from a single session pair.

### Repeat the controls in both launch orders

The first wide run was 20.6% slower. We increased the warmup
count from four to eight and ran four new pairs of sessions.
We also reversed the launch order for the warm sweep.

| Trial | Launched first | Base median ms | New median ms | Wins |
| --- | --- | ---: | ---: | ---: |
| wideA | Base | 38.498 | 30.789 | 58/96 |
| wideB | New | 27.202 | 28.508 | 44/96 |
| wideC | New | 24.241 | 27.858 | 21/96 |
| wideD | Base | 28.345 | 26.236 | 65/96 |
| warmB | New | 3.703 | 4.077 | 40/96 |

The second worker had the lower median in all four wide
repeats. Across those 384 rounds, the median changed from
27.794 to 27.697 ms. New won 188 rounds. Across both warm
sweeps the median changed from 3.921 to 3.914 ms with 101 wins
in 192 rounds. Repeated requests in a session share state.
These results show no consistent speed change for warm searches.

## Method and reproduction

We used Windows 11 Pro, an Intel Core Ultra 9 285H, Node 26.15.1,
Python 3.13.18 and MATLAB R2026b. Each sweep creates ten distinct
callers spread across one directory. Four additional files define
public targets with one, two, three and four callers. Files are
short. Numbers here describe these synthetic projects. Projects
with longer files, more folders or more dynamic code can differ.

`--fresh` starts one worker per variant and request. It disables
warmups and rotates launch order each round. A worker finishes
before the next one starts. The hit sequence 1, 2, 3, 4, 4, 3, 2,
1 balances both launch positions at each count over eight rounds.
The driver checks the expected owners, locations, order and
complete coverage outside the timer. It compares the full result
for each target across variants and rounds. The impact control
also checks the seed, runnable tests and call chains.

Use this revision of Serena and server `84eac63`
in sibling folders. Put baseline Serena `5935aa3f` and server
`7d7abc2` in the two base folders. Install dependencies in both
servers. Run the following commands in the updated Serena checkout
with its Python environment active. The live trial needs both
production bundles.

```powershell
$f = 'scripts/compare_matlab_references.py'
$c = '../base-serena'
$b = '../base-MATLAB-language-server'
$m = '../MATLAB-language-server'
$pair = @('--pair','base',$c,$b,'--pair','new','.',$m)
$back = @('--pair','new','.',$m,'--pair','base',$c,$b)
$matlab = 'C:\Program Files\MATLAB\R2026b'
npm.cmd --prefix $b run package
npm.cmd --prefix $m run package
python $f @pair --files 2048 --sweep --fresh --rounds 16 --output medium.csv
python $f @back --files 8192 --sweep --fresh --rounds 16 --output large.csv
python $f @pair --files 4096 --sweep --mixed --fresh --rounds 8 --output mixed.csv
python $f @back --files 4096 --callers 1 --sites 4 --spread --fresh --rounds 4 --output oneFile.csv
python $f @pair --files 4096 --sweep --warmups 8 --rounds 96 --output warm.csv
python $f @back --files 256 --callers 256 --rounds 48 --output wide.csv
python $f @pair --files 96 --callers 32 --sites 8 --impact --indirect --rounds 48 --output impact.csv
python $f @pair --files 2048 --sweep --fresh --matlab $matlab --rounds 4 --output live.csv
python $f @pair --files 256 --callers 256 --warmups 8 --rounds 96 --output wideA.csv
python $f @back --files 256 --callers 256 --warmups 8 --rounds 96 --output wideB.csv
python $f @back --files 256 --callers 256 --warmups 8 --rounds 96 --output wideC.csv
python $f @pair --files 256 --callers 256 --warmups 8 --rounds 96 --output wideD.csv
python $f @back --files 4096 --sweep --warmups 8 --rounds 96 --output warmB.csv
```

For the server's batch experiment, copy the baseline client to
`../batch`. Change `workspaceIndexSourceBatchSize` to 400 in its
MATLAB adapter. Use the baseline server for both clients.

```powershell
python $f --pair base $c $b --pair batch ../batch $b --files 1024 --sweep --fresh --matlab $matlab --after-index --rounds 4 --output batch.csv
```

The [1,440 individual measurements](../_static/matlab-cold-references.csv)
use the output stem as `trial`. Match variants by trial and round.
For sweeps, `callers` gives the hit count. For fixed workloads,
multiply callers by sites. A blank `warmups` means four. Blank
flags are off. A numeric `local_seeds` marks a test-impact trial.

- `start_ms` measures `ls.start()`.
- `barrier_ms` measures the optional workspace symbol query after
  startup. Zero means the driver made no such query.
- `total_ms` measures the first request in fresh mode. Other runs
  measure each request after warmups.
- `first_result_ms` runs from just before `ls.start()` until
  resolution returns. It includes source capture, the worker
  handshake and any symbol query. It excludes project generation,
  Python process creation, adapter construction and shutdown.

To reproduce pooled request medians and win counts from the CSV,
run the following Python code at the root of the updated client.

```python
import csv
from pathlib import Path
from statistics import median, quantiles

with Path("docs/_static/matlab-cold-references.csv").open() as stream:
    rows = list(csv.DictReader(stream))
for trial in dict.fromkeys(row["trial"] for row in rows):
    pairs = {}
    for row in rows:
        if row["trial"] == trial:
            pairs.setdefault(row["round"], {})[row["variant"]] = float(row["total_ms"])
    print(trial, sum(p["new"] < p["base"] for p in pairs.values()), "of", len(pairs))
    for variant in ("base", "new"):
        times = [p[variant] for p in pairs.values()]
        print(variant, median(times), quantiles(times, n=100, method="inclusive")[94])
```
