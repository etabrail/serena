# Repeat MATLAB reference queries

See [the follow-up study](matlab_reference_tail.md) for the p95 regression at 5,120 sites.

With 32 callers and 64 calls per file, the median indexed request fell
from **51.635 to 32.626 ms**. The updated pair won 31 of 32 rounds.
Each of the 2,048 occurrences had a distinct start position. All builds
returned the same target, ordered sites, owners, source revisions and
coverage.

See the [raw samples](../_static/matlab-reference-ranges.csv) and the
[server trials](https://github.com/etabrail/MATLAB-language-server/blob/main/docs/reference-lookups.md).
The [previous measurements](matlab_workspace_admission.md) focused on
admission of many files. Here we measured many calls in each file.

## Separate the client and server

The controls were Serena `63e113c8` and MATLAB-language-server
`f110593`. The four combinations in `factor` used the same generated
tree. Each worker served 32 timed requests. Times are medians in ms.
Wins compare total latency with the control in the same round.

| Build | Total | RPC | Client | Total p95 | Wins |
| --- | ---: | ---: | ---: | ---: | ---: |
| Base | 51.635 | 28.543 | 22.788 | 72.878 | |
| Server | 40.204 | 16.559 | 25.249 | 67.155 | 29 |
| Client | 43.790 | 27.081 | 17.101 | 53.421 | 27 |
| Both (`new`) | 32.626 | 15.361 | 16.950 | 41.517 | 31 |

The server shares a path lookup across adjacent calls that require the
same resolution. The client shares immutable UTF-16 positions as a
range. It checks every incoming range before lookup. The key contains
the four integer coordinates. Files, roles, owners, bodies and source
revisions stay specific to the response. A test edits a recursive
function twice. The first edit keeps the call in place. The second
moves it to a different column. The returned body and range follow
both edits.

## Live MATLAB R2026b

We ran four fresh sessions per build. Each session started a Python
client, a production Node server and MATLAB. MATLAB parsed the files
and resolved paths. We used the same workload as `factor`. We reversed
the execution order on a second tree. The table shows total median
time in ms in execution order, with 24 requests per session.

| Trial | First | Second | Third | Fourth |
| --- | --- | --- | --- | --- |
| live | Base 64.586 | New 33.672 | New 33.222 | Base 62.902 |
| reverse | New 35.126 | Base 69.494 | Base 67.414 | New 30.925 |

Pooled median latency fell **49.8%**. Each cell below gives the median
and inclusive p95 in ms for 96 requests. Requests within a session share
the same index. The percentiles describe these sessions.

| Interval | Base | New |
| --- | ---: | ---: |
| Total | 66.703 / 77.755 | 33.517 / 40.834 |
| RPC | 41.840 / 50.998 | 15.377 / 21.712 |
| Client | 23.334 / 29.777 | 17.919 / 22.235 |

## Workload limits

Each row gives total median / inclusive p95 in ms. The first four rows
used 32 rounds. The last used 24. Files exclude the target and tests.
Only `mixed` used an untrusted workspace. The `indirect` trial measured
test impact. It added a test script per caller and invoked each wrapper
through `feval`. The driver checked the complete chains and reports.

| Trial | Files | Callers | Calls per caller | Base | Both | Wins |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| tiny | 8 | 1 | 1 | 2.224 / 3.638 | 1.999 / 3.583 | 17 |
| wide | 256 | 256 | 1 | 44.183 / 57.864 | 40.364 / 48.364 | 21 |
| indirect | 96 | 32 | 8 | 31.468 / 39.915 | 25.872 / 33.468 | 23 |
| mixed | 96 | 96 | 8 | 39.575 / 51.387 | 30.039 / 40.778 | 30 |
| large | 80 | 80 | 64 | 124.862 / 156.909 | 91.048 / 158.910 | 23 |

A single call gave little evidence of a gain. On 5,120 distinct sites,
the server RPC median fell from 62.383 to 32.054 ms. The client p95
rose from 99.724 to 121.645 ms. This workload exceeds the range
cache capacity. Its total p95 rose by 2.001 ms despite a lower median.

## Client trials

In a separate cProfile run, 12 requests with 2,048 sites each made
25,368 calls to `parse_range`. They took 0.219 s of the 0.438 s in
the reference decoder, including 0.135 s in range validation. The
timed trials ran without profiling. They used the server's Lookup
variant, which reuses adjacent resolutions and retains the original
batch preparation.

### Reduce range construction and wire size

We tested three alternatives to the original decoder. The table shows
median total time in ms over 28 rounds. Each caller used the same
indentation.

| Trial | Callers x sites | Old | Fast | Slots | Flat |
| --- | ---: | ---: | ---: | ---: | ---: |
| decode | 32 x 64 | 40.180 | 37.015 | 34.332 | 32.585 |
| mix | 96 x 8 | 37.296 | 36.811 | 37.353 | 33.056 |
| decodeSingle | 256 x 1 | 49.915 | 48.912 | 50.541 | 46.450 |

- **Fast** checked the exact range and endpoint keys, then passed the
  coordinates directly to the position and range constructors. They
  checked coordinate values and ordering. Gains were small on `mix`.
- **Slots** added slots to `NavigationPosition`, `NavigationRange`,
  `MatlabReferenceSite` and `AuthoritativeReferenceOccurrence` in Fast.
  This helped most on `decode`.
- **Flat** used an isolated client and server. They exchanged only
  reference site spans as four integers in start line, start character,
  end line, end character order. Other ranges kept the old format.
  This had the best medians in this series. The p95 on `decode`
  rose from 56.479 to 73.887 ms. Shipping it would also require a
  coordinated protocol release and a replacement for the pinned
  server. We kept the v56 wire format.

### Separate repeated coordinates from repeated requests

The original fixture repeats columns across files. We added
`--vary-columns` so each caller has a different indentation. Each
range then occurs once per query. In the table below, only `uniform`
repeats columns. The times are median client ms.

| Trial | Sites | Rounds | Old | Slots | Memo | Short |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| uniform | 2,048 | 28 | 24.834 | 19.986 | 17.311 | 16.873 |
| varied | 2,048 | 28 | 23.488 | 20.310 | 17.448 | 17.499 |
| overflow | 5,120 | 20 | 58.525 | 43.828 | 57.580 | 56.440 |

**Memo** used the original validator plus a 4,096-entry LRU cache
of immutable ranges. It beat Old on client time in 26 of 28 varied
rounds. With 5,120 distinct ranges, Slots beat Memo in 19 of 20
rounds. **Short** unrolled the endpoint loop in Memo. It split the
varied rounds evenly with Memo. We kept the existing validator.

We then added slots to Memo (`storage`). These trials used distinct
ranges. Each cell is median / p95 client time in ms.

| Trial | Sites | Memo | Storage | Storage wins |
| --- | ---: | ---: | ---: | ---: |
| storage | 2,048 | 18.350 / 22.901 | 16.992 / 23.254 | 21/32 |
| capacity | 5,120 | 58.278 / 98.405 | 49.763 / 85.604 | 23/24 |

We kept Storage for its lower median at both sizes and its smaller
retained footprint. The four slotted types no longer expose an instance
`__dict__` or support weak references. Use their declared fields or
`dataclasses.fields` for inspection.

### Retained Python allocations

We ran one fresh process per cell. The first number gives traced bytes
with a list of distinct decoded ranges alive. The second gives bytes
after releasing the list and collecting garbage. The probe isolates
range objects and cache storage. It excludes RPC, file records and
other process memory.

| Ranges | Old | Memo | Storage |
| ---: | ---: | ---: | ---: |
| 2,048 | 622,936 / 28 | 958,824 / 940,620 | 706,344 / 688,140 |
| 5,120 | 1,555,896 / 28 | 2,227,664 / 1,884,212 | 1,606,544 / 1,392,692 |

The larger probe retained about **1.33 MiB** with Storage. The cache
bounds the number of ranges per process. The byte count depends on
the coordinates and Python build.

## Reproduction

The host ran Windows 11 Pro on a Core Ultra 9 285H with Python 3.13.18
and Node 26.15.1. Run the updated driver with assertions enabled from
Serena. Install Node dependencies in both server trees. Each indexed
worker uses a prepared index and fixed MATLAB path map. The first
worker moves to the end after each round. Each worker discards four
warmups. All results, including warmups, must match the expected
callers or chains and the complete decoded result for the same tree.

The timer covers `resolve_references` for a bound name, or
`resolve_test_impact` including seed capture. RPC includes JSON and
framed stdio. Client time is total minus RPC per request. Each column
has its own median. Startup, first indexing, formatting and result
checks fall outside the timers. The files are short generated functions
on a local drive. These results describe warm queries on this host.

```powershell
$c = '../serena-control'
$b = '../server-control'
$m = '../MATLAB-language-server'
$f = 'scripts/compare_matlab_references.py'
$four = @('--pair','base',$c,$b,'--pair','server',$c,$m,'--pair','new','.',$m,'--pair','client','.',$b)
$pair = @('--pair','base',$c,$b,'--pair','new','.',$m)
$back = @('--pair','new','.',$m,'--pair','base',$c,$b)
$work = @('--files','32','--callers','32','--sites','64','--vary-columns')
python $f @four @work --rounds 32 --output factor.csv
python $f @pair --files 8 --callers 1 --rounds 32 --output tiny.csv
python $f @pair --files 256 --callers 256 --rounds 32 --output wide.csv
python $f @pair --files 96 --callers 32 --sites 8 --impact --indirect --rounds 32 --output indirect.csv
python $f @pair --files 96 --callers 96 --sites 8 --vary-columns --untrusted --rounds 32 --output mixed.csv
python $f @pair --files 80 --callers 80 --sites 64 --vary-columns --rounds 24 --output large.csv
npm.cmd --prefix $b run package
npm.cmd --prefix $m run package
$matlab = 'C:\Program Files\MATLAB\R2026b'
python $f @pair @back @work --matlab $matlab --rounds 24 --output live.csv
python $f @back @pair @work --matlab $matlab --rounds 24 --output reverse.csv
```

For the pilots, set the client variables to the corresponding variants
above. Use the server study's Lookup checkout for `$l`. Use a copy of
Lookup with the four-coordinate spans for `$packed`. Memo is the final
client without the four slot changes. Storage is the final client.

```powershell
$a = @('--pair','old',$c,$l,'--pair','fast',$fast,$l,'--pair','slots',$slots,$l,'--pair','flat',$flat,$packed)
$d = @('--pair','old',$c,$l,'--pair','slots',$slots,$l,'--pair','memo',$memo,$l,'--pair','short',$short,$l)
$e = @('--pair','memo',$memo,$l,'--pair','storage','.',$l)
$big = @('--files','80','--callers','80','--sites','64','--vary-columns')
python $f @a --files 32 --callers 32 --sites 64 --rounds 28 --output decode.csv
python $f @a --files 96 --callers 96 --sites 8 --rounds 28 --output mix.csv
python $f @a --files 256 --callers 256 --rounds 28 --output decodeSingle.csv
python $f @d @work --rounds 28 --output varied.csv
python $f @d @big --rounds 20 --output overflow.csv
python $f @d --files 32 --callers 32 --sites 64 --rounds 28 --output uniform.csv
python $f @e @work --rounds 32 --output storage.csv
python $f @e @big --rounds 24 --output capacity.csv
```

For the memory probe, set `PYTHONPATH` to the chosen client's `src`
directory. Run this code once with argument 2048 and once with 5120.

```python
import gc
import sys
import tracemalloc

from solidlsp.language_servers.matlab_navigation_files import parse_range


def read_range(line: int):
    raw = {"start": {"line": line, "character": 8}, "end": {"line": line, "character": 14}}
    return parse_range(raw, "matlab/referencesWithStatus", "site")


count = int(sys.argv[1])
gc.collect()
tracemalloc.start()
ranges = [read_range(i) for i in range(count)]
gc.collect()
active = tracemalloc.get_traced_memory()[0]
del ranges
gc.collect()
print(count, active, tracemalloc.get_traced_memory()[0])
```

### Recalculate latency

The CSV keeps all timed requests. Empty `local_seeds` identifies
reference queries. For live sessions, group by trial and position to
recover session medians. The code below pools live and reverse by build.

```python
import csv
from collections import defaultdict
from statistics import median, quantiles

groups = defaultdict(list)
with open("docs/_static/matlab-reference-ranges.csv", newline="") as samples:
    for row in csv.DictReader(samples):
        trial = row["trial"]
        if trial in ("live", "reverse"):
            trial = "pooled"
        for key in ("total_ms", "rpc_ms", "client_ms"):
            groups[trial, row["variant"], key].append(float(row[key]))

for key, values in groups.items():
    p95 = quantiles(values, n=100, method="inclusive")[94]
    print(*key, len(values), f"{median(values):.3f}", f"{p95:.3f}")
```
