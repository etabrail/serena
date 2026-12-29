# First visits to new MATLAB functions

See [consecutive lookups](matlab_lookup_stream.md) for the single-worker timing study.

The [previous study](matlab_path_edits.md) measured 103.632 ms
for an edit followed by a definition and a reference search on a
new function name. This run measured **104.892 ms with the same
server and 17.858 ms with the update**. That is an 83.0% reduction
in the median. The updated server won all 48 pairs.

The paired comparison used server `dd14d76` and
[server `c6fb5b7`](https://github.com/etabrail/MATLAB-language-server/blob/c6fb5b7bdc9192cc08804e6c3afe215a4ac6edda/docs/first-lookups.md).
Both workers used the same Serena runtime from `1b317fae`.
The server study covers the MATLAB timings, each trial and
the cost of searching other folders. Both servers use protocol 56.

## Results

Timing cells give median / inclusive p95 in ms. We added both
request times within each row before computing statistics.
Saved time is the median of the differences within pairs.
A win means the new server took less time on that round.

| Workload | Baseline | Updated | Saved (ms) | Wins |
| --- | ---: | ---: | ---: | ---: |
| New name, two edits per name | 104.892 / 170.170 | 17.858 / 27.695 | 86.899 | 48/48 |
| Same name on the next edit | 8.711 / 12.949 | 8.440 / 13.197 | 0.535 | 34/48 |
| New name on every edit | 105.401 / 115.786 | 16.164 / 24.615 | 88.201 | 96/96 |
| New name in an unchanged caller | 92.631 / 109.587 | 14.288 / 21.565 | 78.856 | 96/96 |

The first request on a new name in the original workload fell
from 100.134 to 13.361 ms at the median. The second fell from
4.361 to 4.212 ms. Repeats had little room to improve. Their p95
rose by 0.248 ms. The unchanged caller shows that the gain also
applies when the client sends no edit.

| First visits in the original workload | Pairs | Baseline median (ms) | Updated median (ms) |
| --- | ---: | ---: | ---: |
| Launch baseline first | 24 | 106.621 | 19.093 |
| Launch update first | 24 | 100.774 | 16.351 |
| Ask for the definition first | 24 | 104.892 | 17.417 |
| Ask for references first | 24 | 104.811 | 18.089 |

The two launch rows and the two request rows group the same
48 pairs in different ways.

## Can the next request absorb the delay?

An early reply can leave a regular MATLAB response in progress.
The other worker can give it time to finish. We ran the 48 edits
of `path-stream` again with a single worker per launch. We ran
the baseline first. These runs are unpaired.

| Single worker | Median (ms) | p95 (ms) | Sum of timed intervals (ms) |
| --- | ---: | ---: | ---: |
| Baseline | 93.196 | 107.715 | 4540.010 |
| Updated | 17.085 | 58.335 | 1110.575 |

The gain persisted across consecutive names. The updated p95
was higher than the 24.615 ms in the paired stream. Use the
single-worker result when estimating delays during rapid edits.
The sum excludes the driver and the checks between requests.

## Trials and evidence

The [1,296 timings](../_static/matlab-first-lookups.csv) include
all 528 paired comparisons and 240 single-worker observations.
All paired results agreed. Each worker also checked the definition
file and start, the reference range, workspace scope and complete
coverage. A separate live test changed the length of two calls on
one line and followed the second call back to its definition.

| Trial | Question | First-visit medians in ms, control / trial |
| --- | --- | ---: |
| `pilot` | Can one baseline worker reproduce the delay? | 112.485 |
| `traceRun` | What happens with timers inside MATLAB? | 113.114 |
| `fulltrace` | What happens with timers in MATLAB and Node? | 114.084 |
| `cwd` | Can an exact current-folder match solve it alone? | 109.821 / 109.521 |
| `renameOnly` | Can a direct call edit avoid enough work? | 114.151 / 109.244 |
| `replyOnly` | Can earlier delivery alone remove most of the wait? | 98.430 / 41.766 |
| `combined` | Do both the edit and the reply help together? | 105.862 / 27.717 |
| `whichVBoth` | Does the current-folder shortcut help after both changes? | 30.673 / 21.289 |

All eight trials used 27 files with 24 first visits and 24 repeats
per worker. Only `whichVBoth` used the combined changes as its
control. We used the final runs for the headline comparison.

## Reproduce the comparison

Start in this Serena checkout with its Python environment active.
Enable Python assertions. Set `$old` and `$new` to the absolute
paths of the two server checkouts. Install dependencies in each.

```powershell
npm.cmd --prefix $old run package
npm.cmd --prefix $new run package
$matlab = 'C:\Program Files\MATLAB\R2026b'
$driver = 'scripts/compare_matlab_symbols.py'
$ab = @('--pair', 'base', '.', $old, '--pair', 'new', '.', $new)
$ba = @('--pair', 'new', '.', $new, '--pair', 'base', '.', $old)
$modes = @('path-cycle', 'path-stream', 'path-static')
foreach ($order in 'AB', 'BA') {
    $workers = if ($order -eq 'AB') { $ab } else { $ba }
    if ($order -eq 'BA') { [array]::Reverse($modes) }
    foreach ($mode in $modes) {
        $files = if ($mode -eq 'path-cycle') { 27 } else { 53 }
        $run = @('--files', $files, '--rounds', 48, '--edits', $mode)
        python $driver @workers --matlab $matlab @run --output "$mode-$order.csv"
    }
}
$stream = @('--files', 53, '--rounds', 48, '--edits', 'path-stream')
python $driver --pair base . $old --matlab $matlab @stream --output solobase.csv
python $driver --pair new . $new --matlab $matlab @stream --output solonew.csv
```

Each worker starts a local session and waits for the catalog.
We discarded four warmup rounds. The workers take turns going
first. Each block of four measured rounds starts with two
definition requests first, then two reference requests first.

- `path-cycle` changes the caller on every round. Odd rounds
  introduce a name. Even rounds use it again. We measured
  `gain2` through `gain25`.
- `path-stream` changes the caller and the name on each round.
  We measured `gain4` through `gain51`.
- `path-static` opens one caller with all 52 calls. Each round
  selects a different line in the same buffer.

The timer starts before the buffer change, or before the first
request for the unchanged caller. It stops after the second
response. We compared complete replies after timing. In the
combined CSV, `first_ms` and `follow_ms` correspond to `first`
and `follow` in the driver. Group the final rows as follows.

```python
import csv
from statistics import median, quantiles

with open("docs/_static/matlab-first-lookups.csv") as f:
    pairs = {}
    for r in csv.DictReader(f):
        if r["trial"] != "final":
            continue
        group = r["workload"], r["visit"]
        key = r["launch"], int(r["round"])
        pair = pairs.setdefault(group, {}).setdefault(key, {})
        pair[r["variant"]] = float(r["first_ms"]) + float(r["follow_ms"])

for group, rounds in pairs.items():
    print(group, len(rounds))
    for variant in ("base", "new"):
        values = [p[variant] for p in rounds.values()]
        print(variant, median(values), quantiles(values, n=20, method="inclusive")[-1])
    saved = [p["base"] - p["new"] for p in rounds.values()]
    print("saved", median(saved), "wins", sum(x > 0 for x in saved))
```

We used Windows 11, Intel Core Ultra 9 285H, MATLAB R2026b,
Node 26.15.1 and Python 3.13.18. Other builds and tests overlapped
some runs. These results apply to generated projects on one
machine. They exclude startup and indexing.

## Verification

All four selected live navigation tests passed. Outside the live
module, 1,044 MATLAB tests passed. Two safe-delete cases skipped
because those refusals cannot carry collisions. Ruff and both type
checks passed. The commands below use the updated server.

```powershell
$env:MATLAB_PATH = $matlab
$env:SERENA_TEST_MATLAB_SERVER_SCRIPT = Join-Path $new 'out/index.js'
uv run poe lint
uv run poe type-check
uv run python -m pytest -q -rs test/solidlsp/matlab --ignore=test/solidlsp/matlab/test_matlab_basic.py
uv run poe test -m matlab -k "matlab_first_lookups or matlab_path_across_edits or matlab_nested_capture or matlab_extract_and_inline_local"
```
