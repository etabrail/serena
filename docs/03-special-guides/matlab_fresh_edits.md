# Fresh edits in an open MATLAB buffer

A new name for a nested function, its call and a new number took
**3.392 ms** from the edit to the first matching result at the median.
The baseline took 27.173 ms. The updated server finished first in all
100 pairs at 4,096 files. This measures workspace symbol latency after
an edit. It excludes the initial open and the first addition of the
nested function.

See [structural edits in an open buffer](matlab_structural_edits.md) for insertions and removals.

The [previous study](matlab_file_visits.md) found little change when
the file stayed open. The [server experiments](https://github.com/etabrail/MATLAB-language-server/blob/893bc053d096f04fdbaa562e6c2de803f44604b1/docs/fresh-edits.md)
tested smaller replies, fixed token widths, column adjustments and
sharing unchanged identifiers. The final server can update an indexed
function after a consistent nested rename or a decimal digit change.
MATLAB still handles changes to the statement count.

## First result after the change

We held Serena at `8c96822c` and compared server `e8ba032` with
`893bc05`. Each timing cell gives the median and inclusive p95 in ms.
A win means the new server took less time in the same round. The last
column gives the median of the paired savings in ms.

| Change | Files / packages | Baseline | New | Wins | Saved |
| --- | ---: | ---: | ---: | ---: | ---: |
| Name and number | 4,096 / 4,096 | 27.173 / 58.750 | 3.392 / 5.064 | 100/100 | 23.078 |
| Name and number | 256 / 32 | 25.792 / 68.329 | 2.211 / 3.959 | 96/96 | 22.695 |
| Name only | 64 / 8 | 27.144 / 65.297 | 2.623 / 4.780 | 64/64 | 23.322 |
| Number only | 64 / 8 | 31.008 / 72.437 | 1.511 / 2.248 | 64/64 | 29.202 |
| Name and number with 500 extra assignments | 32 / 8 | 348.870 / 676.147 | 3.557 / 8.618 | 32/32 | 345.676 |
| Also insert or remove a statement | 64 / 8 | 20.948 / 36.921 | 19.253 / 30.834 | 38/64 | 0.751 |

The first two medians fell 87.5% and 91.4%. The effect persisted
when we reversed the launch order. The structural edit showed a
different result in each order. Both builds parsed that change with
MATLAB. We draw no speed conclusion for structural edits.

| Trial | Baseline launched first, baseline / new | New launched first, baseline / new |
| --- | ---: | ---: |
| `fresh` | 27.294 / 3.699 | 26.439 / 2.932 |
| `repeat` | 28.459 / 2.362 | 23.660 / 2.107 |
| `rename` | 27.144 / 3.547 | 28.912 / 1.926 |
| `literal` | 31.008 / 1.442 | 38.459 / 1.552 |
| `large` | 308.879 / 3.001 | 427.709 / 4.754 |
| `structure` | 20.992 / 18.278 | 20.915 / 21.143 |

## What happened to the next query?

The second query targets an unchanged neighbor. Its median rose in
three workloads. The largest increase was 0.454 ms for name changes.
The last column gives the median time for both requests in ms. We
added the two intervals within each round before taking the median.

| Trial | Baseline median / p95 | New median / p95 | Wins | Both requests, baseline / new |
| --- | ---: | ---: | ---: | ---: |
| `fresh` | 2.452 / 3.554 | 2.209 / 3.336 | 67/100 | 30.405 / 5.706 |
| `repeat` | 1.242 / 1.937 | 1.531 / 3.638 | 32/96 | 27.250 / 3.879 |
| `rename` | 1.590 / 3.288 | 2.044 / 5.234 | 20/64 | 29.927 / 4.955 |
| `literal` | 1.200 / 1.930 | 1.016 / 1.602 | 50/64 | 32.283 / 2.479 |
| `large` | 1.740 / 3.802 | 1.647 / 4.056 | 17/32 | 350.696 / 5.371 |
| `structure` | 1.449 / 2.614 | 1.548 / 2.113 | 29/64 | 22.486 / 20.911 |

## Method and raw data

The [CSV](../_static/matlab-fresh-edits.csv) contains 1,404 worker
rows from 684 rounds across 20 trials. Pair rows by `trial` and
`round`. Read `position` for the order of requests. We rotated the
first worker each round and discarded four warmups per worker.
Suffix `AB` means the baseline launched first. `BA` reverses that
order. Each worker had its own Node and MATLAB sessions. All workers
in a trial used the same generated tree.

The driver waited for the full index. It opened `calc0.m` at
version 1 and queried it. It sent a full `didChange` for each
successive version. The first measured version was 6. The
`change_to_result` timer starts before the notification and ends
when the exact workspace query returns. `warm` records the next
query. The driver checks the open version, coverage, names and
matching result representations outside the timers. The final
comparisons also check that the selection spans the submitted name.

- `fresh` and `repeat` use `stepN` for the nested declaration and
  call. They set the added value to N. N is the version.
- `rename` alternates `fN` and `advanceStateN` with a constant value.
  `literal` keeps `advanceState` and changes the value.
- `large` adds 500 unchanged assignments to the `fresh` workload.
  `structure` alternates inserting and removing `y = abs(y);`.
- `repro` ran the baseline alone. The remaining pilots were `leanAB`,
  `leanBA`, `fixedAB`, `width`, `many`, `copy` and `small`. See the
  server experiments for the temporary builds. Only the six workloads
  above enter the final comparisons.

We used Windows 11 Pro, an Intel Core Ultra 9 285H, Node 26.15.1,
Python 3.13.18 and MATLAB R2026b. Other jobs ran during parts of the
study. Each launch order used one pair of persistent sessions.
The samples describe serial requests on this host. They give no
estimate of how often real edits qualify or how long diagnostics,
remote requests or concurrent queries take.

## Reproduce the final comparisons

Use a Serena Python environment with assertions enabled. Run from the
updated Serena checkout. Set `$base` and `$new` to the two server
checkouts with dependencies installed. Keep each bundle with its own
MATLAB folder. Each command writes a separate CSV.

```powershell
npm.cmd --prefix $base run package
npm.cmd --prefix $new run package
$compare = 'scripts/compare_matlab_symbols.py'
$matlab = 'C:\Program Files\MATLAB\R2026b'
$ab = @('--pair', 'base', '.', $base, '--pair', 'new', '.', $new)
$ba = @('--pair', 'new', '.', $new, '--pair', 'base', '.', $base)
foreach ($order in 'AB', 'BA') {
    $pair = if ($order -eq 'AB') { $ab } else { $ba }
    python $compare @pair --matlab $matlab --edits fresh --files 4096 --folders 4096 --rounds 50 --output "fresh$order.csv"
    python $compare @pair --matlab $matlab --edits fresh --files 256 --folders 32 --rounds 48 --output "repeat$order.csv"
    foreach ($mode in 'rename', 'literal', 'structure') {
        python $compare @pair --matlab $matlab --edits $mode --files 64 --folders 8 --rounds 32 --output "$mode$order.csv"
    }
    python $compare @pair --matlab $matlab --edits fresh-large --files 32 --folders 8 --rounds 16 --output "large$order.csv"
}
```

## Checks

Ruff and the type checks passed. The MATLAB adapter and contract
selection passed 1,018 tests. Two cases skipped because safe delete
refusals cannot carry collisions. Six selected live tests passed.
The server bundle resolved `bundleProbe.m` with protocol 56.
