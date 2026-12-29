# Repeated MATLAB searches and URI cache memory

For 32 callers, median latency fell **13.7% on the first repeat
pass** and **13.0% across four repeat passes**. First visits fell
11.2%. Sharing the directory prefix saved 25.5% of traced memory
for 4,096 sibling files. It saved 1.6% for 4,096 separate packages.

The [next study](matlab_sparse_searches.md) measures first-visit
p95 with one caller. It also tests separate package directories
and nested packages with distinct filenames.

## Did the previous regression reproduce?

The [previous study](matlab_reference_stream.md) measured a rise
from 8.781 to 9.187 ms on the first repeat pass. We tested the same
versions again in two launch orders before changing code. The
median went from 8.159 to 8.007 ms. The base pair won 42 of 80
comparisons. Across four repeat passes the medians were 8.011 and
7.762 ms (183 of 320 wins). The 4.6% increase did not repeat.
We used a fresh control for each experiment.

| Pair | Serena | MATLAB language server |
| --- | --- | --- |
| Original (`old`) | `31a74b09` | `f3fb699` |
| Last study (`base`) | `c0599bf1` | `cf14329` |
| This study (`new`) | This revision | [`14e9aeb`](https://github.com/etabrail/MATLAB-language-server/blob/14e9aeba2e100f74217c198fd43b9a0f343c32c7/docs/reference-scan.md) |

## Live MATLAB results

Times give median / inclusive p95 in ms. A win means the new pair
finished sooner in the same round. The first repeat pass is a
subset of all repeats. See the [individual requests](../_static/matlab-repeat-searches.csv).

| Callers | Visit | Base | New | Wins |
| ---: | --- | ---: | ---: | ---: |
| 32 | First | 17.600 / 35.775 | 15.631 / 29.513 | 55/72 |
| 32 | First repeat | 8.297 / 11.435 | 7.161 / 8.910 | 69/80 |
| 32 | All repeats | 7.935 / 10.355 | 6.902 / 9.067 | 270/320 |
| 128 | First | 29.629 / 42.537 | 26.561 / 30.840 | 49/64 |
| 128 | First repeat | 20.880 / 26.825 | 17.717 / 25.398 | 63/72 |
| 128 | All repeats | 20.299 / 26.042 | 17.108 / 22.119 | 122/144 |
| 1 | First | 11.057 / 31.627 | 10.960 / 44.624 | 27/64 |
| 1 | All repeats | 2.933 / 4.071 | 2.900 / 4.445 | 80/144 |

At 32 callers the repeat median fell from 8.200 to 6.900 ms with
the base worker first. With the new worker first it fell from 7.779
to 6.921 ms. The median paired saving across both runs was 1.053 ms.
At 128 callers the median paired saving was 2.980 ms.

Most of the savings came from the server. It uses the scope index
for bare public functions. It shares private lookups within a scan
and uses batch results directly. With 32 callers median repeat RPC
fell from 4.395 to 3.365 ms. Median client time changed from 3.484
to 3.492 ms. With 128 callers RPC fell from 11.314 to 7.736 ms
and client time rose from 8.848 to 8.951 ms. These are separate
medians. The memory change alone cannot explain the live speedup.

### First visits against the original pair

In the replication, first visits took 90.301 / 94.607 ms with the
original pair and 16.186 / 22.251 ms with the base pair. The base
pair won all 72 rounds. In a separate head-to-head run against the
original pair, the new pair won **all 72 first visits**. Median /
p95 fell from 89.312 / 94.195 to 12.315 / 17.395 ms. The first
repeat pass fell from 7.249 / 8.899 to 5.900 / 7.934 ms (69/80).
Across four repeat passes it fell from 7.418 / 9.534 to 6.210 /
7.984 ms (264/320). Compare times within the same runs. The new
pair's first-visit median varied by over 3 ms between comparisons.

### One caller among 128 files

We found no clear median benefit. With 36 targets, first-visit
p95 increased in both launch orders. Nine of 64 new requests
exceeded 30 ms against five for the base. RPC p95 rose from
29.787 to 43.217 ms. Client p95 fell from 2.845 to 2.432 ms.

We increased the stream to 104 targets to get 200 first visits.
We kept this workload separate. Median / p95 went from 11.181 /
43.558 to 10.824 / 44.208 ms (118/200 wins). The p95 difference
changed sign between launch orders. Repeats fell from 3.593 /
5.210 to 3.376 / 4.649 ms (127/208). The larger first-visit sample
still showed slow requests in both versions. We cannot claim a
single-caller tail improvement.

## Retained memory

We found a measurement error in the [first study](matlab_reference_stream.md).
Its trace included `Path.as_uri()` fixture construction. In a repeat
of that method a 512-entry cache appeared to retain 4,233,508 bytes
when measured second. A snapshot showed a single allocation of about
3,755 KiB in `pathlib` while it interned path components. The earlier
6,532,432-byte figure cannot isolate the 4,096-entry cache cost.

Build the inputs before tracing. Pass a distinct copy of each URI
to the lookup under the tracer. This counts strings that the cache
keeps alive. Collect garbage before and after the pass. Start each
version and layout in a fresh Python process. The table reports the
median of three processes for 4,096 unique inputs. See the
[raw traces](../_static/matlab-uri-memory.csv), trial `check`.
These are retained Python allocations during conversion. They
include parser caches and depend on path length. They exclude
untraced memory and do not measure peak process memory.

| Layout | Before the first study | Base | New | Reduction from base |
| --- | ---: | ---: | ---: | ---: |
| Shared folder | 1,022,258 B | 2,697,633 B | 2,010,247 B | 25.5% |
| One file per package | Unmeasured | 2,410,706 B | 2,372,561 B | 1.6% |

With a shared folder we saved 687,386 bytes. We still use about
twice the memory of the original client. Sharing saves little when
each file has its own parent. Compare versions within each row.
The layouts use different path lengths.

### Which design to keep?

Each [timing trial](../_static/matlab-uri-trials.csv) compares one
design against the base client. The script alternates order and
checks every key. Times cover a whole list of calls to
`checked_file_key`. Discard rounds -3 through 0. Use the next 24
pairs. The trials include no filesystem access or server time.

| Trial | Hypothesis and result | Decision |
| --- | --- | --- |
| `small` | Limit the original cache to 512 files. A cyclic scan of 1,024 files went from 0.343 to 14.261 ms. | Reject. Each pass evicted the next entries. |
| `compact` | Keep 4,096 paths and compute comparison keys on access. Memory fell to 1,806,879 B. At 4,096 files time rose from 1.291 to 3.488 ms. | Reject. Hits repeated normalization. |
| `prefix` | Use 512 files and 64 checked folders. At 256 fresh files time fell from 5.333 to 0.500 ms. At 1,024 repeated files it rose from 0.268 to 1.106 ms. | Keep folder reuse. Increase capacity. |
| `wide` | Raise the file limit to 1,024. The 1,024-file case recovered. At 4,096 packages time rose from 2.047 to 99.258 ms. | Reject the lower limit. |
| `full` | Restore 4,096 files. Use the URI alone as the cache key and keep both complete strings. Repeated scans of 4,096 packages took 1.679 ms against 1.980 ms. Memory in one folder was 2,342,015 B. | Keep capacity. Share the path prefix. |
| `split` | Retain the folder prefix, original filename and complete comparison key. Form the display path when decoding a source record. | Keep. All tested key medians improved. |

The `small` memory rows predate the fixture correction. The fresh
`tiny` check measured 453,280 B for that design. The other pilot
memory rows use the corrected trace. Each `client` row refers to
that trial's candidate. The `check` rows use `prior`, `base` and
`client` for the original, base and final versions. The
`Packages` suffix selects one file per package.

| Final key trial | Base median / p95 | New median / p95 | Wins |
| --- | ---: | ---: | ---: |
| 32 siblings, repeat | 0.011 / 0.011 | 0.010 / 0.010 | 15/24 |
| 1,024 siblings, repeat | 0.319 / 0.348 | 0.292 / 0.315 | 13/24 |
| 4,096 siblings, repeat | 1.269 / 1.409 | 1.100 / 1.243 | 22/24 |
| 4,352 siblings, repeat | 98.424 / 113.836 | 8.674 / 11.716 | 24/24 |
| 4,096 packages, repeat | 2.149 / 2.553 | 1.948 / 2.458 | 15/24 |
| 256 siblings, fresh | 6.276 / 7.491 | 0.643 / 0.749 | 24/24 |

Folder reuse applies to simple ASCII M-file names on absolute
Windows drive URIs. The existing parser checks the parent, including
escapes. Other names use the full parser. The file cache holds up to 4,096
file entries. Up to 64 folder conversions stay available for new
names. File entries can retain shared prefixes after folder eviction.
Project admission and source revisions remain specific to each
response. The large gains above capacity depend on sibling reuse.

## Reproduce

We used Windows 11 on an Intel Core Ultra 9 285H, Python 3.13.18,
Node 26.15.1 and MATLAB R2026b. The paired servers use protocol 56.
Build each server with `npm.cmd run package`. Use the updated
Serena directory and its Python environment. Set the checkout
variables below to absolute paths. Use the same working directory
for all variants.

```powershell
$python = uv run python -c "import sys; print(sys.executable)"
$env:MATLAB_PATH = 'C:\Program Files\MATLAB\R2026b'
$old = @('--pair','old',$originalClient,$originalServer)
$base = @('--pair','base',$baseClient,$baseServer)
$new = @('--pair','new','.',$newServer)
$live = @('--matlab',$env:MATLAB_PATH,'--interleave-live')
$work = @('--files',32,'--callers',32,'--stream',40,'--rounds',196)
& $python scripts/compare_matlab_references.py @base @new @live @work --output liveA.csv
& $python scripts/compare_matlab_references.py @new @base @live @work --output liveB.csv
```

| CSV trials | First launch order | Files | Callers | Targets | Rounds |
| --- | --- | ---: | ---: | ---: | ---: |
| `reproA`, `reproB` | old, base | 32 | 32 | 40 | 196 |
| `liveA`, `liveB` | base, new | 32 | 32 | 40 | 196 |
| `wideA`, `wideB` | new, base | 128 | 128 | 36 | 104 |
| `one`, `oneB` | base, new | 128 | 1 | 36 | 104 |
| `oldA`, `oldB` | old, new | 32 | 32 | 40 | 196 |
| `sparseA`, `sparseB` | new, base | 128 | 1 | 104 | 204 |

Reverse launch order for each B trial. Add `--spread` in both
one-caller workloads. Each caller invokes every target once. The
workers have separate Python, server and MATLAB processes. They
share a generated project. Each round changes which worker goes
first. After four warmups on the last four targets, the first
`targets - 4` rounds visit new names. In the merged CSV, `visit`
equals `(round + 3) // targets`. Zero marks a new name. Positive
numbers count repeat passes. Missing `spread` values become zero.

The timer covers `resolve_references` after source capture. RPC
includes stdio, server work and JSON. Client time equals total
minus RPC. Startup, indexing and comparison run outside the timer.
Every request had complete coverage and the expected owners, order
and positions. Full result representations matched across workers
and visits. Pool individual requests across the two orders for
each workload. Use `statistics.median` and
`statistics.quantiles(times, n=20, method="inclusive")[-1]`.
Count wins within each trial and round. Requests share session
state. Two launches per workload do not establish population
percentiles.

### URI measurements

Run the timing comparison and the isolated memory measurements
separately. The script's in-process readings share interpreter
state. Use the separate commands for the memory table.

```powershell
$env:PYTHONPATH = "$PWD\src"
& $python scripts/compare_matlab_uri_keys.py --baseline $baseClient --output keys.csv
foreach ($checkout in $originalClient,$baseClient,$PWD.Path) {
    $env:PYTHONPATH = "$checkout\src;$PWD\scripts"
    foreach ($run in 1..3) {
        & $python -c "from compare_matlab_uri_keys import MatlabSourceTable, retained_bytes; print(retained_bytes(MatlabSourceTable))"
    }
}
```

For the package layout, pass `packages=True` to `retained_bytes`
for the base and new clients. The timing samples for `small`,
`compact` and `prefix` predate the package workload.

## Checks

Formatting, Ruff and both type checks passed. The focused suite
passed 381 tests. It skipped two safe-delete cases because these
refusals cannot contain collisions. All three selected live MATLAB
tests passed. Pytest also reported one collection skip.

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
