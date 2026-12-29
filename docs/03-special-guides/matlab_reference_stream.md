# First and repeat MATLAB reference searches

A search for a new function with 32 callers took **18.764 ms**
at the median. The previous pair took **92.376 ms**. The update
won all 72 paired first visits. The effect depended on reuse.
On the second pass the median rose by 0.406 ms. With 128 callers
both passes improved.

The [server study](https://github.com/etabrail/MATLAB-language-server/blob/cf14329037161b2dce1b38e3c3f3aa851ff35354/docs/reference-batches.md)
separates early reply delivery from grouping repeated names.
The [request samples](../_static/matlab-reference-stream.csv)
include the server pilots and the client trials below.
The baseline used Serena `31a74b09` and server `f3fb699`.
The update used this Serena revision and server `cf14329`.
Both pairs used protocol 56.

The [follow-up](matlab_repeat_searches.md) repeats the 32-caller
comparison and measures the cost of storing URI keys.

## Live results

The driver alternated which worker went first every round. It
repeated the 32 and 128 caller comparisons with reversed launch
order. The table pools individual requests by workload and pass.
Times show median / inclusive p95 in ms. A win means the update
took less time within the same round.

| Callers | Pass | Baseline | Updated | Wins |
| ---: | --- | ---: | ---: | ---: |
| 1 | New | 80.178 / 92.598 | 11.064 / 17.742 | 32/32 |
| 1 | Repeat | 4.626 / 5.361 | 4.634 / 5.585 | 19/36 |
| 32 | New | 92.376 / 98.166 | 18.764 / 24.218 | 72/72 |
| 32 | Repeat | 8.781 / 11.768 | 9.187 / 11.620 | 35/80 |
| 128 | New | 109.023 / 120.510 | 35.566 / 42.332 | 64/64 |
| 128 | Repeat | 23.491 / 30.618 | 21.162 / 26.960 | 54/72 |

The median first visit fell 79.7% with 32 callers and 67.4%
with 128. The paired median savings were 72.657 and 73.634 ms.
Each launch order improved at both sizes. All 168 baseline first
visits exceeded 50 ms. Only one updated first visit did.

| Trial | First worker | New target, baseline / updated median | Repeat, baseline / updated median |
| --- | --- | ---: | ---: |
| `liveA` | Baseline | 89.800 / 15.755 | 8.689 / 8.563 |
| `liveB` | Updated | 93.521 / 20.010 | 8.856 / 9.693 |
| `wide` | Updated | 109.093 / 35.487 | 23.788 / 21.483 |
| `wideR` | Baseline | 108.717 / 35.594 | 19.180 / 18.388 |

The first pass saved most of its time inside the RPC. With 32
callers the median RPC fell from 88.100 to 14.485. Median client
time fell from 4.179 to 4.070. On repeats the RPC rose from 4.873
to 5.306 and the client fell from 3.905 to 3.764. With 128 callers
the median client cost fell from 13.150 to 11.198 on first visits
and from 11.566 to 9.454 on repeats. These are separate medians.

### Consecutive requests in one worker

Alternating workers gives MATLAB time to finish the regular reply
before the next request. In `solo` we ran the updated worker to
completion and then the baseline. We kept this run separate.
With 32 callers, first visits fell from **93.759 / 96.608 to
28.394 / 70.820**. Ten of the 36 updated first visits exceeded
50 ms. All 36 were faster than their baseline counterparts.
Repeats took 10.154 / 11.965 before and 9.979 / 12.234 after.
A single launch per version cannot separate run order from
scheduling or machine load.

## What the driver measured

We used Windows 11 on an Intel Core Ultra 9 285H with Python
3.13.18, Node 26.15.1 and MATLAB R2026b. Each worker used a
separate Python process and server. Each live worker also had
its own MATLAB session. They shared a generated local project.

The new `--stream N` mode creates N public functions. Each selected
caller calls each target once in order. Four warmups visit the last
four functions. The first N minus four measured searches visit new
names. The next N repeat the warmup and measured names. The
32-caller case uses 40 targets. The other live cases use 36.
The one-caller control spreads one hit over 128 ordinary files.

We timed `resolve_references` after source capture. The RPC includes
stdio, server processing and JSON. Client time is total minus RPC.
We excluded startup, initial indexing and comparison work. Each
worker checked the target, complete coverage, owner names, order
and start coordinates. The driver compared the full result
representations for every target across workers and passes.
All matched. Repetitions share state within a session. The timings
do not predict startup cost or a typical mix of user projects.

## Isolate the client

A Python profile on the indexed harness with 128 callers included
four warmups and 16 measured requests. Source decoding used 93 ms
of 375 ms spent decoding reference replies. URI conversion used
61 ms across the profile. We excluded profiler timings from the
request samples.

1. **Cache only the path.** We kept the authority cache and added
   a second cache of decoded paths. At 128 callers the median first
   pass fell from 22.746 to 16.990 ms. At 256 it rose from 27.737
   to 32.880. These workers used the same server code but separate
   processes. Their RPCs also differed. We dropped the second cache.
2. **Store the path and comparison key with the authority.**
   We reused the existing 4,096-entry limit. The immutable record
   contains only lexical data. On Windows the cache accepts local
   drive paths, including encoded drive separators. Other Windows
   paths use the uncached parser. Every response still binds the
   current revision, checks file existence and applies project rules.

These indexed trials used the baseline server harness. They
excluded live MATLAB resolution. The time columns show first-pass
medians in ms for the full request. The results varied with
process order, especially for 256 callers.

| Trial | Callers | First worker | Baseline | Candidate | Candidate wins |
| --- | ---: | --- | ---: | ---: | ---: |
| `pathsmall` | 32 | Base | 8.046 | 7.123 | 25/36 |
| `paths` | 128 | Base | 22.746 | 16.990 | 32/32 |
| `pathwide` | 256 | Path | 27.737 | 32.880 | 1/20 |
| `uri32` | 32 | Combined | 7.022 | 7.481 | 12/36 |
| `uri128` | 128 | Base | 15.442 | 12.332 | 28/32 |
| `uriA` | 256 | Base | 34.450 | 22.814 | 31/32 |
| `uriB` | 256 | Combined | 24.087 | 26.446 | 14/32 |

### What does the cache cost?

We compared `checked_file_key` in one Python process to remove
server and process differences. Both versions received the same
absolute URIs with spaces and Unicode. We alternated the first
version and compared every returned key. The [key samples](../_static/matlab-uri-keys.csv)
include four warmups per case. The table uses the next 24 pairs.
Each time covers the entire list of keys.

| URIs | Access | Baseline | Updated | Wins |
| ---: | --- | ---: | ---: | ---: |
| 32 | Repeated | 0.292 / 0.395 | 0.017 / 0.025 | 24/24 |
| 128 | Repeated | 1.026 / 1.208 | 0.056 / 0.076 | 24/24 |
| 256 | Repeated | 2.395 / 2.791 | 0.100 / 0.118 | 24/24 |
| 256 | Fresh | 3.379 / 4.668 | 3.557 / 4.494 | 4/24 |
| 4,352 | Repeated | 95.004 / 138.380 | 98.429 / 154.894 | 5/24 |

Fresh keys cost 5.3% more at the median. Cycling through more
than 4,096 names in the same order evicts the previous keys before
reuse. This cost 3.6% more. We kept the combined cache for
repeated requests over the same files.

**Memory correction.** The original 1,050,673 and 6,532,432 byte
readings included test path construction. Python could grow its
interned string table during the second measurement. Use the
[isolated measurements](matlab_repeat_searches.md#retained-memory)
to compare the cache designs.

## Reproduce the study

Use the updated Serena root and its Python environment. Set
`$baseClient`, `$old` and `$new` to absolute paths for the baseline
Serena checkout and the two server checkouts. Install the Node
dependencies in both servers. Keep Python assertions enabled.

```powershell
npm.cmd --prefix $old run package
npm.cmd --prefix $new run package
$matlab = 'C:\Program Files\MATLAB\R2026b'
$driver = 'scripts/compare_matlab_references.py'
$base = @('--pair','base',$baseClient,$old)
$updated = @('--pair','new','.',$new)
$ab = $base + $updated
$ba = $updated + $base
$live = @('--matlab',$matlab,'--interleave-live')
$small = @('--files',32,'--callers',32,'--stream',40,'--rounds',76)
$wide = @('--files',128,'--callers',128,'--stream',36,'--rounds',68)
python $driver @ab @small @live --output liveA.csv
python $driver @ba @small @live --output liveB.csv
python $driver @ba @wide @live --output wide.csv
python $driver @ab @wide @live --output wideR.csv
python $driver @ab @live --files 128 --callers 1 --spread --stream 36 --rounds 68 --output one.csv
python scripts/compare_matlab_uri_keys.py --baseline $baseClient --output keys.csv
python $driver @ba @small --matlab $matlab --output solo.csv
```

For `base`, supply only `@base @small @live`. For `local`, follow
`@base` with the delivery-only server and baseline client. For
`split`, use the new server followed by delivery only, both with
the baseline client and `@wide @live`. An initial `split` launch
started before the bundle existed. It produced no observations.
We ran it again after the build completed.

For the indexed client trials, use `$old` for both workers and
omit `@live`. Use the order above. The 256-caller trials set both
`--files` and `--callers` to 256. Use 24 targets and 44 rounds for
`pathwide`, or 36 targets and 68 rounds for `uriA` and `uriB`.
The path-only pilot used the baseline authority check plus a
separate 4,096-entry LRU around `PathUtils.uri_to_path` during
source decoding. It used the same absolute-path rule.

The merged file adds `trial` and `pass` and fills an absent
`spread` flag with zero. The first pass ends after `targets - 4`
rounds. In the paired runs `position` gives the request order.
In `solo` it gives the launch order. The following calculation
reproduces the 32-caller first-pass results.

```python
import csv
from statistics import median, quantiles

with open("docs/_static/matlab-reference-stream.csv") as f:
    rows = [r for r in csv.DictReader(f) if r["trial"] in ("liveA", "liveB") and r["pass"] == "new"]
times = {}
for version in ("base", "new"):
    pairs = {(r["trial"], r["round"]): float(r["total_ms"]) for r in rows if r["variant"] == version}
    times[version] = pairs
    print(version, len(pairs), median(pairs.values()), quantiles(pairs.values(), n=20, method="inclusive")[-1])
print(sum(times["new"][k] < t for k, t in times["base"].items()))
```

## Verification

Ruff and both type checks passed. The focused Python run passed 380
tests. It skipped two safe-delete cases because those refusals cannot
contain collisions. All three selected live tests passed. Pytest also
reported one collection skip. The live server bundle resolved
`bundleProbe.m` on protocol 56.

The first compatibility check exposed a missing default when
`--stream` was absent. We set it to zero. All timed streams passed
an explicit count. We compared both pairs for eight rounds each
with the default repeat mode, `--alternate`, `--sweep`, `--impact`
and `--stream 6 --vary-columns`. All results matched with 16 files,
four callers and two sites per caller.

```powershell
$env:MATLAB_PATH = $matlab
$env:SERENA_TEST_MATLAB_SERVER_SCRIPT = Join-Path $new 'out/index.js'
uv run poe lint
uv run poe type-check
$tests = 'test/solidlsp/matlab'
uv run python -m pytest -q -rs "$tests/test_matlab_adapter.py" "$tests/test_matlab_requests.py" "$tests/test_matlab_external_targets.py" "$tests/test_matlab_navigation_contract.py" "$tests/test_matlab_target_revision_contract.py"
uv run poe test -m matlab -k "matlab_first_lookups or matlab_path_across_edits or cross_file_references_diagnostics_and_live_sync"
```
