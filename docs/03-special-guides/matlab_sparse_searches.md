# Single-caller first visits and MATLAB package paths

In a stream of 104 targets with one caller, first-visit p95
fell from **55.758 to 6.987 ms** (87.5% reduction). With 36
targets it fell from 57.525 to 6.370 ms. Serena retained **32.1%
less memory** for 4,096 separate packages and 20.9% less for
nested packages with distinct mixed-case filenames.

The base pair used Serena `0cb6fee0` and server `14e9aeb`.
The new pair used this Serena revision and server
[`f31973c`](https://github.com/etabrail/MATLAB-language-server/blob/f31973cfa3d3f17ff2a0a630c596739f05225090/docs/sparse-references.md).
The server report compares grouping by directory with grouping
by names in a caller scope. The [previous measurements](matlab_repeat_searches.md)
cover the original first-search and repeat gains.

The [follow-up](matlab_search_peaks.md) measures single-caller
maxima and checks the 128-caller regression.

## Live searches

For a single uncached path request on local Windows MATLAB, the
server also checks indexed sibling functions from the same scope.
It takes a block of up to 32 names and keeps successful paths in
the existing cache. Later searches still check the current index
and the caller's private functions. A new target can therefore
reuse a path before the user asks for it. The URI cache changes
apply independently on the client.

Each time pair gives **median / inclusive p95** in ms. A win means
the new pair took less time in the same round. Pool the two launch
orders for each workload. For 32 callers, pool two sets of both
orders. See the [request samples](../_static/matlab-sparse-references.csv).

| Workload | Visits | Base | New | Wins |
| --- | --- | ---: | ---: | ---: |
| Ordered, 104 | First | 12.414 / 55.758 | 4.059 / 6.987 | 194/200 |
| Ordered, 104 | Repeat | 3.496 / 5.408 | 3.609 / 5.348 | 100/208 |
| Ordered, 36 | First | 12.583 / 57.525 | 4.123 / 6.370 | 62/64 |
| Ordered, 36 | Repeat | 3.622 / 4.565 | 3.465 / 4.624 | 76/144 |
| Shuffled, 104 | First | 10.831 / 64.505 | 3.680 / 4.881 | 199/200 |
| Shuffled, 104 | Repeat | 3.285 / 4.282 | 3.343 / 4.349 | 108/208 |
| 32 callers | First | 16.457 / 35.299 | 16.424 / 30.722 | 73/144 |
| 32 callers | Repeat | 6.378 / 8.696 | 6.406 / 8.529 | 307/640 |
| 128 callers | First | 24.617 / 31.748 | 25.208 / 33.249 | 31/64 |
| 128 callers | Repeat | 15.346 / 19.216 | 15.088 / 18.943 | 79/144 |

### Where the time went

For the 104-target ordered workload, first-visit RPC p95 fell
from 53.589 to 4.380 ms. The control took more than 30 ms on
41 of 200 requests. The new pair did so on 6. The
largest delays came when a search filled a new group. The
slowest single search rose from 63.886 to 68.633 ms. The first visit in
each group can still take longer than a single uncached lookup.

The shuffled stream used targets 76, 44, 9 and 70 for warmups.
They touched three of the four blocks. This moved more work into
warmup. Each cell below shows **base / new**. Sums cover the
timed request intervals in ms. They exclude process startup and
gaps between queries.

| Workload | First visits over 30 ms | Slowest first visit | Warmup sum | Sum including warmups |
| --- | ---: | ---: | ---: | ---: |
| Ordered, 104 | 41 / 6 | 63.886 / 68.633 | 2,914.6 / 2,921.5 | 7,622.7 / 4,827.6 |
| Ordered, 36 | 15 / 2 | 68.178 / 63.558 | 2,976.4 / 2,807.7 | 4,846.8 / 3,693.8 |
| Shuffled, 104 | 51 / 0 | 68.302 / 28.283 | 2,777.5 / 3,050.9 | 8,113.6 / 4,533.3 |
| 32 callers | 17 / 9 | 45.414 / 41.718 | 6,870.1 / 6,989.0 | 13,661.7 / 13,778.2 |
| 128 callers | 9 / 9 | 42.411 / 43.876 | 6,005.9 / 5,744.9 | 9,884.6 / 9,612.2 |

For 104 ordered targets the sum including warmups
fell from 7,622.668 to 4,827.648 ms. The repeat median rose 0.113 ms.
The repeat p95 fell 0.060 ms. The sum of 208 repeat intervals
rose 3.880 ms. Launch order strongly affected the first warmup. A caller that
uses one name per block can pay for checks it never reuses.

### Check the earlier gains

For 32 callers, the first two launches gave medians of 16.511
and 16.991 ms for first visits. Repeats took 5.693 and 5.878 ms.
Both p95 values fell. We ran a second pair in reverse order to
check the median increase. The second pair gave first-visit medians
of 15.999 and 16.035 ms. Repeat medians were 6.888 and 6.833 ms.
Across all four trials the first-visit median fell 0.033 ms and
the repeat median rose 0.028 ms. First-visit p95 fell 13.0%.
Use `commonC` and `commonD` for the second pair. Launch the base
worker first in `commonC` and the new worker first in `commonD`.

For 128 callers the first-visit median rose by 0.591 ms. The
repeat median fell by 0.258 ms. The first-visit difference
changed direction across launch orders. For shuffled single-caller
repeats the median rose 0.058 ms and the sum rose 0.686 ms over
208 requests. We found no consistent speedup across these controls.

The server test suite overlapped part of `sparseA`. We retained
the samples separately and repeated its launch order as `sparseC`.
The initial `sparseA` control and update had first-visit p95 of
60.581 and 5.220 ms. Their maxima were 63.333 and 100.977 ms.
The reversed `sparseB` run gave 52.052 and
7.001 ms. The main tables use `sparseC` and `sparseB`. A formatting
check also ran during the short `oneA` session. First-visit p95
fell in both short trials, from 57.616 to 6.013 ms in `oneA`
and from 56.043 to 6.589 ms in `oneB`.

## URI cache across packages

The [earlier study](matlab_repeat_searches.md) saved 25.5% of
traced memory among siblings and 1.6% with a different package for
each file. The latter still retained the entire directory path
per file. We tested a second package layout to distinguish repeated
filenames from common directory prefixes.

We kept the file limit at 4,096 and the folder limit at 64. All
memory figures are medians of three fresh Python processes for each
version and layout. The trace starts after building the fixture.
Each call gets a distinct URI string allocated under the tracer.
We collect garbage before and after the pass. These numbers include
retained parser allocations. They depend on path length. They
exclude untraced process memory. See the [retained bytes](../_static/matlab-package-memory.csv)
and [timing samples](../_static/matlab-package-keys.csv).

### Trials

| Trial | Separate packages | Nested packages | Finding |
| --- | ---: | ---: | --- |
| Control | 2,373,031 B | 2,782,708 B | The directory cache cannot share the full parent across 4,096 distinct packages. |
| `names` | 2,184,829 B | 2,825,359 B | A 128-entry filename cache helped when each file was named `calc.m`. It consumed more memory with distinct names. Reject. |
| `root` | 1,827,095 B | 2,137,184 B | Split the immediate package from the parent on every file miss. The 4,352-sibling median rose from 7.802 to 8.667 ms. Move this work into the folder cache. |
| `tree` | 1,855,502 B | 2,198,230 B | Share the path above consecutive packages. Store the suffix with each file. The 4,352-sibling median changed from 7.456 to 7.567 ms. |
| `folded` | 1,617,934 B | 2,198,230 B | Omit the suffix when the comparison key already preserves its spelling. Retain the original suffix when case differs. |

The control row uses `names,base` in the memory file. Each pilot
uses its own `client` rows. The final version separates folder
records from file records. It uses the existing checked parser
for the project root. On Windows, ordinary M-files can share the
root of a chain such as `+Tools/+Group`. A literal plus and the
escapes `%2B` and `%2b` have the same meaning. The caller still
gets the original filename and capitalization. The file cache holds
lexical paths and comparison keys. Each response still checks
project admission and source revisions.

### Final comparison

Use the `final` rows. Each layout has 4,096 files. The sibling
case uses distinct lowercase names under one escaped folder.
The package case uses one `calc.m` in each of 4,096 packages.
The nested case uses a common `+Tools` package, 4,096 distinct
subpackages and a different mixed-case filename in each one.

| Layout | Base | New | Reduction |
| --- | ---: | ---: | ---: |
| Siblings | 2,010,247 B | 1,793,104 B | 10.8% |
| Separate packages | 2,380,822 B | 1,617,422 B | 32.1% |
| Nested packages | 2,780,076 B | 2,197,718 B | 20.9% |

We also timed whole lists of keys and case-preserving paths in one
Python process. We alternated the order and compared all results.
Discard rounds -3 through 0. Use the remaining 24 pairs. The
`_paths` cases include rebuilding the original path on each hit.
They measure the lexical part of source decoding.

| Access | Base | New | Wins |
| --- | ---: | ---: | ---: |
| Sibling keys, 4,096 | 1.194 / 1.809 | 1.222 / 1.984 | 10/24 |
| Sibling keys, 4,352 | 8.300 / 11.337 | 9.637 / 11.205 | 4/24 |
| Fresh sibling keys, 256 | 0.387 / 0.457 | 0.407 / 0.440 | 10/24 |
| Package keys, 4,096 | 1.763 / 2.319 | 1.758 / 2.705 | 12/24 |
| Package keys, 4,352 | 119.323 / 129.918 | 15.950 / 19.860 | 24/24 |
| Nested keys, 4,096 | 1.692 / 2.505 | 1.872 / 2.561 | 6/24 |
| Sibling paths, 4,096 | 2.279 / 2.800 | 2.574 / 3.285 | 4/24 |
| Package paths, 4,096 | 2.167 / 3.097 | 2.542 / 3.409 | 3/24 |
| Nested paths, 4,096 | 2.654 / 4.105 | 2.434 / 3.486 | 15/24 |

At 4,352 packages the scan exceeds the file cache capacity.
Reusing the common root reduced the median from 119.323 to
15.950 ms. Within capacity, reconstructing 4,096 package paths
cost an extra 0.375 ms. At 4,352 siblings the median rose from
8.300 to 9.637 ms. We kept the smaller representation for the
retained memory savings across all three layouts. The larger
package gain depends on repeated misses in the file cache.

## Reproduce the measurements

We used Windows 11, an Intel Core Ultra 9 285H, MATLAB R2026b,
Node 26.15.1 and Python 3.13.18. Build both servers with
`npm.cmd run package`. Use separate checkouts. Run the updated
driver from this Serena revision. Set the checkout variables to
absolute paths.

```powershell
$python = uv run python -c "import sys; print(sys.executable)"
$env:MATLAB_PATH = 'C:\Program Files\MATLAB\R2026b'
$base = @('--pair','base',$baseClient,$baseServer)
$new = @('--pair','new','.',$newServer)
$work = @('--files',128,'--callers',1,'--spread','--stream',104,'--rounds',204)
$live = @('--matlab',$env:MATLAB_PATH,'--interleave-live','--include-warmups')
& $python scripts/compare_matlab_references.py @base @new @work @live --output sparseC.csv
& $python scripts/compare_matlab_references.py @new @base @work @live --output sparseB.csv
```

| Trials by workload | First worker in first trial | Files | Callers | Targets | Rounds |
| --- | --- | ---: | ---: | ---: | ---: |
| `sparseC`, `sparseB` | Base | 128 | 1 | 104 | 204 |
| `oneA`, `oneB` | New | 128 | 1 | 36 | 104 |
| `randomA`, `randomB` | Base | 128 | 1 | 104 | 204 |
| `commonA`, `commonB` | New | 32 | 32 | 40 | 196 |
| `commonC`, `commonD` | Base | 32 | 32 | 40 | 196 |
| `wideA`, `wideB` | Base | 128 | 128 | 36 | 104 |

Reverse worker order in the second trial. Use `--spread` only with
one caller. Add `--shuffle-seed 29` for the two random trials.
This changes the order of visits without changing the generated
code. The workers share a project. Each has a separate client,
server and MATLAB session. Each round swaps the first request.

Rounds -3 through 0 are warmups. Each caller invokes every target
once. The first `targets - 4` positive rounds are new names.
All later rounds revisit a name, including the warmup names.
A first visit can find an already verified path. The CSV adds
`trial` and `phase`. We fill an absent `spread` with zero and
leave the seed blank for ordered trials.

Time `resolve_references` after source capture. RPC includes
stdio, server execution and JSON. Client time is total minus RPC.
The timer excludes startup and result comparison. The first
warmup includes workspace preparation. The driver checks complete
coverage, target identity, site owners, order and positions. It
compares the complete result for each target across workers and
passes. All completed trials matched.

Pool each workload's individual requests by phase and version.
Use `statistics.median` and
`statistics.quantiles(times, n=20, method="inclusive")[-1]`.
Pair by trial and round. Session state carries across requests.
These samples describe these workloads on one machine.

Two initial launches stopped in warmup when the driver assigned
a worker position to the variable for the shuffled visit order.
We separated the two variables, checked an eight-target stream
with the indexed harness and restarted the runs. No partial runs
enter the tables.

### Isolate URI storage

Use the same current directory for both versions. The first command
compares timings and prints in-process allocations. The nested
loops launch a new Python process for each memory reading.

```powershell
$env:PYTHONPATH = "$PWD\src"
& $python scripts/compare_matlab_uri_keys.py --baseline $baseClient --output keys.csv
foreach ($checkout in $baseClient,$PWD.Path) {
    $env:PYTHONPATH = "$checkout\src;$PWD\scripts"
    foreach ($layout in 'siblings','packages','nested') {
        foreach ($run in 1..3) {
            & $python -c "from compare_matlab_uri_keys import MatlabSourceTable as T, retained_bytes as measure; print(measure(T, packages='$layout'=='packages', nested='$layout'=='nested'))"
        }
    }
}
```

### Checks

Formatting, Ruff and both type checks passed. The focused Python
run passed 383 tests. It skipped two safe-delete cases because
those refusals cannot contain collisions. All three selected
live MATLAB tests passed. Pytest reported one collection skip.
The source-table cases check nested packages, case preservation,
literal and escaped plus signs, and escaped drive letters.

```powershell
$env:PYTHONPATH = "$PWD\src"
$env:SERENA_TEST_MATLAB_SERVER_SCRIPT = Join-Path $newServer 'out/index.js'
uv run poe format
uv run poe lint
uv run poe type-check
$t = 'test/solidlsp/matlab'
uv run python -m pytest -q -rs "$t/test_matlab_adapter.py" "$t/test_matlab_requests.py" "$t/test_matlab_external_targets.py" "$t/test_matlab_navigation_contract.py" "$t/test_matlab_target_revision_contract.py"
uv run poe test -m matlab -k "matlab_first_lookups or matlab_path_across_edits or cross_file_references_diagnostics_and_live_sync"
```
