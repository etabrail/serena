# MATLAB reference search peaks

The maximum fell **27.5%** on 104 ordered targets and **33.9%**
on 36 ordered targets. For 128 callers, median first-visit
latency fell **13.0%**. All three URI memory medians matched
the previous version. Ordered first-visit p95 rose against
the latest control. Shuffling the targets can also raise the
maximum. The direct comparisons with older versions below
check the original p95 and repeat gains.

Compare server `f31973c` and Serena `54bf0b58` (base) with server
[0da4e49](https://github.com/etabrail/MATLAB-language-server/blob/0da4e49d1cafadd07d63107f1452c1751c46b10b/docs/search-peaks.md)
and this Serena revision (new). The server report covers the
smaller groups, the rejected MATLAB shortcut and the sibling
lookup trial. The [previous study](matlab_sparse_searches.md)
covers the original p95 and package memory gains.

See the [owner and filter trials](matlab_owner_searches.md)
for repeated searches across the same caller files.

## Does the 2.4% regression repeat?

The earlier 128-caller comparison went from 24.617 to 25.208 ms
on the median first visit. We ran those same revisions again in
both launch orders. The median went from **28.125 to 27.320 ms**.
The direction changed between orders. We could not reproduce
a consistent slowdown. We used a fresh paired control in each
subsequent trial.

The MATLAB handler already resolves each distinct name once
on the active path. The server still sent each caller's path,
received a result for each and converted each result to a URI.
Now a batch with the same name and parent folder sends one lookup.
Each caller keeps its own cache key. No cache limit changed.

## Client and server trials

The [trial samples](../_static/matlab-peak-trials.csv) include
all warmups. Each row below pools two launch orders with 128
callers. Times are median / inclusive p95 in ms. The first row
compares the prior revisions (`14e9aeb`, `0cb6fee0`) with base.
The other rows compare base with the indicated change.

| Trials | Change | First, before | First, after | Repeat, before | Repeat, after |
| --- | --- | ---: | ---: | ---: | ---: |
| `recheckA/B` | Recheck prior result | 28.125 / 36.215 | 27.320 / 33.813 | 16.437 / 22.724 | 16.213 / 22.855 |
| `rootA/B` | Client only, indexed harness | 9.321 / 12.337 | 9.726 / 14.970 | 12.795 / 17.292 | 11.353 / 17.598 |
| `wideA/B` | Both changes, server pilot | 24.612 / 30.407 | 21.115 / 29.675 | 15.873 / 21.193 | 15.259 / 18.722 |

A profile of 36 indexed searches found 4,680 calls to
`is_ignored_path`. When a directory entry is a file and the
relative path is its name, there are no parent names to check.
Skip constructing a Python `Path` for that check. Still apply file
extension rules and ignore patterns. Keep the directory checks
for nested files and directories. This applies to other language
servers that supply directory entries too. It adds no retained
state.

With the same indexed server, first-visit client median fell
from 4.665 to 4.488 ms. The total median rose by 0.405 ms.
Repeat client median fell from 7.390 to 5.411 ms. We kept the
change for the lower client times and checked it with live MATLAB.
The `wide` trials used the server pilot with fixed groups of 24
and the extra current-folder check. Both launch orders favored the
new pair on first-visit median. We removed that MATLAB change before
we compared balanced groups.

### Evaluate the smaller cap

Balancing under a 24-name cap lowered the ordered 104-target
maximum in three of four launches. It increased the number of
groups from four to five. We kept all four ordered launches
(`peakA-D`) and two shuffled launches (`mixA/B`) in the trial
file. The following times give median / p95 / maximum in ms.

| Visits | Base | Balanced, cap 24 | Wins |
| --- | ---: | ---: | ---: |
| Ordered first | 3.776 / 6.203 / 84.113 | 3.806 / 6.489 / 63.654 | 201/400 |
| Ordered repeat | 3.434 / 4.989 / 8.003 | 3.514 / 5.061 / 6.929 | 189/416 |
| Shuffled first | 3.963 / 6.135 / 68.267 | 3.893 / 6.147 / 133.016 | 105/200 |
| Shuffled repeat | 3.879 / 5.958 / 10.923 | 3.901 / 5.570 / 16.506 | 108/208 |

In the shuffled stream, warmups touched three groups. With the
extra group, two first visits had to wait for MATLAB. The maximum
rose in both orders. We kept the old group count and balanced
the names across those groups. This changed the stride from
32 to 26 for 104 names and from 32 to 18 for 36 names.

We also ran four short streams (`oneA-D`) with the 24-name cap.
The 36-name groups had 18 entries each. First-visit p95 rose
from 11.102 to 12.692 ms. The maximum fell from 108.712 to
104.091 ms. The control median ranged from 4.588 to 8.085 ms
across launches. We repeated the short run after the rebuild.

### Many callers

A multi-caller request does not use the group limit. These
measurements used the build with the 24-name cap. The trials
are `commonA/B` and `finalWideA/B`. The latter name refers to
the first build after removing the extra MATLAB checks.

| Callers | Visits | Base median / p95 / max | New median / p95 / max | Wins |
| ---: | --- | ---: | ---: | ---: |
| 32 | First | 15.791 / 42.748 / 56.449 | 15.235 / 40.575 / 63.328 | 35/72 |
| 32 | Repeat | 6.488 / 8.670 / 11.119 | 6.543 / 9.136 / 12.813 | 148/320 |
| 128 | First | 26.492 / 38.347 / 41.932 | 23.465 / 31.007 / 38.366 | 54/64 |
| 128 | Repeat | 14.930 / 21.507 / 46.259 | 14.102 / 19.658 / 45.235 | 93/144 |

For 32 callers the first repeat pass fell from 5.944 to 5.694 ms.
Across all four passes the median rose by 0.055 ms. This prompted
a fresh comparison with the pair before the repeat improvements.

## Live results

The following comparisons use the rebuilt server with a limit
of 32. The first five workloads compare against base. To check
the earlier gains, compare against two older controls in separate
launches. For 32 callers use server `cf14329` and client `c0599bf1`
(before repeat improvements). For the 104-target p95 check use
server `14e9aeb` and client `0cb6fee0` (before grouping).

Each cell gives **median / inclusive p95 / maximum** in ms.
A win means a lower total time in the same trial and round.
Pool individual requests. The [request samples](../_static/matlab-search-peaks.csv)
include the order, target, RPC and client time.

| Workload | Visits | Control | New | Wins |
| --- | --- | ---: | ---: | ---: |
| Ordered 104 | First | 4.648 / 12.158 / 142.510 | 4.731 / 14.565 / 103.333 | 193/400 |
| Ordered 104 | Repeat | 3.868 / 5.765 / 8.585 | 3.910 / 5.692 / 9.683 | 205/416 |
| Shuffle 29 | First | 3.809 / 5.570 / 24.095 | 3.817 / 4.958 / 41.661 | 101/200 |
| Shuffle 29 | Repeat | 3.477 / 4.768 / 6.636 | 3.485 / 4.642 / 7.700 | 101/208 |
| Shuffle 73 | First | 4.004 / 5.624 / 27.857 | 4.021 / 5.709 / 53.543 | 106/200 |
| Shuffle 73 | Repeat | 3.226 / 4.950 / 6.675 | 3.284 / 4.739 / 7.888 | 106/208 |
| Ordered 36 | First | 4.174 / 5.734 / 72.025 | 4.203 / 6.272 / 47.574 | 35/64 |
| Ordered 36 | Repeat | 3.745 / 5.448 / 7.877 | 3.719 / 5.650 / 9.072 | 72/144 |
| 128 callers | First | 27.005 / 33.304 / 34.632 | 23.504 / 30.984 / 40.129 | 50/64 |
| 128 callers | Repeat | 15.401 / 23.491 / 50.958 | 14.897 / 22.667 / 45.198 | 85/144 |
| 32 callers vs. before | First | 17.551 / 31.734 / 38.358 | 14.608 / 32.215 / 36.448 | 56/72 |
| 32 callers vs. before | Repeat | 6.910 / 9.550 / 12.462 | 6.133 / 8.539 / 11.785 | 252/320 |
| 104 vs. ungrouped | First | 12.121 / 59.667 / 67.944 | 4.198 / 5.764 / 54.141 | 195/200 |
| 104 vs. ungrouped | Repeat | 3.964 / 5.382 / 12.743 | 4.014 / 5.706 / 21.576 | 95/208 |

For the earlier `finalWideA/B` trials, first-visit RPC median
fell from 18.599 to 15.980 ms. Client work fell from 8.018 to 7.255 ms. Component
medians do not add up to the median total. Total medians went
from 25.482 to 21.383 ms in the first order and from 26.629
to 24.026 ms in the reverse order.

### Slowest single-caller first visits

Each entry gives the name and total time in ms. The last two
columns give the RPC portion of that request.

| Trial | Slowest control | Slowest new | Control RPC | New RPC |
| --- | ---: | ---: | ---: | ---: |
| `evenA` | callee (142.510) | callee (103.333) | 140.497 | 100.871 |
| `evenB` | callee (77.236) | callee (60.197) | 75.377 | 58.214 |
| `evenC` | callee (73.613) | callee (52.641) | 71.579 | 49.667 |
| `evenD` | callee (85.831) | callee (45.355) | 84.171 | 43.694 |
| `shuffleA` | target0103 (16.784) | target0094 (41.661) | 15.077 | 40.200 |
| `shuffleB` | target0103 (24.095) | target0094 (38.849) | 22.353 | 36.934 |
| `randomA` | target0096 (27.857) | target0091 (53.543) | 25.675 | 51.797 |
| `randomB` | target0096 (23.995) | target0091 (46.368) | 22.047 | 42.877 |
| `shortA` | callee (51.802) | callee (47.574) | 49.831 | 45.763 |
| `shortB` | callee (72.025) | callee (39.140) | 70.185 | 37.414 |
| `tailA` | target0010 (67.944) | callee (54.141) | 65.884 | 52.114 |
| `tailB` | target0033 (64.713) | target0026 (45.215) | 62.184 | 43.188 |

For the 32-caller comparison with the build before repeat
improvements, the first repeat pass fell from 6.495 to 5.793 ms.
Across all repeats the median fell 11.2%. First-visit p95 rose
by 0.481 ms in that comparison. Against the ungrouped build,
single-caller first-visit p95 fell 90.3%. Its repeat median
increased by 0.050 ms.

### Check the cost of warmup and repeats

The sums cover timed requests in ms. They exclude process startup
and the gaps between requests. The first warmup includes workspace
preparation. Each cell shows control / new.

| Workload | First visits over 30 ms | Warmup sum | First-visit sum | All intervals |
| --- | ---: | ---: | ---: | ---: |
| Ordered 104 | 12 / 13 | 6,179.3 / 7,596.7 | 2,911.3 / 2,809.7 | 10,764.8 / 12,091.1 |
| Shuffle 29 | 0 / 2 | 3,766.0 / 3,882.5 | 825.5 / 844.9 | 5,312.7 / 5,461.5 |
| Shuffle 73 | 0 / 2 | 3,364.4 / 3,428.0 | 863.3 / 914.2 | 4,936.4 / 5,057.2 |
| Ordered 36 | 2 / 2 | 2,690.4 / 3,037.0 | 379.1 / 345.4 | 3,620.0 / 3,948.7 |
| 128 callers | 13 / 4 | 5,824.2 / 8,716.9 | 1,659.0 / 1,509.0 | 9,825.7 / 12,496.9 |
| 32 callers vs. before | 4 / 5 | 3,426.1 / 3,167.4 | 1,334.1 / 1,200.1 | 6,997.3 / 6,341.3 |
| 104 vs. ungrouped | 50 / 6 | 3,219.7 / 3,371.5 | 4,373.1 / 1,109.0 | 8,440.8 / 5,355.0 |

For 128 callers, both orders improved the first-visit median.
In `manyA` it fell from 28.607 to 24.195 ms. In `manyB` it
fell from 24.523 to 22.099 ms. The first-visit RPC median went
from 17.342 to 14.756 ms and the client median from 9.036 to
8.413 ms. The maximum rose by 5.497 ms. The 64 first visits
saved 150.0 ms in total. However, the warmups cost 2,892.7 ms
more. The first warmup took 968 and 6,452 ms in `manyA`, then
2,098 and 4,682 ms in `manyB`, in launch order. The second
worker took longer in both cases. This test does not establish
a startup improvement.

With shuffle seed 29, targets 76, 44, 9 and 70 warmed three
groups on each server. The last group grew from 8 names to 26.
Its first uncached request moved from target 103 to target 94.
The maximum rose in both launches. P95 fell from 5.570 to
4.958 ms. Seed 73 also left the final group uncached.
The maximum went from 27.857 to 53.543 ms. With these orders
MATLAB checked fewer names during warmup and more during
first visits. Neither shuffle tests a warmup that visits all
four groups.

For the ordered 104-name workload the maximum fell in all four
launches. All eight maxima occurred at the first measured name.
First-visit p95 moved in different directions. It changed from
14.827 to 22.397 ms in `evenA`, from 9.584 to 9.872 in `evenB`,
from 5.427 to 5.120 in `evenC` and from 7.522 to 7.070 in
`evenD`. The first two launches prompted two more in reverse
order. We retained all four. Pooled p95 rose 19.8% against base.
The first-visit sum fell 3.5%, but including warmups the total
rose 12.3%. The slowest RPC in `evenA` fell by 39.626 ms.

The 36-name maximum fell in both orders. Its first-visit p95
rose 0.538 ms. Both ordered streams kept the large p95 gain over
the historical ungrouped measurements. Both had higher p95
values than the most recent control.
These comparisons cover local Windows sessions on one machine.
They do not establish a latency bound or faster results for all
visit orders.

## URI cache memory

The URI table and its 4,096-file limit are unchanged. Use the
same working directory for all three revisions. Launch three
fresh Python processes per revision and layout. Build 4,096 URIs
before starting `tracemalloc`. Pass new copies to the table and
collect garbage before reading retained bytes. Report the median
of the [three readings](../_static/matlab-peak-memory.csv).
Path length affects the result. These figures exclude untraced
process memory.

| Layout | Before package sharing | Base | New | Saving vs. before sharing |
| --- | ---: | ---: | ---: | ---: |
| Sibling M-files | 1,936,465 | 1,719,369 | 1,719,369 | 11.2% |
| One file per package | 2,260,828 | 1,542,506 | 1,542,506 | 31.8% |
| Nested packages with distinct names | 2,666,040 | 2,122,802 | 2,122,802 | 20.4% |

The first numeric column uses Serena `0cb6fee0`. All three new medians match
the base exactly. This check measures retained URI allocations.
It excludes server path objects and peak process memory.

## Reproduce

Use Windows 11 Pro, Intel Core Ultra 9 285H, MATLAB R2026b,
Node 26.15.1 and Python 3.13.18. Build each server with
`npm.cmd run package`. Use absolute checkout paths. Set
`$python` to the Serena environment's Python executable. Set
`$env:MATLAB_PATH` to the MATLAB installation folder.
Start in the updated Serena checkout.

```powershell
$base = @('--pair','base',$baseClient,$baseServer)
$new = @('--pair','new','.',$newServer)
$work = @('--files',128,'--callers',1,'--spread','--stream',104,'--rounds',204)
$live = @('--matlab',$env:MATLAB_PATH,'--interleave-live','--include-warmups')
& $python scripts/compare_matlab_references.py @base @new @work @live --output evenA.csv
& $python scripts/compare_matlab_references.py @new @base @work @live --output evenB.csv
```

| Trial prefix | First worker by launch | Files | Callers | Targets | Rounds |
| --- | --- | ---: | ---: | ---: | ---: |
| `even` | Base, new, new, base | 128 | 1 | 104 | 204 |
| `shuffle` | Base, new | 128 | 1 | 104 | 204 |
| `random` | New, base | 128 | 1 | 104 | 204 |
| `short` | New, base | 128 | 1 | 36 | 104 |
| `many` | Base, new | 128 | 128 | 36 | 104 |
| `gain` | Before, new | 32 | 32 | 40 | 196 |
| `tail` | New, former | 128 | 1 | 104 | 204 |
| `peak` | Base, new, new, base | 128 | 1 | 104 | 204 |
| `one` | New, base, base, new | 128 | 1 | 36 | 104 |
| `mix` | Base, new | 128 | 1 | 104 | 204 |
| `common` | New, base | 32 | 32 | 40 | 196 |
| `finalWide` | Base, new | 128 | 128 | 36 | 104 |
| `recheck` | Old, base | 128 | 128 | 36 | 104 |
| `root`, `wide` | Base, new | 128 | 128 | 36 | 104 |

Use `--spread` only for one caller. Add `--shuffle-seed 29`
for `mix` and `shuffle`. Use `--shuffle-seed 73` for `random`.
For `root`, use the base server for both clients.
Omit `--matlab` and `--interleave-live` for this indexed comparison.
For `recheck`, set the old pair to Serena `0cb6fee0` and server
`14e9aeb`. For `gain`, label the earlier control `before`.
For `tail`, label the ungrouped pair `former`. Use the 24-name
cap for `peak`, `one`, `mix`, `common` and `finalWide`. For `wide`,
use the server's fixed 24-name group and release-check pilot.

Each worker has its own session. The workers share the project
and alternate request order. The driver checks the
complete reference results on every visit.

Use rounds -3 through 0 for warmup. Use the next `targets - 4`
rounds for first visits. The rest are repeats, including visits
to the four warmup names. Group by workload, phase and variant.
Use `statistics.median`, `statistics.quantiles(x, n=20, method="inclusive")[-1]`
and `max` on `total_ms`. Pair by trial and round. The maximum
is an observation from this sample. It is sensitive to machine
load and launch order.

For memory, set `$scripts` to the updated Serena scripts directory.
Use a common working directory. Set `$priorClient` to `0cb6fee0`.
Set `$newClient` to the updated Serena checkout.

```powershell
foreach ($checkout in $priorClient,$baseClient,$newClient) {
    $env:PYTHONPATH = "$checkout\src;$scripts"
    foreach ($layout in 'siblings','packages','nested') {
        foreach ($run in 1..3) {
            & $python -c "from compare_matlab_uri_keys import MatlabSourceTable as T, retained_bytes as measure; print(measure(T, packages='$layout'=='packages', nested='$layout'=='nested'))"
        }
    }
}
```

## Checks

Formatting, Ruff and both type checks passed. The focused test run
passed 403 cases. It skipped two safe-delete cases because those
refusals cannot contain collisions. All three selected live MATLAB
tests passed. Pytest reported one collection skip. The new test
covers visible, ignored and unsupported files at the root, an
ignored directory and a source beneath it.

```powershell
$env:PYTHONPATH = "$PWD\src"
$env:SERENA_TEST_MATLAB_SERVER_SCRIPT = Join-Path $newServer 'out/index.js'
uv run poe format
uv run poe lint
uv run poe type-check
$t = 'test/solidlsp/matlab'
uv run python -m pytest -q -rs test/solidlsp/test_is_ignored_path_missing.py "$t/test_matlab_adapter.py" "$t/test_matlab_requests.py" "$t/test_matlab_external_targets.py" "$t/test_matlab_navigation_contract.py" "$t/test_matlab_target_revision_contract.py"
uv run poe test -m matlab -k "matlab_first_lookups or matlab_path_across_edits or cross_file_references_diagnostics_and_live_sync"
```
