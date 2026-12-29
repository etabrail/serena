# MATLAB reference latency across repeated and alternating queries

See the [follow-up on sparse references and test impact](matlab_sparse_impact.md).
For distinct names in the same callers, see [first and repeat searches](matlab_reference_stream.md).

A warm search for 5,120 distinct calls took **39.422 ms** at the
median with the new pair and **46.379 ms** with the prior pair.
That is a **15.0% reduction** across eight separate MATLAB R2026b
sessions. When we kept both builds open and alternated requests,
the median fell **28.2%**. The updated pair won 127 of 128 rounds.

These are repeated searches on one generated project per trial.
Each of 80 functions called the same target 64 times. Each function
used a different indentation. The measurements exclude startup and
indexing. They do not estimate a typical search across projects.

The [2,200 timed requests](../_static/matlab-reference-blocks.csv)
include the client pilots, mixed builds and live trials. The
[server study](https://github.com/etabrail/MATLAB-language-server/blob/main/docs/reference-collection.md)
includes 414 more requests. All times below are milliseconds.
Slashes between times separate the median and inclusive p95.

## Two ways to compare live sessions

| Trial | Order | Queries per build | Base | New | New wins |
| --- | --- | ---: | ---: | ---: | ---: |
| live | Base, New, New, Base | 72 | 43.239 / 54.612 | 42.874 / 61.919 | |
| live_reverse | New, Base, Base, New | 72 | 48.291 / 60.137 | 38.698 / 43.952 | |
| Separate sessions pooled | | 144 | 46.379 / 57.927 | 39.422 / 54.565 | |
| rotate | Base starts first | 64 | 56.968 / 68.278 | 40.445 / 46.170 | 64 |
| swap | New starts first | 64 | 45.237 / 61.008 | 34.855 / 46.575 | 63 |
| Interleaved rounds pooled | | 128 | 52.417 / 67.041 | 37.648 / 46.729 | 127 |

We ran one session at a time in the first two trials. Each session
used a new Python worker, production server and MATLAB. The first
trial showed almost no gain at the median and a 7.307 ms increase
at p95. The reverse trial showed a 9.593 ms median gain. We kept
all samples. Windows briefly locked the empty project directory
during cleanup after the last reverse session. All four comparisons
and 144 writes had completed. We removed the directory afterward.

To reduce the time between comparisons, we next kept both sessions
open. We rotated the order of requests every round. Both launch
orders favored the updated pair. The median within-round saving was
13.195 ms. This mode uses more resources because two MATLAB
instances stay open. We report the two designs separately.

| Design | Interval | Base | New |
| --- | --- | ---: | ---: |
| Separate | RPC | 17.523 / 23.996 | 16.694 / 25.293 |
| Separate | Client | 28.270 / 34.185 | 22.872 / 30.482 |
| Interleaved | RPC | 21.222 / 30.272 | 15.943 / 23.147 |
| Interleaved | Client | 30.365 / 37.005 | 21.219 / 25.588 |

## Where do the gains stop?

These are total times on the indexed harness. The second runs
reverse the initial worker order and use a fresh project.

| Trial | Callers x calls per target | Base | New | New wins |
| --- | ---: | ---: | ---: | ---: |
| alternate | 80 x 64 | 46.155 / 61.418 | 42.957 / 67.080 | 23 / 36 |
| alternate2 | 80 x 64 | 45.775 / 54.669 | 43.217 / 54.969 | 39 / 48 |
| tiny | 1 x 1 | 2.358 / 3.168 | 2.328 / 3.303 | 49 / 100 |
| wide | 256 x 1 | 41.343 / 52.004 | 44.058 / 51.879 | 16 / 40 |
| wide2 | 256 x 1 | 50.338 / 56.476 | 50.175 / 59.100 | 31 / 60 |
| mixed | 96 x 8 | 27.587 / 35.074 | 20.788 / 28.452 | 33 / 40 |
| impact | 32 x 8 | 18.570 / 23.308 | 19.898 / 27.210 | 10 / 36 |
| impact2 | 32 x 8 | 29.902 / 37.349 | 26.495 / 34.405 | 42 / 60 |
| beyond | 129 x 129 | 152.675 / 249.386 | 113.067 / 141.787 | 20 / 24 |

- Alternating between two targets in the same callers forces new
  occurrences. The median fell by 6.9% and 5.6%. The p95 rose in
  both trials. Repeated-query gains do not carry over in full.
- A single call per file showed no consistent improvement. The
  first wide median rose 2.715 ms. The repeat differed by 0.163 ms.
- The untrusted `mixed` run favored the new pair. The client pilot
  on that workload had mixed results. Only the paired comparison
  changed the server as well.
- The test-impact requests traced calls through `feval` to 32
  runnable test scripts. Reversing order changed the direction of
  the result. We found no reliable improvement here.
- At 16,641 calls the median client time fell from 106.922 to
  66.302 ms. RPC rose from 41.767 to 44.667 ms.

The focused Serena run passed 363 tests and skipped 3. It selected
the MATLAB adapter, navigation contracts, requests and test-impact
contracts. Formatting, lint and type checks passed.

## Separate the client and server costs

In `factor` we ran all four combinations on one indexed project.
Each variant ran 48 measured queries. RPC includes stdio and JSON
decoding. Client time is the elapsed time outside that call. We
compute each median independently. Wins count lower total time
than Base in the same round.

| Build | Client | Server | Total median | Total p95 | RPC median | Client median | Wins |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: |
| base | Base | Base | 44.838 | 65.150 | 19.024 | 25.683 | |
| server | Base | New | 42.653 | 71.558 | 16.440 | 26.838 | 27 |
| client | New | Base | 35.202 | 44.194 | 17.074 | 17.499 | 45 |
| new | New | New | 33.935 | 43.425 | 15.712 | 18.355 | 44 |

Most of the median gain came from Serena. The updated server
won 35 of 48 RPC comparisons with the base client. Its total p95
rose by 6.408 ms in this combination. With the updated client
it won 32 of 48 RPC comparisons and 26 of 48 total comparisons.
The [server experiments](https://github.com/etabrail/MATLAB-language-server/blob/main/docs/reference-collection.md)
separate ordered collection from lookup grouping.

## Client experiments

We profiled 16 warm requests with Python `cProfile` on the
[previous pair](matlab_reference_tail.md). The decoder called
`MatlabNavigationAdmission.entity` 81,936 times. That is one target
and 5,120 owner lookups per request. The owner often stays the same
for an entire run. The source and owner can still change on the next
request. We kept project admission, revision checks and duplicate
detection on every request.

We turned off the profiler and held the updated server fixed.
The table gives **client median / p95** in ms. Compare cells within
each row. The base client in this table uses the updated server.

| Trial | Sites | Rounds | Base | Blocks | Unique | Reuse | Last |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| owners | 5,120 | 42 | 23.540 / 32.278 | 21.104 / 29.591 | 21.390 / 30.475 | - | - |
| overflow | 16,641 | 21 | 90.333 / 164.641 | 68.242 / 130.622 | 71.228 / 128.488 | - | - |
| reuse | 5,120 | 42 | 23.214 / 27.278 | 21.241 / 24.942 | - | 17.638 / 20.556 | - |
| medium | 768 | 30 | 18.952 / 20.854 | 19.206 / 21.325 | - | 19.193 / 23.313 | - |
| retain | 5,120 | 36 | - | 21.838 / 35.542 | - | 17.865 / 21.035 | 16.764 / 19.263 |
| capacity | 16,641 | 21 | - | 136.872 / 182.165 | - | 141.609 / 178.952 | 81.393 / 139.767 |

1. **Blocks** kept each run in groups of up to 64 ranges. It cached
   only immutable ranges. It checked the owner and bound the entity
   once per block. Client time fell in 29 of 42 rounds in `owners`.
   We kept this change.
2. **Unique** checked for duplicate coordinates when a block entered
   the range cache. It skipped the file-wide check for a single
   block. This beat Blocks on client time in only 19 of 42 rounds
   in `owners` and 8 of 21 in `overflow`. We dropped it.
3. **Reuse** added a 256-entry LRU cache for bound occurrences.
   It won 41 of 42 client comparisons against Blocks in `reuse`.
   Python ran a full collection twice for Base, twice
   for Blocks and never for Reuse. Only this trial used
   `--trace-gc`. Reuse lost to Base on total time in 22 of 30
   rounds in the smaller untrusted project. At 129 calls per
   file, two multi-site blocks per file filled 258 entries across
   129 files. Repeated sequential scans evicted blocks before reuse.
4. **Last** kept up to 256 multi-site blocks from the previous
   response in order. It beat Reuse on client time in 27 of 36
   rounds in `retain` and 19 of 21 in `capacity`. We chose Last.
   The last trial had slower timings across variants than
   `overflow`. The two trials used different processes.

### What can Serena reuse?

Serena first checks every range, verifies coverage and applies
project rules. It then compares the current block with the block
at the same retained position. The coordinates, role, owner ID or
issue, admitted snapshot and complete owner entity must all match.
A mismatch builds fresh occurrences. The provider retains at most
16,384 occurrences. It skips single sites and requests for bodies.
A separate 256-entry cache holds only coordinates. The wire format
and public reference results remain unchanged. Internal file groups
now expose `runs` in place of `sites`.

A test uses 66 calls in one file. It repeats a request, edits the
file without moving the calls, requests bodies, then removes the file.
The source changes with the edit. The missing file produces 66
dropped locations. The paired tests also check roles, owners and
coverage through stdio.

## Memory cost

Each row uses one fresh worker and one first query after startup.
We traced Python allocations from just before the request. Active
bytes include the result after a full collection. Retained bytes
remain after dropping that result and collecting again. Peak
covers the request. The figures exclude Node and MATLAB memory.

| Calls | Client | Active bytes | Peak bytes | Retained bytes |
| ---: | --- | ---: | ---: | ---: |
| 5,120 | Base | 2,125,587 | 2,662,744 | 1,471,192 |
| 5,120 | Blocks | 1,831,549 | 2,336,223 | 1,173,074 |
| 5,120 | Last | 1,889,742 | 2,386,353 | 1,846,634 |
| 16,384 | Base | 6,649,841 | 8,286,987 | 4,574,089 |
| 16,384 | Blocks | 5,714,097 | 7,247,967 | 3,625,289 |
| 16,384 | Last | 5,896,345 | 7,411,067 | 5,763,125 |

At 5,120 calls Last retained 375,442 extra bytes over Base.
At 16,384 calls that cost reached 1,189,036 bytes. Peak traced
memory fell in both probes. These are snapshots for this fixture.
The entry limit bounds counts. Paths and other metadata vary in size.

## Reproduce the results

Use Windows 11 Pro, an Intel Core Ultra 9 285H, Python 3.13.18,
Node 26.15.1 and MATLAB R2026b to match this host. Use the Serena
environment with assertions enabled. Run from the updated Serena
tree. Install the same Node dependencies in both server trees.

| Directory | Revision |
| --- | --- |
| `../base-serena` | `3d896788` |
| `../base-MATLAB-language-server` | `2cf0764` |
| `.` | This client revision |
| `../MATLAB-language-server` | `c98c9c1` |

The [driver](../../scripts/compare_matlab_references.py) creates
a fresh project per trial. Workers share that project. Each worker
excludes four warmups, including initial indexing. The timer covers
`resolve_references` on an already bound target or `resolve_test_impact`
on prepared seeds. Startup, result checks and presentation are
outside the timer. The driver checks each owner, line, column and
coverage status or each impact chain. It compares complete result
representations for each target across workers and rounds.

The indexed harness uses real providers, a fixed path map and
closed files. Workers rotate each round. Live trials launch the
production server and MATLAB. By default each live pair finishes
before the next starts. With `--interleave-live`, both stay open.
Only one timed request runs at a time. The CSV records session
number for separate sessions and within-round position otherwise.

```powershell
$f = 'scripts/compare_matlab_references.py'
$c = '../base-serena'
$b = '../base-MATLAB-language-server'
$m = '../MATLAB-language-server'
$big = @('--files',80,'--callers',80,'--sites',64,'--vary-columns')
$large = @('--files',129,'--callers',129,'--sites',129,'--vary-columns')
$medium = @('--files',96,'--callers',96,'--sites',8,'--vary-columns','--untrusted')
$impact = @('--files',96,'--callers',32,'--sites',8,'--impact','--indirect')
$pair = @('--pair','base',$c,$b,'--pair','new','.',$m)
$back = @('--pair','new','.',$m,'--pair','base',$c,$b)
$four = @('--pair','new','.',$m,'--pair','server',$c,$m,'--pair','base',$c,$b,'--pair','client','.',$b)
python $f @four @big --rounds 48 --output factor.csv
python $f @back @big --alternate --rounds 36 --output alternate.csv
python $f @pair @big --alternate --rounds 48 --output alternate2.csv
python $f @pair --files 8 --callers 1 --rounds 100 --output tiny.csv
python $f @back --files 256 --callers 256 --rounds 40 --output wide.csv
python $f @pair --files 256 --callers 256 --rounds 60 --output wide2.csv
python $f @pair @medium --rounds 40 --output mixed.csv
python $f @back @impact --rounds 36 --output impact.csv
python $f @pair @impact --rounds 60 --output impact2.csv
python $f @pair @large --rounds 24 --output beyond.csv

npm.cmd --prefix $b run package
npm.cmd --prefix $m run package
$matlab = 'C:\Program Files\MATLAB\R2026b'
python $f @pair @back @big --matlab $matlab --rounds 36 --output live.csv
python $f @back @pair @big --matlab $matlab --rounds 36 --output live_reverse.csv
python $f @pair @big --matlab $matlab --interleave-live --rounds 64 --output rotate.csv
python $f @back @big --matlab $matlab --interleave-live --rounds 64 --output swap.csv
```

For the pilots, set `$f` to `../base-serena/scripts/compare_matlab_references.py`.
Use Last from this revision.
For Blocks, bypass storage in the decoder and append each occurrence
directly inside the range loop. Unique adds the block check described
above. For Reuse, wrap `_bind_run` in a per-decoder
`functools.lru_cache(maxsize=256)` and use that for multi-site
blocks without bodies. Remove Last's positional check in each pilot.

```powershell
$a = @('--pair','base',$c,$m,'--pair','blocks','../blocks',$m,'--pair','unique','../unique',$m)
$d = @('--pair','reuse','../reuse',$m,'--pair','blocks','../blocks',$m,'--pair','base',$c,$m)
$e = @('--pair','last','.',$m,'--pair','reuse','../reuse',$m,'--pair','blocks','../blocks',$m)
python $f @a @big --rounds 42 --output owners.csv
python $f @a @large --rounds 21 --output overflow.csv
python $f @d @big --rounds 42 --trace-gc --output reuse.csv
python $f @d @medium --rounds 30 --output medium.csv
python $f @e @big --rounds 36 --output retain.csv
python $f @e @large --rounds 21 --output capacity.csv
```

### Check the statistics

```python
import csv
from collections import defaultdict
from statistics import median, quantiles

groups = defaultdict(list)
with open("docs/_static/matlab-reference-blocks.csv", newline="") as samples:
    for row in csv.DictReader(samples):
        for metric in ("total_ms", "rpc_ms", "client_ms"):
            groups[row["trial"], row["variant"], metric].append(float(row[metric]))

for key, values in groups.items():
    p95 = quantiles(values, n=100, method="inclusive")[94]
    print(*key, len(values), f"{median(values):.3f}", f"{p95:.3f}")
```

### Repeat the memory probe

Save this snippet beside the client directories as `memory.py`.
Use the updated driver. Set `PYTHONPATH` to the chosen client's
`src` directory followed by the updated Serena root. Run
`python ../memory.py base 80` from the updated tree. Repeat for
each client and file count. The second call supplies the driver's
normal result after measurement.

```python
import gc
import sys
import tracemalloc
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts.compare_matlab_references import make_project, run_worker
from solidlsp.language_servers.matlab_navigation import MatlabAuthoritativeNavigation as Navigation

original = Navigation.resolve_references


def measure(self, target):
    gc.collect()
    tracemalloc.start()
    response = original(self, target)
    gc.collect()
    active, peak = tracemalloc.get_traced_memory()
    del response
    gc.collect()
    print(sys.argv[1], sys.argv[2], active, peak, tracemalloc.get_traced_memory()[0], file=sys.stderr)
    tracemalloc.stop()
    return original(self, target)


Navigation.resolve_references = measure
files = int(sys.argv[2])
with TemporaryDirectory() as tmp, redirect_stdout(StringIO()):
    root = Path(tmp).resolve() / "project"
    make_project(root, files, files, 64, False, 0, False, True)
    sys.stdin = StringIO("0\n")
    run_worker(root, Path("../MATLAB-language-server").resolve(), files, 64, "", False, 0, True, True, False, False)
```
