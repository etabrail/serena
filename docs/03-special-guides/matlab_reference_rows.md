# MATLAB reference entity rows

See [MATLAB navigation across sibling files](matlab_sibling_lookups.md) for the cost of workspace path checks.

With 128 caller files in MATLAB R2026b, the final pair cut median
repeat latency **13.3%**, from **12.252 to 10.628 ms**. It won 259
of 288 repeat rounds. First visits to a name took 8.7% less time.
With only one caller, first visits took 0.094 ms longer. Choose the
workload closest to your project when estimating the benefit.

## Final comparison

Compare server `9983ce3` and Serena `bb10a5aa` with server `60998c4`
and Serena `3de3fe5b`. Each cell shows baseline / updated times in ms.
The table pools individual requests across launches. RPC and client
medians need not sum to the total median.
See the [final requests](../_static/matlab-entity-validation.csv)
and the [exploratory requests](../_static/matlab-entity-searches.csv).

| Workload | Phase | Median | p95 | RPC median | Client median | Wins |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| Live 128 | First | 19.513 / 17.819 | 27.524 / 25.591 | 12.329 / 11.973 | 7.038 / 5.959 | 108/128 |
| Live 128 | Repeat | 12.252 / 10.628 | 15.191 / 12.926 | 5.570 / 5.105 | 6.523 / 5.380 | 259/288 |
| Indexed 128 | First | 9.274 / 8.657 | 12.866 / 11.980 | 4.361 / 4.113 | 4.843 / 4.297 | 85/128 |
| Indexed 128 | Repeat | 10.716 / 9.253 | 13.445 / 11.380 | 4.354 / 4.173 | 6.251 / 5.142 | 185/288 |
| Indexed 256 | First | 16.272 / 13.357 | 25.112 / 19.594 | 7.863 / 6.624 | 7.998 / 6.291 | 55/64 |
| Indexed 256 | Repeat | 17.851 / 15.061 | 20.173 / 17.928 | 8.058 / 6.957 | 9.529 / 7.858 | 128/144 |
| One caller | First | 1.986 / 2.080 | 2.756 / 2.722 | 1.093 / 1.184 | 0.883 / 0.869 | 33/64 |
| One caller | Repeat | 1.794 / 1.791 | 2.759 / 2.792 | 0.964 / 0.980 | 0.829 / 0.818 | 73/144 |
| 2,048 sites | Repeat | 9.593 / 8.801 | 15.212 / 15.478 | 6.098 / 5.808 | 3.265 / 3.080 | 56/96 |

We ran the live and indexed 128-caller cases twice more because the first
two live launches improved repeat time by 17.7%, while the indexed
median rose 1.7%. The second pair improved these medians by 11.7% and
13.1%. All four live sessions per build contribute to the table. The
live repeat medians by launch were 13.173 / 10.917, 10.837 / 9.618,
11.943 / 10.762 and 12.181 / 10.638 ms. Results depend on the session.
For the dense case, the median fell 8.3% while p95 rose 0.266 ms.

### Repeat the final comparison

Use the four checkouts and interpreter described below. Build both
servers with `npm.cmd run package` in their respective directories.
Run from the parent directory. Each live worker starts its own MATLAB
session. Rotate the first request between workers each round.

```powershell
$driver = 'client/scripts/compare_matlab_references.py'
$base = @('--pair','base','client-base','server-base')
$new = @('--pair','new','client','server')
$work = @('--files',128,'--callers',128,'--stream',36,'--rounds',104,'--include-warmups')
$live = @('--matlab','C:\Program Files\MATLAB\R2026b','--interleave-live')
python $driver @base @new @work @live --output liveA.csv
python $driver @new @base @work @live --output liveB.csv
python $driver @new @base @work @live --output liveC.csv
python $driver @base @new @work @live --output liveD.csv
```

Omit `@live` for the indexed 128-caller runs (`narrow`). For the other
cases use orders A and B. For `wide` use 256 callers with the shuffled
order and varied columns below. For `few` keep 128 files and set
`--callers 1 --spread`. For `dense` replace the work arguments with
`--files 64 --callers 32 --sites 64 --rounds 48 --include-warmups`.
The 2,048 sites in that case belong to 32 callers.

All 1,400 final pairs, including warmups, returned equal results.
A separate run paired both clients with both servers in all four
combinations. The driver compared 16 replies per combination using
32 files, 16 callers, two sites per name and eight names. All agreed.
The Serena MATLAB selection had 1,154 passes and three skips. Two
safe-delete cases did not apply. The third skip concerned Scala. Five
additional live tests passed for references, edits, diagnostics,
synchronization and test impact.

## Exploratory results

A reference search can reach hundreds of files with one call in each.
Many searches return the same physical owners with different call sites.
With 256 callers, sending flat records and reusing decoded metadata cut
median repeat time **12.1%**, from 21.334 to 18.746 ms. The pair won 110
of 144 repeat rounds. A 1,200-caller trial exposed a cache eviction cost.
Limiting reuse to the beginning of the result cut the repeat median
**13.2%** against a fresh baseline, with a higher p95 on first visits.

These measurements cover the indexed provider and Serena over stdio.
They do not establish MATLAB startup time or interactive latency in an
arbitrary project. The [previous study](matlab_owner_searches.md)
covers physical owner selection. The
[server measurements](https://github.com/etabrail/MATLAB-language-server/blob/perf/paired-queries-1229/docs/reference-entity-rows.md)
isolate encoding costs.

## Where the time went

An initial 128-caller run took 10.100 ms for the median first visit and
9.243 ms for a repeat. We then profiled 108 requests with 256 callers
using cProfile. The decoder took 2.160 s cumulatively. Its file parser
accounted for 1.155 s, including 0.509 s for 27,756 entities. The 55,512
range conversions accounted for 0.305 s of the entity time. These
intervals overlap. We excluded profiling from the comparisons below.

## Paired trials on Windows

The baseline used Serena `bb10a5aa` and server `9983ce3`. A worker ran
Python 3.13.18 and Node 26.15.1. The driver created a new project for
each launch pair. Both workers saw the same files. Each worker used the
real navigation provider with a fixed path map. The clock covered
`resolve_references` after target capture. RPC includes transfer and JSON.
Client time is total time minus RPC time for each request.

The driver compared the complete result representations outside the
timer. It also checked the target, coverage, site order, physical owners
and positions. All reported pairs agreed. Each cell gives the baseline
and trial medians in ms. Wins compare the same repeat round. The
[trial summary](../_static/matlab-entity-trials.csv) includes inclusive
p95, visit counts and component medians. Each trial has its own baseline.

| Trial | Callers | First visit | Repeat | Repeat p95 | Repeat wins |
| --- | ---: | ---: | ---: | ---: | ---: |
| keys | 256 | 19.364 / 20.889 | 22.659 / 21.795 | 31.348 / 28.537 | 178/288 |
| flat | 128 | 9.829 / 9.275 | 13.308 / 13.127 | 20.730 / 20.430 | 71/144 |
| raw | 256 | 22.129 / 22.722 | 24.615 / 23.136 | 33.280 / 32.244 | 88/144 |
| cache | 128 | 10.143 / 9.882 | 12.145 / 10.883 | 16.305 / 13.524 | 106/144 |
| reuse | 256 | 17.641 / 16.066 | 21.334 / 18.746 | 28.548 / 23.827 | 110/144 |
| overflow | 1,200 | 79.680 / 77.950 | 83.538 / 82.443 | 107.229 / 147.447 | 14/24 |
| prefix | 1,200 | 86.056 / 82.167 | 97.565 / 84.724 | 145.592 / 135.924 | 40/48 |

### Decisions

1. **Reject server key reuse.** The `keys` trial kept the normalized
   file key with the cached URI. Repeat medians fell 3.8%, but first
   visits rose 7.9%. Each build won half the first visits.
2. **Measure compact records alone.** In `flat` and `raw`, the server
   sent all entity fields in a 17-element row. Serena rebuilt each
   object and applied the existing validation rules. With 256 callers,
   repeat RPC fell from 12.670 to 10.902 ms. Client time rose from
   11.213 to 11.676 ms. At 128 callers the total gain was small.
3. **Reuse the immutable value.** In `cache` and `reuse`, look up
   the entire typed row, method and position in a 1,024-entry LRU
   cache. Entries have no URI, source, body or admission decision.
   For 256 callers, repeat client time fell from 10.710 to 9.349 ms.
   The first visit to a name can reuse its callers from another search.
4. **Exceed capacity.** With 1,200 callers the next pass evicted
   entries before it could reuse them. Repeat client time rose from
   43.985 to 45.255 ms. Repeat p95 rose 37.5% across 24 pairs.
5. **Keep the first 1,024 rows.** Decode later rows without inserting
   them. This left repeat client time at 40.300 ms against 46.656 ms.
   First-visit p95 rose from 112.503 to 121.378 ms. We retained the
   limit and registered each entity during parsing. This counts a file
   with multiple owners one entity at a time. The Windows trials above
   had one entity per file. They preceded the single-pass registration
   change.

Protocol 56 still uses object entities unless both peers agree to
`matlabReferenceRuns` and `matlabReferenceEntityRows`. The session selects
one format. Every response still binds current source revisions, checks
owner links within each file and applies project policy before exposing
an entity. A changed name, range or role requires the current metadata.

## Reproduce the indexed searches

Use four sibling checkouts. Keep both servers on the same dependencies.
Run from the parent directory with the Serena development interpreter.

```powershell
$driver = 'client/scripts/compare_matlab_references.py'
$base = @('--pair','base','client-base','server-base')
$new = @('--pair','new','client','server')
$work = @('--files',256,'--callers',256,'--stream',36,'--rounds',104,
          '--include-warmups','--vary-columns','--shuffle-seed',29)
python $driver @base @new @work --output A.csv
python $driver @new @base @work --output B.csv
```

For 128 callers set both counts to 128 and omit the last two options
including the seed value. For 1,200 callers use both counts of 1,200,
12 names and 20 rounds. Use fixed columns and natural name order there.
Run A then B for each trial. For `keys` and `prefix` also run B then A.
Alternate the first worker to answer each round. Exclude the four
warmups numbered −3 through 0. The next 32 or 8 names are first visits.
The remaining 72 or 12 requests are repeats. Pool observations by phase
and variant. Rounds share process state. They are descriptive samples.

For `keys` use the baseline client and the server experiment described
in the linked study. For `flat` and `raw` call the row expander directly
for every entity. For `cache`, `reuse` and `overflow` send all rows through
the cache. For `prefix` limit cache access as above.

## Isolate decoding and memory

We replayed server output with the final file decoder on Linux and
Python 3.12.16. The timer covered JSON loading and construction of
`MatlabNavigationFiles`. It excluded transport, project admission and
occurrence binding. The isolated runner supplied stand-ins for unused
imports. The source table, entity validation, URI conversion, navigation
ranges and run decoder used project code.

Each file had one 10-character function name, one definition and one
site. Each pair used the same revisions, IDs and positions. A second
workload changed the six-letter name prefix in every file name, URI and
entity each round. Both formats produced equal groups in every pair.
After five warmups we alternated order for 40 pairs. Each cell gives
the median in ms for object entities / entity rows. See the
[replay samples](../_static/matlab-entity-replay.csv).

| Files | Stable owners | Changed owners | Stable wins | Changed wins |
| ---: | ---: | ---: | ---: | ---: |
| 128 | 3.699 / 2.295 | 4.608 / 4.861 | 32 | 19 |
| 256 | 6.646 / 3.611 | 8.974 / 8.562 | 37 | 22 |
| 1,200 | 39.172 / 24.732 | 52.917 / 50.266 | 38 | 25 |
| 2,048 | 67.433 / 53.647 | 90.639 / 90.028 | 35 | 20 |

Frequent changes removed most of the gain. At 128 files with changes,
p95 grew from 8.038 to 17.413 ms. At 256 files with stable owners,
p95 rose from 15.054 to 18.052 ms despite a lower median.

**Rejected alternative.** We also tried constructing both entity ranges
through the run decoder on cache misses. We kept integer checks and
selection containment. For 1,200 changed owners this reduced the median
from 56.825 to 49.709 ms but won only 21 of 40 pairs. For 128 stable
owners the median rose from 1.462 to 1.498 ms. We kept the common entity
validator. See the [direct decoding trial](../_static/matlab-entity-direct.csv).

**Retained memory.** We primed the URI and coordinate caches, cleared
the entity cache and ran a separate decode under tracemalloc. We
dropped the response and collected garbage. Clearing the entity cache
and collecting again released 115,694 bytes at 128 callers, 231,414
bytes at 256 and 925,735 bytes at both 1,200 and 2,048. Longer names can
cost more. The limit bounds the count of records. These
[memory readings](../_static/matlab-entity-memory.csv) measure traced
Python allocations only.

## Verification

An isolated round trip used the production TypeScript encoder and
Python file decoder. It covered all four flag combinations, session
reset, all three formats, four entity kinds, a change of metadata,
an unresolved owner and 137 ordered sites. The run included a block
longer than 64 sites. A separate comparison with the baseline decoder
matched 10,092 owner links per format across 18 cases. It included
1,025 owners in one file and 1,200 files with one owner each.

Serena passed Ruff and both project type checks on Windows. The
2,048-file replay ran separately on Linux. An interrupted Windows
comparison with 2,048 callers contributes no timings.
