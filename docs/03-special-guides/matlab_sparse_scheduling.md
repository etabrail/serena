# CPU placement and sparse MATLAB references on Windows

The [22.4% slowdown](matlab_sibling_lookups.md#indexed-controls-and-limits)
did not recur with matched CPU placement. Across four combinations of
client and server CPUs, the change in median latency ranged from
**−0.9% to +1.1%**. Switching CPU classes reproduced a larger gap with
identical code. The original runs lack CPU traces, so their exact cause
remains uncertain.

The sparse path still repeated work for each file. Looking up exact
names under a checked parent cut median repeat latency by **15.8% on
CPU 0**, **23.7% on CPU 4** and **16.1% without affinity** against the
revision that showed the slowdown. Only the benchmark sets CPU affinity.

## Repeat searches

Each search finds 16 callers among 2,048 functions in one untrusted
workspace. Each caller has one site. The first caller is 128 and the
last is 2,048, at intervals of 128. The target adds a seventeenth file
to the response. The indexed Node provider uses a fixed MATLAB path map.

The [trial data](../_static/matlab-sparse-trials.csv) compare the
original client (`base`, `6b551d78`), the sibling scan (`study`,
`1ed73bba`) and the exact lookup (`new`, this revision). Cells show
median / inclusive p95 in ms. A win means a lower total than `study`
in the same round. Fixed runs rotate three clients through all launch
and request positions. The ordinary runs use two clients.

| Trial | Python / Node CPU | Base | Study | New | Wins |
| --- | --- | ---: | ---: | ---: | ---: |
| `verify01` | 0 / 1 | 4.059 / 6.817 | 4.103 / 6.944 | 3.453 / 5.671 | 249/270 |
| `verify41` | 4 / 1 | 7.638 / 11.014 | 7.594 / 11.950 | 5.791 / 8.867 | 256/270 |
| `ordinary` | Free / free | — | 4.575 / 8.517 | 3.838 / 5.925 | 198/240 |

The new client beat both earlier medians in each of the six fixed
launches. Against `study`, the median paired client savings were
0.656 and 1.813 ms on CPUs 0 and 4. The paired RPC changes were
−0.015 and +0.024 ms. Client time fell in 538 of 540 fixed rounds.

**First search.** The first request still pays for a listing. On CPU 0,
median client times for `base`, `study` and `new` were 3.704, 4.753
and 4.660 ms. On CPU 4 they were 6.166, 7.015 and 6.581 ms. These are
three samples per cell from round −3. The new client lost all three
first client comparisons against `base` on CPU 0. The repeat gains
do not establish a first-search gain.

## What caused the gap?

The [original samples](../_static/matlab-sibling-validation.csv) for
`sixteen` show a shift from 6.081 to 7.443 ms across 240 rounds.
Two launches account for most of the gap. Client medians rose from
3.163 to 4.881 ms in B and from 3.024 to 5.316 ms in D. In A and C
they changed by less than 0.060 ms. Across all rounds, the median
paired total change was +0.704 ms. The median paired RPC change
was −0.005 ms. Subtracting pooled medians gives a different statistic.

### Separate the processes

The [controls](../_static/matlab-sparse-controls.csv) use a Core Ultra 9
285H on Windows 11 Pro. Windows `GetSystemCpuSetInformation` reported
efficiency class 1 for logical CPUs 0, 1 and 10–13 and class 0 for
2–9 and 14–15. All 16 logical CPUs had distinct core indices in one
processor group. Class 1 had the shorter client times on this host.

`peer` runs the same client as `base`. Each CPU pair below gives
the assignment for `base` then its competitor. Each delta is the
median of competitor minus baseline in the same round, in ms.

| Trial | Competitor | Python | Node | Rounds | Total Δ | Client Δ | RPC Δ |
| --- | --- | --- | --- | ---: | ---: | ---: | ---: |
| `same` A+B | peer | 0 / 0 | 1 / 1 | 160 | +0.202 | +0.025 | +0.135 |
| `python` A | peer | 0 / 4 | 1 / 1 | 80 | +1.688 | +1.610 | 0.000 |
| `python` B | peer | 4 / 0 | 1 / 1 | 80 | −1.831 | −1.726 | −0.161 |
| `node` A | peer | 0 / 0 | 1 / 5 | 80 | +0.767 | +0.015 | +0.742 |
| `node` B | peer | 0 / 0 | 5 / 1 | 80 | −0.654 | +0.015 | −0.619 |
| `swap` A+B | study | 0 / 4 | 1 / 1 | 160 | +1.772 | +1.693 | +0.065 |
| `swap` C+D | study | 4 / 0 | 1 / 1 | 160 | −1.610 | −1.638 | −0.122 |

Moving Python reversed the client gap. Moving Node reversed the RPC
gap. The crossover with different revisions gave `study` 13/160 wins
on CPU 4 and 147/160 on CPU 0. Even identical code on matched CPUs
showed some variation. Affinity leaves system load and clock speed
uncontrolled.

### Match both processes across revisions

Each fixed cell pools two opposite launch orders of 100 rounds each.
The unbound cell pools eight launches of 60 rounds. Times are in ms.

| Trial | Python / Node | Base median | Study median | Change | Paired client Δ | Study wins |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| `cpu01` | 0 / 1 | 4.612 | 4.637 | +0.5% | +0.015 | 95/200 |
| `cpu41` | 4 / 1 | 6.058 | 6.127 | +1.1% | +0.003 | 93/200 |
| `cpu05` | 0 / 5 | 3.799 | 3.766 | −0.9% | +0.045 | 98/200 |
| `cpu45` | 4 / 5 | 6.339 | 6.361 | +0.3% | +0.009 | 90/200 |
| `unbound` | Free / free | 5.401 | 5.500 | +1.8% | +0.054 | 221/480 |

For `unbound`, group each round by the Python thread's CPU class
at the reply. This samples placement just before decoding. The class
changed between reply and completion for 132 of the 960 requests.
Keep these observations separate from the controlled swaps.

| Base / study class | Rounds | Base median | Study median | Change | Paired client Δ |
| --- | ---: | ---: | ---: | ---: | ---: |
| 1 / 1 | 338 | 5.197 | 5.260 | +1.2% | +0.031 |
| 0 / 0 | 29 | 7.456 | 7.769 | +4.2% | +0.120 |
| 1 / 0 | 61 | 5.690 | 7.178 | +26.1% | +1.427 |
| 0 / 1 | 52 | 7.294 | 6.097 | −16.4% | −1.201 |

## Which work can the client avoid?

The [sibling resolver](../../src/solidlsp/language_servers/matlab_sources.py)
checks the parent under the current workspace policy. It scans at most
32 entries per requested name. If a majority remain unresolved and
at most 128 names remain, it looks up those names with Windows
`FindFirstFileW`. The existing hint lets the next similar group skip
the listing and look up each name directly. Each request checks the
parent again.

Only literal ASCII MATLAB identifiers with a lowercase `.m` suffix
qualify for the direct lookup. The returned name must match exactly.
The resolver closes each search handle immediately. It leaves missing
entries, reparse points, directories and alternate spellings to full
workspace resolution. The exact lookup shares only Windows function
bindings across projects. The per-project hint stores names, a parent and a
count. Ignore checks and source binding still run in response order.

### Candidate trials

We tested three policies on Python CPU 0 and Node CPU 1. Each row
gives the median paired client change in ms against `study`. The
`sparse` and `near` trials use 16 scattered and 16 adjacent callers
among 2,048 functions. Each has 112 rounds. The 120 `middle` rounds
spread 16 callers among 384 functions.

| Policy | Sparse | Near | Middle | Decision |
| --- | ---: | ---: | ---: | --- |
| `direct` skips the scan for groups of up to 32 names | −0.739 | +0.461 | — | Reject. It lost all 112 nearby client comparisons. |
| `short` scans four entries per name before using exact lookups | −0.722 | +0.012 | +0.102 | Reject. It won only 24/120 client comparisons in the middle case. |
| `exact` keeps the scan budget and uses exact lookups for sparse groups | −0.706 | +0.006 | −0.006 | Keep. It won all 112 sparse client comparisons. |

The first request in each of the two launches had median client times of
4.477 ms for `study`, 3.092 for `direct`, 3.419 for `short` and
3.812 for `exact`. The pilots bound the Windows functions per group.
The `local` trials reused the bindings per resolver. The final `new`
runs reused them per process. In `local01`, `local41` and `localFree`,
the respective total medians fell 17.2%, 22.0% and 19.6% against
`study`. Compare policies within a trial because CPU speed and load
vary between launches.

### Check adjacent callers and different queries

In `alternate`, two workers swapped request order and target each round.
Each layout therefore kept the same order within a launch. For adjacent
callers the paired total change was −0.517 ms in A and +0.661 ms in B.
The pooled median rose 3.6%. The two-worker `wide` median rose 2.8%
with 60/120 wins. Both results warrant an order control.

In `balanced` each client visited each layout 12 times per request
position per launch. In `stream` it visited each of 16 targets once
per position per launch. We used three workers and three launch orders.
The trusted control used two workers in both launch orders. The table
gives median / inclusive p95 in ms on Python CPU 0 and Node CPU 1.

| Trial | Workload | Study | New | Wins |
| --- | --- | ---: | ---: | ---: |
| `balanced` | 16 scattered | 4.586 / 6.716 | 3.822 / 6.173 | 99/108 |
| `balanced` | 16 adjacent | 4.208 / 7.004 | 4.231 / 6.355 | 50/108 |
| `stream` | 96 of 96 | 6.806 / 9.806 | 6.787 / 10.326 | 79/144 |
| `trusted` | 12 of 2,048 scattered | 3.371 / 5.008 | 3.101 / 4.335 | 95/160 |

The adjacent median rose 0.6%. The 96-caller p95 rose 0.520 ms.
Against `base`, the 96-caller median fell from 14.226 to 6.787 ms
with 144/144 wins. The data support a gain for scattered queries.
They show no consistent additional gain for dense ones.

### Next candidates

1. Measure first searches across more new processes and directory
   orders. Count entries visited before the first few hits. Test an
   early stop against both the 384-file and 2,048-file cases.
2. Alternate large packages and count repeated scans when one sparse
   directory displaces another. Measure retained memory before adding
   a second hint.
3. Check a live MATLAB project on a second Windows host. Keep the
   placement controls and measure the 96-caller tail across launches
   before changing the dense path.

## Reproduce the experiments

Use Python 3.13.18, Node 26.15.1 and a local Windows drive. Install the
Serena development extra and the server dependencies. Put the three
Serena revisions in sibling directories `baseline`, `study` and
`client`. Use the same [server revision](https://github.com/etabrail/MATLAB-language-server/tree/daf54b2ed097487d054e5de2882405c4a71ed76d)
in `server`. Run the [driver](../../scripts/compare_matlab_references.py)
from their parent with the client's Python environment.

```powershell
$driver = 'client/scripts/compare_matlab_references.py'
$b = @('--pair','base','baseline','server')
$s = @('--pair','study','study','server')
$n = @('--pair','new','client','server')
$p = @('--pair','peer','baseline','server')
$args16 = @('--files',2048,'--callers',16,'--untrusted','--spread','--include-warmups','--trace-cpu')
python $driver @b @s @args16 --rounds 100 --client-cpu 0 --server-cpu 1 --output cpu01A.csv
python $driver @b @p @args16 --rounds 80 --client-cpu 0 --client-cpu 4 --server-cpu 1 --output pythonA.csv
python $driver @b @s @n @args16 --rounds 90 --client-cpu 0 --server-cpu 1 --output verify01A.csv
python $driver @n @s @args16 --rounds 60 --output ordinaryA.csv
```

Use one invocation per trial and launch in the CSVs. Follow
`launch_order`. Use the last positive round for `--rounds`. Set
`--files` and `--callers` from the row. Omit `--untrusted` for
trusted projects. Omit `--spread` for adjacent-only searches. For
`alternate` and `balanced`, keep `--spread` and add
`--alternate-layouts`. For `wide` and `stream`, replace `--spread`
with `--stream 16`. The corresponding `local` runs use the same
arguments. The CSVs add trial, launch and launch order to the driver
output. Empty CPU assignments leave the scheduler in control.

Choose logical CPU numbers for the local host. Supply each affinity
option once for all workers or once per pair in launch order. After
startup the driver sets and reads back the Python interpreter and
Node process affinities. The Windows trace samples the calling
Python thread before timing, after RPC and after timing. It checks
all three samples against the requested CPU. The trace cannot see
moves between samples. The Node column records its affinity.

The timer covers `resolve_references` after target binding. RPC
includes transport, JSON and wakeup. Client time is the remainder
and includes the reply probe. Each worker checks target, owners,
site order, coordinates and coverage outside the timer. The driver
compares full results within each launch. All 12,616 measured and
672 warmup requests agreed with their peers across 70 launches.

Keep positive rounds for repeat statistics. Pair by trial, launch and
round. Filter by `spread` first when layouts alternate. Pool individual
latencies for medians and inclusive p95. Compute deltas within rounds
before taking their median. Requests share state within a launch.
Use the launch results to check whether a difference repeats.

```python
import csv
from statistics import median, quantiles

with open("docs/_static/matlab-sparse-trials.csv", newline="") as f:
    rows = [r for r in csv.DictReader(f) if r["trial"] == "verify01" and int(r["round"]) > 0]

def timings(variant, metric):
    return {(r["launch"], r["round"]): float(r[metric]) for r in rows if r["variant"] == variant}

for metric in ("total_ms", "client_ms", "rpc_ms"):
    before, after = (timings(v, metric) for v in ("study", "new"))
    assert before.keys() == after.keys()
    for values in (before.values(), after.values()):
        print(metric, median(values), quantiles(values, n=100, method="inclusive")[94])
    delta = [after[k] - before[k] for k in before]
    print(median(delta), sum(d < 0 for d in delta), len(delta))
```

The adapter, request, external target, navigation, coverage, revision
and impact checks passed 406 tests. Two safe-delete cases did not
apply. Two live MATLAB R2026b reference tests also passed. All
performance measurements here use the indexed provider.
