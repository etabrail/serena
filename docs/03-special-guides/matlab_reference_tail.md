# MATLAB reference latency at 5,120 distinct sites

See [the follow-up study](matlab_reference_blocks.md) for repeated and alternating targets.

With MATLAB R2026b, the paired change cut **p95 by 56.6%** and
**median time by 50.7%** for a repeated reference query. Each of
80 functions called the same target on 64 lines. We varied the call
column by file. Every site had distinct coordinates. Every build
returned the same ordered references, owners, coverage and revisions.

Use both updates for the largest gain. The client and server agree
on a compact response at initialization. Either side can still work
with the previous v56 peer.

See the [results for 1,830 requests](../_static/matlab-reference-tail-summary.csv)
and the [server trials](https://github.com/etabrail/MATLAB-language-server/blob/main/docs/reference-runs.md).
The [1,382 individual samples](../_static/matlab-reference-tail.csv)
cover all trials except `isolate`, `beyond` and `short`.
All timings below are in milliseconds. We use inclusive percentiles.

## Live MATLAB

Each build ran 160 timed requests across four sessions. Each session
started a fresh Python worker, production Node server and MATLAB.
The timer excludes startup and initial indexing. Requests share the
index within each session.

| Interval | Base median | New median | Base p95 | New p95 | Base p99 | New p99 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Total | 87.099 | 42.908 | 141.991 | 61.574 | 155.170 | 102.562 |
| RPC | 29.016 | 18.379 | 36.681 | 26.794 | 44.148 | 28.488 |
| Client | 57.320 | 24.428 | 112.463 | 39.267 | 126.577 | 82.316 |

The slowest requests took 163.140 and 107.531 ms respectively.
The table below shows each session in execution order. Each cell
gives the median / p95 of 40 requests. We used a fresh project for
the second sequence and reversed the order.

| Trial | First | Second | Third | Fourth |
| --- | --- | --- | --- | --- |
| live | Base 83.553 / 129.858 | New 40.269 / 54.973 | New 44.578 / 59.239 | Base 91.149 / 145.748 |
| reverse | New 42.908 / 61.574 | Base 84.093 / 136.465 | Base 88.613 / 136.546 | New 44.844 / 55.828 |

Formatting and type checks briefly overlapped the first base session.
We kept all samples. The second sequence alone gave a pooled p95 of
136.546 ms for the control and 61.574 ms for the new pair. These
figures describe this host, generated project and repeated query.
They do not estimate startup or latency across different projects.

## Recheck the regression

The [previous 24-round trial](matlab_reference_ranges.md) showed
a 2.001 ms rise in total p95, from 156.909 to 158.910 ms. We repeated
that comparison with 48 indexed rounds and timed Python garbage
collection. We used these builds for `diagnosis`.

| Build | Serena | MATLAB-language-server | Total median / p95 | Client median / p95 | Requests with generation 2 |
| --- | --- | --- | ---: | ---: | ---: |
| prior | `63e113c8` | `f110593` | 127.520 / 182.079 | 59.972 / 105.602 | 5 / 48 |
| base | `39ffbab5` | `ccd75d3` | 86.059 / 131.840 | 51.110 / 99.911 | 5 / 48 |

The small reversal did not recur. We found two repeatable costs.

1. The base range cache held 4,096 entries. A request made 5,282
   range lookups, including 162 for entities. The median counts
   were 160 hits and 5,122 misses. Scanning the same coordinates
   again evicted entries before the next use.
2. In the base worker, requests with a full collection took a median
   of 134.313 ms. Other requests took 85.279 ms. The median full
   collection lasted 49.959 ms. A few such pauses can move p95 in
   a short run. These measurements cannot identify the cause of
   the exact 2.001 ms difference in the earlier sample.

## Try larger caches

We kept the base server fixed for 42 rounds (`size`). We tested
an 8,192-entry range cache (`eight`). We then tried caching whole
immutable sites (`site`). That pilot validated each LSP range and
keyed the site by the coordinates, role and owner ID or issue.
It held 8,192 sites and used the original range cache for entities.

| Variant | Total median / p95 | Client median / p95 | Full collections in requests | Wins over base |
| --- | ---: | ---: | ---: | ---: |
| base | 83.877 / 138.812 | 52.724 / 105.392 | 4 | |
| eight | 75.861 / 93.924 | 42.335 / 51.018 | 1 | 37 |
| site | 66.032 / 78.189 | 35.465 / 45.304 | 1 | 41 |

`eight` served all 5,282 lookups from cache in the median request.
We kept that capacity for ordinary ranges, including responses from
older servers. The individual site cache still required a nested JSON
object and repeated owner checks for each site. It also missed on
repeated scans of 9,216 distinct sites.

## Group consecutive references

Serena requests `experimental.matlabReferenceRuns` under v56.
Each run shares a role and owner ID or unresolved issue. Its flat
array gives start line, start character, end line and end character
for every site. The protocol uses zero-based UTF-16 positions.

We compared individual sites with blocks in the server trials.
At 5,120 sites the individual cache had a slightly lower median.
At 9,216 sites its p95 reached 170.094 ms. The block cache took
88.178 ms at p95. We chose 256 blocks of up to 64 sites each.
A short run still consumes one entry. A long run can span many
entries. The maximum is 16,384 sites.

Serena checks each coordinate before lookup. The cache key includes
the coordinates, role and owner ID or issue. The cached objects hold
no source text, snapshot or entity. Each request binds IDs to the
current file, checks for duplicate ranges, applies project rules and
builds occurrences again. An edit test keeps the same ID and position
across a body change, then moves the call. Both formats return the
current body and range.

## Separate the costs

We compared all four combinations on the same indexed project
(`factor`). The control for all remaining comparisons is `base`.
Wins count lower total time than base in the same round.

| Build | Serena | Server | Median total | Median RPC | Median client | Total p95 | Wins / 60 |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: |
| base | Base | Base | 91.123 | 31.957 | 58.966 | 147.437 | |
| server | Base | New | 90.497 | 31.021 | 57.102 | 151.325 | 30 |
| client | New | Base | 76.879 | 31.586 | 43.634 | 87.635 | 54 |
| new | New | New | 47.834 | 21.717 | 26.786 | 60.519 | 59 |

Only the new pair exchanged runs. On a second tree with the starting
order reversed (`repeat`), the median fell from 83.313 to 46.846 ms.
The p95 fell from 155.117 to 55.970 ms. The new pair won 59 of 60
rounds again.

We tested two more changes on a fresh tree (`isolate`). The
`compact` client had block caching disabled. The `encoding` server
used the original collector. All variants except `base` used runs.

| Build | Median total | Median RPC | Median client | Total p95 | Wins over base / 40 |
| --- | ---: | ---: | ---: | ---: | ---: |
| base | 89.357 | 23.861 | 59.943 | 110.531 | |
| compact | 45.382 | 14.853 | 30.522 | 82.910 | 37 |
| encoding | 43.593 | 16.763 | 25.789 | 57.940 | 40 |
| new | 37.536 | 15.828 | 20.875 | 67.483 | 39 |

Even without retaining any decoded blocks, the compact response
reduced the median and p95. Caching blocks won 30 of 40 comparisons
against `compact`. The new collector had a lower median than
`encoding` but a higher total p95. We repeated that comparison with
collection timing in the server study.

## Check the remaining pauses

In `traced`, we used `--trace-gc` with the same indexed workload.
It adds a callback to the Python worker and leaves the collection
thresholds unchanged. It counts pauses during the timed interval,
including those on the JSON reader thread. Timings can overlap RPC
time. Do not add them to the total.

| Build | Median | p95 | p99 | Max | Requests with generation 2 | Median generation 2 pause |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| base | 88.314 | 149.648 | 166.182 | 173.894 | 6 / 60 | 63.235 |
| new | 47.257 | 58.697 | 97.166 | 103.778 | 2 / 60 | 53.495 |

The two requests with full collections were also the two slowest
new requests. They took 92.57 and 103.78 ms. All other new requests
finished within 59.80 ms. The lower frequency moved those pauses
above p95 in this run. The live measurements used no callbacks.

## Check other workloads

Files exclude the target and test scripts. Each timing cell gives
the median / p95. We varied columns in `smaller`, `larger` and
`beyond`. The `impact` trial measured test impact. It added one
test script per wrapper and invoked each wrapper through `feval`.

| Trial | Files | Callers × sites | Base | New | Wins / rounds |
| --- | ---: | ---: | ---: | ---: | ---: |
| tiny | 8 | 1 × 1 | 2.534 / 3.512 | 2.633 / 4.058 | 18 / 40 |
| short | 8 | 1 × 1 | 2.277 / 3.216 | 2.301 / 3.209 | 66 / 120 |
| spread | 256 | 256 × 1 | 46.266 / 58.338 | 41.675 / 47.358 | 28 / 36 |
| smaller | 32 | 32 × 64 | 32.199 / 43.617 | 20.024 / 31.638 | 37 / 40 |
| larger | 96 | 96 × 96 | 131.869 / 203.094 | 60.312 / 73.097 | 32 / 32 |
| beyond | 129 | 129 × 129 | 224.015 / 361.335 | 140.684 / 240.100 | 19 / 24 |
| impact | 96 | 32 × 8 | 20.589 / 35.936 | 19.866 / 27.548 | 24 / 32 |

We found no consistent gain for one call. The first run regressed
by 0.546 ms at p95. The longer run with reversed starting order
differed by 0.007 ms at p95. At 16,641 sites, the 387 blocks exceed
the cache capacity. Total p95 still fell by 33.6%, but the client
p95 reached 185.048 ms. Compact transfer helps even when a complete
scan cannot fit.

## Memory cost

We measured only the site arrays and Python expansion in a fresh
process per row. Both formats use the final decoder. Input records
exist before tracing. JSON bytes exclude revisions, entities and the
response envelope. Active bytes include the result list. Retained
bytes remain after we release the inputs and the result and run a
full collection. The probe measures traced allocations only.

| Sites | Format | JSON bytes | Active bytes | Retained bytes |
| ---: | --- | ---: | ---: | ---: |
| 5,120 | sites | 586,817 | 1,868,720 | 1,540,916 |
| 5,120 | runs | 63,864 | 1,288,880 | 1,247,796 |
| 16,384 | sites | 1,910,785 | 5,051,856 | 2,818,868 |
| 16,384 | runs | 226,197 | 4,129,232 | 3,993,396 |

At 5,120 sites the compact arrays used 89.1% fewer JSON bytes. At
16,384 sites the run cache retained about 1.17 MB more than the
ordinary range cache. Both caches can hold entries at the same time.

## Reproduce the measurements

We used Windows 11 Pro on an Intel Core Ultra 9 285H with Python
3.13.18, Node 26.15.1 and MATLAB R2026b. Use the Serena environment
with assertions enabled. Install Node dependencies in each server
checkout. Build both servers for the live trials. Run the driver
from the updated Serena tree.

The indexed harness uses the navigation provider with closed files,
a fixed path map and no statistics writes. Workers share the project.
Their execution order rotates each round. In live mode the driver
runs one session at a time. It discards four warmups per worker,
including the initial index. Each trial uses a fresh project. All
projects in this study were trusted.

The driver times `resolve_references` on a bound target or
`resolve_test_impact` for `impact`. It times `send_request` within
that interval. RPC includes stdio and JSON decoding. Client time
is total minus RPC for each sample. We compute each percentile
separately. Outside the timer the driver checks every expected
caller, line and column or test chain. It compares full result
representations across workers and rounds.

For `isolate`, copy the updated client to `../no-block-cache`.
Set the `_expand_run` cache size to zero. Copy the updated server
to `../original-collector`. Take only `src/indexing/ReferenceOccurrences.ts`
from the control in this copy.

```powershell
$f = 'scripts/compare_matlab_references.py'
$c = '../serena-control'
$b = '../server-control'
$s = '.'
$m = '../MATLAB-language-server'
$big = @('--files',80,'--callers',80,'--sites',64,'--vary-columns')
$pair = @('--pair','base',$c,$b,'--pair','new',$s,$m)
$back = @('--pair','new',$s,$m,'--pair','base',$c,$b)
$four = @('--pair','base',$c,$b,'--pair','server',$c,$m,'--pair','new',$s,$m,'--pair','client',$s,$b)
$views = @('--pair','base',$c,$b,'--pair','compact','../no-block-cache',$m,'--pair','encoding',$s,'../original-collector','--pair','new',$s,$m)
python $f @four @big --rounds 60 --output factor.csv
python $f @back @big --rounds 60 --output repeat.csv
python $f @pair @big --rounds 60 --trace-gc --output traced.csv
python $f @views @big --rounds 40 --output isolate.csv
python $f @pair --files 8 --callers 1 --rounds 40 --output tiny.csv
python $f @back --files 8 --callers 1 --rounds 120 --output short.csv
python $f @pair --files 256 --callers 256 --rounds 36 --output spread.csv
python $f @pair --files 32 --callers 32 --sites 64 --vary-columns --rounds 40 --output smaller.csv
python $f @pair --files 96 --callers 96 --sites 96 --vary-columns --rounds 32 --output larger.csv
python $f @pair --files 129 --callers 129 --sites 129 --vary-columns --rounds 24 --output beyond.csv
python $f @pair --files 96 --callers 32 --sites 8 --impact --indirect --rounds 32 --output impact.csv
npm.cmd --prefix $b run package
npm.cmd --prefix $m run package
$mat = 'C:\Program Files\MATLAB\R2026b'
python $f @pair @back @big --rounds 40 --matlab $mat --output live.csv
python $f @back @pair @big --rounds 40 --matlab $mat --output reverse.csv
```

We used the base driver for `factor`, `repeat`, `tiny`, `spread`,
`smaller`, `larger`, `impact` and both live trials. The updated
driver adds optional collection timing. We used it for `traced`,
`isolate`, `short` and `beyond`.

### Repeat the pilot configurations

For `eight`, change only the `_navigation_range` capacity in the base
client. For `site`, start with the base client. In `_parse_reference_site`,
keep role and owner checks. Call `validate_lsp_range` before lookup.
Pass the four coordinates, role and owner to a function with
`@lru_cache(maxsize=8192)`. Construct the two positions, range
and `MatlabReferenceSite` in this function.

For the server study's `runs` pilot, use the updated client with
the original 4,096-entry range cache. Expand each quadruple through
the individual `site` cache. For `blocks`, use the updated client
with only the range cache returned to 4,096 entries.

```powershell
$diag = @('--pair','prior','../serena-prior','../server-prior','--pair','base',$c,$b)
$size = @('--pair','eight','../serena-eight',$b,'--pair','site','../serena-site',$b,'--pair','base',$c,$b)
python $f @diag @big --trace-gc --rounds 48 --output diagnosis.csv
python $f @size @big --trace-gc --rounds 42 --output size.csv
```

The diagnostic driver also recorded the differences in
`_navigation_range.cache_info().hits` and `.misses` just before
and after the timed call. These extra counters cover only that
function. The `site` pilot uses it for entity ranges. The `prior`
client has no such cache. The published `--trace-gc` option records
collection times only. Blank cells indicate unavailable measurements.
We excluded profile runs and driver smoke checks from the CSV.

### Recalculate latency

The [summary](../_static/matlab-reference-tail-summary.csv) has one
row per trial and variant. Blank collection counts indicate no
tracing. The driver writes one row per timed request. Its
`position` gives the order within a round or the live session
number. To pool both live trials, run this code in the directory
with the two driver outputs. For any indexed trial use its output
file alone.

```python
import csv
from collections import defaultdict
from statistics import median, quantiles

groups = defaultdict(list)
for name in ("live.csv", "reverse.csv"):
    with open(name, newline="") as samples:
        for row in csv.DictReader(samples):
            for key in ("total_ms", "rpc_ms", "client_ms"):
                groups[row["variant"], key].append(float(row[key]))

for key, values in groups.items():
    q = quantiles(values, n=100, method="inclusive")
    print(*key, len(values), f"{median(values):.3f}", f"{q[94]:.3f}", f"{q[98]:.3f}")
```

### Measure retained allocations

Save the following code as `memory.py`. Set `PYTHONPATH` to the
updated client's `src` directory. Run `python memory.py sites 80`
and `python memory.py runs 80`. Repeat with 256 in place of 80.

```python
import gc
import json
import sys
import tracemalloc

from solidlsp.language_servers.matlab_navigation_files import MatlabNavigationFiles

mode, count = sys.argv[1], int(sys.argv[2])


def records(file_number):
    column = file_number + 7
    owner = f"e{file_number}"
    if mode == "runs":
        spans = [v for line in range(1, 65) for v in (line, column, line, column + 6)]
        return [{"spans": spans, "role": "identifier", "ownerId": owner}]
    return [
        {
            "span": {
                "start": {"line": line, "character": column},
                "end": {"line": line, "character": column + 6},
            },
            "role": "identifier",
            "ownerId": owner,
        }
        for line in range(1, 65)
    ]


def decode(inputs):
    return [
        site
        for i, group in enumerate(inputs)
        for site in MatlabNavigationFiles._parse_reference_sites(group, mode, "matlab/referencesWithStatus", i)
    ]


groups = [records(i) for i in range(1, count + 1)]
size = len(json.dumps(groups, separators=(",", ":")).encode())
gc.collect()
tracemalloc.start()
result = decode(groups)
assert len(result) == count * 64
gc.collect()
active = tracemalloc.get_traced_memory()[0]
del groups, result
gc.collect()
print(mode, count, size, active, tracemalloc.get_traced_memory()[0])
```
