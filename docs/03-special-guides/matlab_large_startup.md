# Cold MATLAB startup and indexing in large workspaces

See the [startup follow-up](matlab_ready.md) for launch to attachment with indexing disabled.

Grouping eligible functions cut median cold index time by **43.7%**
at 1,024 files and **64.7%** at 2,048 files. The mixed project
with 1,025 files in 17 folders took **31.1%** less time to index.
The first complete symbol catalog arrived sooner in all ten pairs.
MATLAB reached readiness sooner in three pairs. Neither launch
switch gave a repeatable gain. We kept the default launch options.

The [server study](https://github.com/etabrail/MATLAB-language-server/blob/8d48f7b90f69b6a4c8d4407e0ad523ba3b457d09/docs/large-workspace-indexing.md)
covers the launch trials, profiler results, parser experiments
and selection rules. The [previous study](matlab_cold_indexing.md)
used 200 functions. Here we compare server `84eac63` with
`8d48f7b` using the same client code from Serena `8e5a6240`.
Deploy the new server bundle and its MATLAB folder together.
The parser change causes a rebuild of older stored parses.

## Paired results

The table shows medians in milliseconds. Change compares the two
medians. A win means that the new build took less time in a pair.

| Files | Interval | Baseline | Grouped | Change | Wins |
| ---: | --- | ---: | ---: | ---: | ---: |
| 1,024 | Start to ready | 21,805 | 19,812 | −9.1% | 2/4 |
| 1,024 | MATLAB calls | 24,247 | 13,494 | −44.3% | 4/4 |
| 1,024 | Workspace index | 24,637.5 | 13,883 | −43.7% | 4/4 |
| 1,024 | Start to full catalog | 45,121.5 | 35,067.5 | −22.3% | 4/4 |
| 1,025 mixed | Start to ready | 5,768.5 | 6,857 | +18.9% | 1/2 |
| 1,025 mixed | MATLAB calls | 12,426.5 | 8,510.5 | −31.5% | 2/2 |
| 1,025 mixed | Workspace index | 12,591 | 8,675.5 | −31.1% | 2/2 |
| 1,025 mixed | Start to full catalog | 18,485 | 15,665.5 | −15.3% | 2/2 |
| 2,048 | Start to ready | 12,208 | 20,201.5 | +65.5% | 0/4 |
| 2,048 | MATLAB calls | 32,506 | 11,358.5 | −65.1% | 4/4 |
| 2,048 | Workspace index | 32,975 | 11,641 | −64.7% | 4/4 |
| 2,048 | Start to full catalog | 45,774.5 | 32,193.5 | −29.7% | 4/4 |

Each pair used a fresh process for each build. The table below
subtracts the grouped time from the baseline time within each
pair. A median of differences can differ from a difference
of medians. All times are in milliseconds.

| Files | Median index saving | Smallest index saving | Median catalog saving | Smallest catalog saving |
| ---: | ---: | ---: | ---: | ---: |
| 1,024 | 9,758 | 7,717 | 10,465.5 | 2,659 |
| 1,025 mixed | 3,915.5 | 3,060 | 2,819.5 | 330 |
| 2,048 | 18,924 | 10,157 | 9,282.5 | 6,786 |

### Where the time went

The number of MATLAB calls stayed at 11 for each smaller project
and 21 for the larger project. The server grouped every simple
file and 769 of the 1,025 mixed files. For 2,048 files the median
time inside the MATLAB handler fell from 27,858 ms to 7,327.5 ms.
For 1,024 files it fell from 21,369.5 ms to 9,894.5 ms. Time in
those MATLAB calls outside the handler increased in all four
1,024-file pairs. The median increase was 689 ms.

In the first mixed pair, the grouped build took 2,711 ms longer
to reach readiness. It saved 3,060 ms on the index. The full
catalog arrived only 330 ms sooner. This illustrates why the
driver measures the whole request.

These are small samples of short generated functions on one host.
Readiness ranged from 4,846 to 28,825 ms. Compare builds within a
pair. The samples do not establish how time scales with file count.
Projects with many scripts, classes or package files will use the
individual parser more often.

### Saved parses

A separate check started two fresh sessions of the grouped build
on the same 201 functions with six branches each. The empty cache
required three MATLAB calls. The server grouped 200 files and
parsed the last one individually. With the saved cache the server
indexed all 201 files with zero MATLAB parse calls. Both catalogs
matched the expected paths and symbols.

| Cache | Start to ready, ms | Index, ms | Start to full catalog, ms |
| --- | ---: | ---: | ---: |
| Empty | 6,236 | 3,766 | 10,035 |
| Saved | 6,079 | 45 | 6,157 |

This single check verifies reuse. We exclude it from the paired
comparison because both sessions used the same build.

## Workloads and checks

The simple projects each use a single folder. Every file defines a
public function with assignments, arithmetic and a call to `sum`.
The mixed workload distributes 1,025 functions across 17 folders.
Of these functions, 256 use six conditional blocks, a Unicode
comment, varying line endings and a UTF-8 BOM. Another 256 have
a leading comment and use the individual parser. The remaining
513 functions have no branches. Each MATLAB call carries up to
100 source texts. The server groups up to 32 eligible functions
inside the call.

The driver compared full symbol catalogs for every session.
A separate navigation trial checked 256 potential callers with
four targets and one to four hits. All eight queries returned
the same complete results from both servers. The server's MATLAB
comparison checked reconstructed fields against individual parses,
including file-relative ranges, declarations and conditionals.

Windows retained a handle to the project directory after all
comparisons in `medium` and the navigation check. Both commands
exited during cleanup. All rows had been written and the result
checks had passed. We removed the folders after release and
increased the shared benchmark cleanup limit from 10 to 30 s.
A child process held a test directory open for 12 s. Cleanup
finished after 12.18 s. Cleanup stays outside the timed interval.

## Measurement boundaries

The driver used the same Serena adapter for both servers. It
started its clock before constructing the adapter. It stopped
after a workspace symbol request returned to Python. It checked
complete coverage, every relative path and the expected public
symbol for each file. It also checked index counts and cold or
saved parse counts. It excluded fixture creation, result checks
and shutdown.

- `ready_ms` covers adapter construction, server launch and MATLAB
  readiness. `launch_ms` and `connection_ms` are timestamps on the
  same clock. The difference measures launch to connection file.
- `index_ms` is the server's workspace index timer. It includes
  discovery, parsing, committing results and cache work. It can
  overlap startup.
- `first_ms` measures the full interval to the first catalog.
  Reducing indexing time can help even when readiness takes longer.
- `matlab_ms` sums MATLAB calls. `handler_ms` measures work inside
  the MATLAB handler. The difference includes scheduling and
  transport. `first_batch_ms` and `first_handler_ms` isolate the
  first of these calls.
- `grouped` counts physical files in successful groups. A blank
  means the baseline did not report this counter. Batch counts
  refer to calls from the server to MATLAB. Each call can parse
  several groups and individual documents.

Each pair used the same generated files and two separate data
directories. Workers ran in sequence. Each build ran first in half
of the pairs for each project. A cold launch used a new Node
process, MATLAB process and empty parse cache. We did not flush
the Windows file cache.
The host ran Windows 11 Pro, MATLAB R2026b, Node 26.15.1 and
Python 3.13.18 on an Intel Core Ultra 9 285H.

During the first 2,048-file candidate run we also launched a
diagnostic MATLAB process. This overlapped the session. A later
change restored empty cell dimensions in mixed function groups.
That first project contained only straight-line functions. Its
results had no mixed groups. We kept the measurement.

The workstation restarted after one complete pair in `repeat`.
We recovered both rows from disk and ran the reverse order as
`resume`. One pair ran entirely before the restart and the other
entirely after it. The four 2,048-file pairs comprise both rounds
of `large`, one of `repeat` and one of `resume`. The 2,048-file
index savings were 22,614, 20,644, 17,204 and 10,157 ms in that
order. Excluding the overlapping diagnostic run leaves three wins
for both the index and the full catalog.

The `medium` trial ran before the restart. The `mixed` and
`reuse` trials ran after it. Launch times changed substantially.
We cannot isolate the effect of the folder layout by comparing
those absolute times. We verified all 12 previously reported rows
against the original files and restored the missing component
timings for the last `medium` baseline. The combined CSV contains
20 cold sessions and the two cache checks.

## Validation

The language server passed 1,449 tests. The MATLAB parser comparison
and eight navigation checks passed. Serena's format and type checks
passed. The first selected Serena run had 363 passes, three skips
and one failure. The Node process exited with code 3221225477 during
initialization in
`test_runtime_matlab_outgoing_calls_consistency_and_attempt_budget`.
The same selection passed after the restart, including that test.
It had 364 passes and three skips. The cause of the first exit
remains unknown.

A separate Python test with a simulated measurement function
checked the 17-folder fixture, file contents, order, CSV rows
and cleanup. It supplied no timings.

## Reproduction

Use the updated Serena checkout and its Python environment. Put
the baseline server at `../base-MATLAB-language-server` and the
updated server at `../MATLAB-language-server`. Install dependencies
in both checkouts. Each server needs its own MATLAB folder next
to the output directory. Run these commands from Serena.

```powershell
$g = 'scripts/benchmark_matlab_startup.py'
$base = '../base-MATLAB-language-server/out/index.js'
$new = '../MATLAB-language-server/out/index.js'
$matlab = 'C:\Program Files\MATLAB\R2026b'
npm.cmd --prefix ../base-MATLAB-language-server run package
npm.cmd --prefix ../MATLAB-language-server run package
python $g --servers $new $base --files 2048 --cold-only --rounds 2 --matlab $matlab --output large.csv
python $g --servers $base $new --files 1024 --cold-only --rounds 4 --matlab $matlab --output medium.csv
python $g --servers $base $new --files 2048 --cold-only --rounds 1 --matlab $matlab --output repeat.csv
python $g --servers $new $base --files 1025 --folders 17 --workload mixed --cold-only --rounds 2 --matlab $matlab --output mixed.csv
python $g --servers $new $base --files 2048 --cold-only --rounds 1 --matlab $matlab --output resume.csv
python $g --servers $new --files 201 --workload branches --rounds 1 --matlab $matlab --output reuse.csv
```

The [session data](../_static/matlab-large-startup.csv) use the
output stem as `trial`. The `server` column gives the one-based
argument number. The `position` column gives the actual server
position within the round. Use `build` to combine trials. Pair by
trial and round. Keep the saved-cache check separate.

For the navigation comparison, use the baseline Serena checkout
at `../base-serena`. This command compares all returned sites,
owners and coverage across the builds in two fresh MATLAB sessions.

```powershell
python scripts/compare_matlab_references.py --pair base ../base-serena ../base-MATLAB-language-server --pair new . ../MATLAB-language-server --files 256 --sweep --warmups 0 --rounds 8 --matlab $matlab --output navigation.csv
```
