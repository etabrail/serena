# MATLAB symbol queries after discarding a buffer

At 4,096 files the median time to open a function, add a nested
function, query it, discard the edit and query again fell from
**71.821 to 29.496 ms**. The updated server finished sooner in all
80 pairs. Across all four edited workloads it won 272 of 272 pairs.
An unchanged visit at 4,096 files took 6.913 ms, up from 6.880.

The [previous study](matlab_file_visits.md) still needed a MATLAB
parse to restore the disk version. This comparison uses the same
Serena runtime (`b2049af3`) in each worker. It compares server
`f926567` with [`552d623`](https://github.com/etabrail/MATLAB-language-server/blob/552d623642ee6bb7715dc93f125827c26111a428/docs/discard.md).
The server report covers disk reuse, the three catalog designs and
their costs. The final server retained about 620 KiB more Node heap
per open edited file with 500 extra assignments in the replay test.

## Edited visits

Timing cells show median / inclusive p95 in milliseconds. The visit
time is the sum of the two intervals in the same round. A win means
the new worker finished that visit sooner. Saved time is the median
of the paired differences. The percentage compares pooled medians.

| Trial | Baseline | New | Wins | Saved (ms) | Reduction |
| --- | ---: | ---: | ---: | ---: | ---: |
| Wide, 4,096 files | 71.821 / 93.352 | 29.496 / 36.755 | 80/80 | 41.631 | 58.9% |
| Small, 64 files | 48.509 / 79.329 | 22.524 / 44.293 | 80/80 | 18.996 | 53.6% |
| Body, 64 files | 22.307 / 48.187 | 4.183 / 5.937 | 80/80 | 18.206 | 81.2% |
| Large, 16 files | 525.908 / 791.061 | 231.742 / 379.437 | 32/32 | 264.761 | 55.9% |

### Where the time changed

| Trial | Edit and query, base | Edit and query, new | Discard and query, base | Discard and query, new |
| --- | ---: | ---: | ---: | ---: |
| Wide | 38.406 / 61.764 | 26.091 / 33.117 | 31.122 / 39.898 | 3.144 / 4.491 |
| Small | 22.880 / 53.097 | 20.465 / 40.080 | 19.461 / 47.260 | 1.974 / 3.946 |
| Body | 2.582 / 3.686 | 2.617 / 3.948 | 19.518 / 45.062 | 1.532 / 2.691 |
| Large | 231.113 / 435.819 | 229.259 / 375.542 | 287.920 / 391.493 | 2.278 / 4.375 |

The wide trial gained time on both steps. The new server handled
the first step faster in 75 of 80 pairs. The large trial still
needed MATLAB for a new declaration. Its first step won 16 of 32
pairs. The 99.2% reduction on discard accounts for most of the
gain there. The body trial kept the original declarations, so it
isolates reuse on close from the change in catalog size.

### Launch order and unchanged visits

The first two timing columns give edited visit medians by launch
order. The last two give pooled median / p95 for an unchanged visit.

| Trial | AB base / new | BA base / new | Unchanged base | Unchanged new |
| --- | ---: | ---: | ---: | ---: |
| Wide | 62.394 / 27.188 | 78.591 / 30.716 | 6.880 / 8.282 | 6.913 / 8.515 |
| Small | 55.588 / 30.837 | 39.028 / 20.744 | 4.363 / 6.609 | 4.440 / 8.532 |
| Body | 19.619 / 4.048 | 25.005 / 4.262 | 4.332 / 5.052 | 4.301 / 5.342 |
| Large | 592.458 / 278.486 | 478.540 / 222.374 | 5.195 / 9.742 | 5.491 / 9.950 |

The new server won 120 of 272 unchanged visits. The largest
median increase was 0.296 ms in large functions. Its direction
reversed with launch order. The small trial's unchanged p95 rose
by 1.923 ms. The results support the improvement for edited visits.
They do not show an improvement for unchanged visits.

## Workloads and checks

The driver creates a new tree per trial. Each worker starts its own
Node and MATLAB sessions. It requests the full catalog before timing.
AB launches the baseline first. BA launches the candidate first.
Each worker sees the same files and edits. The first request rotates
every round. We drop four warmup rounds per launch. The first visit
in each round opens and closes an unchanged file. The second visit
edits the next file before the first query. Timers include the buffer
operations and the first exact workspace result at depth one.
They exclude startup, initial indexing and fixture creation.

- `small` and `wide` add a nested function and call it. The nested
  name and the integer in its body change each round. Each wide
  package has one function.
- `body` changes one integer. The number of declarations stays fixed.
- `large` keeps 500 extra assignments in both versions. Sixteen files
  span eight packages. The driver revisits files during the run.

Outside the timers the driver checks complete coverage, one matched
root, the submitted open version, disk evidence after close and
the exact qualified names. It compares the full result representations
across workers. A nested function must appear in the edited result
and disappear on close.

The [visit CSV](../_static/matlab-discard.csv) contains 676 worker rows.
Use `stage == "final"` for the paired results. Group by `trial` and
`round`. The `position` column gives request order. `open` and `close`
cover the unchanged visit. `edit` includes opening the second file.
`discard` includes the query that reads its disk symbols. All intervals
are in milliseconds. The other rows cover the initial baseline and
the disk and map pilots in the server study.

## Control with a prepared parse

The [lookup CSV](../_static/matlab-discard-lookups.csv) contains
672 worker rows. The fixture server commits a parse in a different
package each round. It keeps the number of declarations constant.
The first exact query and the next-file query exclude commit time.
The RPC columns cover the exchange with the Node harness. This
control excludes MATLAB and uses 4,096 nested packages.

In the 96-round pilot the first query took 2.539 ms at the median
on the baseline, 2.731 with a new ID map and 2.107 with a binary
search for each requested ID. The server probe exposed the cost of
those searches when a query returned all records. The final build
also uses the previous result position for consecutive matches.

| First query | Baseline median | New median | New wins |
| --- | ---: | ---: | ---: |
| AB | 2.900 | 2.226 | 81/96 |
| BA | 1.896 | 2.437 | 26/96 |
| Both | 2.374 | 2.337 | 107/192 |

The first query changed direction with launch order. The next-file
query did too. Its pooled median changed from 2.031 to 1.974 ms.
We found no consistent gain in this control.

## Reproduce

Use this Serena checkout and Python with assertions enabled. Set
`$base` and `$new` to separate server checkouts with dependencies
installed. Keep each bundle with its own MATLAB directory. Run the
commands from the Serena root. Each command writes one trial CSV.

```powershell
npm.cmd --prefix $base run package
npm.cmd --prefix $new run package
$compare = 'scripts/compare_matlab_symbols.py'
$matlab = 'C:\Program Files\MATLAB\R2026b'
$ab = @('--pair', 'base', '.', $base, '--pair', 'new', '.', $new)
$ba = @('--pair', 'new', '.', $new, '--pair', 'base', '.', $base)
$trials = @(
    @('small', 'visit', 64, 8, 40),
    @('wide', 'visit', 4096, 4096, 40),
    @('body', 'visit-body', 64, 8, 40),
    @('large', 'visit-large', 16, 8, 16)
)
foreach ($order in 'AB', 'BA') {
    $pair = if ($order -eq 'AB') { $ab } else { $ba }
    foreach ($trial in $trials) {
        $name, $mode, $files, $folders, $rounds = $trial
        $work = @('--files', $files, '--folders', $folders, '--rounds', $rounds)
        python $compare @pair --matlab $matlab --edits $mode @work --output "$name$order.csv"
    }
    python $compare @pair --edits reparse --files 4096 --layout nested --rounds 96 --output "control$order.csv"
}
```

We used Windows 11 Pro, an Intel Core Ultra 9 285H, MATLAB R2026b,
Node 26.15.1 and Python 3.13.18. Other tests ran during parts of the
study. Each launch order used one pair of sessions per workload.
The observations describe serial requests on this host. They do
not estimate the frequency of discarded edits in users' projects.

Ruff and the type checks passed. The MATLAB adapter and contract tests
passed 1,043 cases. Two cases skipped because safe delete refusals
cannot carry collisions. Six live MATLAB tests passed, including
the authoritative symbol query test.
