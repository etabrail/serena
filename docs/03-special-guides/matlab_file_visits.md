# MATLAB file visits and watched changes

Opening an indexed file, checking its symbols, closing it and checking
again took **7.441 ms** at the median, down from 98.119 ms. Adding a
fresh nested function and discarding it on close took **78.279 ms**,
down from 118.799 ms. Each cycle improved in all 80 pairs at 4,096
files. An edit in a buffer that stayed open showed no consistent gain.

See [fresh edits in an open buffer](matlab_fresh_edits.md) for the follow-up measurements.
See [discarding an unsaved edit](matlab_discard.md) for measurements of disk reuse and catalog updates.
See [watched edits and formatting](matlab_watched_edits.md) for edits to existing declarations.

The [server study](https://github.com/etabrail/MATLAB-language-server/blob/e8ba032235e44f73abac331639a68e228bd95732/docs/file-visits.md)
describes the two hypotheses and the four-build pilot. Reuse alone
saved most of the unchanged visit. It left the edited cycle near
95 ms in the pilot. The final server also accepts an early reply
from local Windows MATLAB when the disk text requires a new parse.

## Paired results

We used the same Serena runtime (`fd567545`) with server `1d70cb8`
and server `e8ba032`. Each cell gives the median and inclusive p95
in milliseconds. A win means the final server finished sooner in
the same round. We calculated cycle times within each round before
taking percentiles.

| Operation | Baseline | Final | Wins |
| --- | ---: | ---: | ---: |
| Open and query | 25.823 / 33.673 | 4.474 / 6.259 | 80/80 |
| Close and query | 72.664 / 79.765 | 2.915 / 4.101 | 80/80 |
| **Unchanged cycle** | **98.119 / 111.233** | **7.441 / 10.254** | **80/80** |
| Open, edit and query | 69.328 / 84.914 | 41.479 / 57.874 | 75/80 |
| Discard and query | 48.527 / 142.114 | 35.599 / 48.052 | 72/80 |
| **Edited cycle** | **118.799 / 200.970** | **78.279 / 96.566** | **80/80** |

The unchanged cycle fell 92.4%. The median paired saving was
90.386 ms. The edited cycle fell 34.1% with a median paired saving
of 39.275 ms. The table below separates the two launch orders.
Values are cycle medians in ms.

| First worker | Unchanged baseline | Unchanged final | Edited baseline | Edited final |
| --- | ---: | ---: | ---: | ---: |
| Baseline | 98.025 | 7.112 | 104.481 | 69.967 |
| Final | 99.045 | 7.766 | 124.775 | 84.130 |

### What happens after an external write?

Each round changes a function on disk and sends a watched-file
notification. The driver then rewrites the same code with CRLF
line endings and sends a second notification. The timer runs from
each notification through the first workspace result. It excludes
the write. We ran small functions in 256 files across 32 packages.
We also added 500 assignment lines per changed function in a separate
64-file workspace with eight packages.

| Disk event | Baseline | Final | Wins |
| --- | ---: | ---: | ---: |
| New nested name | 93.889 / 108.828 | 20.331 / 32.057 | 64/64 |
| Convert to CRLF | 92.979 / 107.727 | 2.061 / 3.824 | 64/64 |
| New nested name with 500 assignments | 394.078 / 432.971 | 245.305 / 385.958 | 30/32 |
| Convert that file to CRLF | 387.725 / 443.335 | 2.708 / 4.987 | 32/32 |

The median for changed code fell 78.3% in the small functions and
37.8% with 500 extra assignments. The first change requires MATLAB
to parse fresh text. Normalization removes the difference in line
endings. This lets the server reuse the parse for the second change. The driver checks the new nested name in both
responses and requires distinct disk revisions.

### Control with an open buffer

We used the [fresh declaration workload](matlab_live_edits.md) at
256 files and 32 packages. The first query after a new edit took
20.147 / 23.397 ms before and 20.107 / 26.549 ms after. The final
build won 29/64 pairs. The median paired difference was 0.276 ms slower. The
neighbor query took 1.923 / 2.703 ms before and 1.881 / 2.497 ms
after, with 34/64 wins. A small change in pooled medians gives
little evidence of a gain here. Each edit changed the parser input.
Both servers already used the local early reply for open edits.

## Method and data

The [CSV](../_static/matlab-file-visits.csv) contains 732 worker rows and
2,288 timed intervals. Pair by `trial` and `round`. The `position`
column records execution order. Blank cells indicate other workloads.
We discarded four warmups per worker and rotated the first worker
each round. Each worker kept its Node and MATLAB processes and a
separate data directory. All workers in a trial shared the same
generated tree and waited for the full index before timing.

- `pilot` ran the baseline alone on 16 packages for 12 rounds.
- `factor` launched `base`, `pipe`, `reuse` and `new` on 32 packages
  for 20 rounds. The server study defines the temporary variants.
- `largeAB` and `largeBA` compared `base` and `new` at 4,096 packages.
  The final comparisons use `base` and `final`. AB launches the
  baseline first. BA reverses that order.
- `visit` uses two successive files per round. Sum `open` and
  `close` for the first cycle. Sum `edit` and `discard` for the second.
  Each includes Serena buffer operations and two depth-one queries. The
  driver checks the open version, the changed symbols and the disk
  result after close.
- `disk` and `long` record `changed` and `crlf`. The long trial used a
  temporary generator. The included `disk-large` mode produces the
  same text. `fresh` records `change_to_result` and `warm`.

The driver checks coverage, names and result representations outside
the timers. These runs used Windows 11 Pro, an Intel Core Ultra 9
285H, Node 26.15.1, Python 3.13.18 and MATLAB R2026b. Other tests
ran on the host during parts of the study. Each final workload used
two pairs of persistent sessions. The results describe serial queries
on this machine. Startup, concurrent throughput and remote MATLAB
performance remain unmeasured here.

## Reproduce

Use a Serena environment with Python assertions enabled. Set `$base`
and `$new` to the two server checkouts with dependencies installed.
Run from the updated Serena checkout. Keep each bundle with its own
MATLAB folder.

```powershell
npm.cmd --prefix $base run package
npm.cmd --prefix $new run package
$compare = 'scripts/compare_matlab_symbols.py'
$matlab = 'C:\Program Files\MATLAB\R2026b'
$ab = @('--pair', 'base', '.', $base, '--pair', 'final', '.', $new)
$ba = @('--pair', 'final', '.', $new, '--pair', 'base', '.', $base)
foreach ($order in 'AB', 'BA') {
    $pair = if ($order -eq 'AB') { $ab } else { $ba }
    python $compare @pair --matlab $matlab --edits visit --files 4096 --folders 4096 --rounds 40 --output "visit$order.csv"
    python $compare @pair --matlab $matlab --edits disk --files 256 --folders 32 --rounds 32 --output "disk$order.csv"
    python $compare @pair --matlab $matlab --edits disk-large --files 64 --folders 8 --rounds 16 --output "long$order.csv"
    python $compare @pair --matlab $matlab --edits fresh --files 256 --folders 32 --rounds 32 --output "fresh$order.csv"
}
```

## Checks

Ruff and the type checks passed. The adapter, request and contract
selection passed 1,018 tests. Two cases skipped because safe delete
refusals cannot carry collisions. Six selected live tests passed.
They covered document symbols, workspace queries, live references
and packaged code. The bundle probe resolved `bundleProbe.m` with
protocol 56. A separate run exercised `disk-large` on eight files.
