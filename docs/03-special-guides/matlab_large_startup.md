# Cold MATLAB startup and indexing in large workspaces

Grouping eligible functions cut median index time by **43.7%**
at 1,024 files and **65.0%** at 2,048 files. The first complete
symbol catalog arrived sooner in all six pairs. MATLAB readiness
varied widely. Neither launch switch gave a repeatable gain.
We kept the default MATLAB launch options.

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
| 2,048 | Start to ready | 12,208 | 20,201.5 | +65.5% | 0/2 |
| 2,048 | MATLAB calls | 32,838 | 11,358.5 | −65.4% | 2/2 |
| 2,048 | Workspace index | 33,270 | 11,641 | −65.0% | 2/2 |
| 2,048 | Start to full catalog | 45,774.5 | 32,193.5 | −29.7% | 2/2 |

Subtracting the times within each pair gives median index savings
of 9,758 ms and 21,629 ms respectively. The smallest savings were
7,717 ms and 20,644 ms. For the full catalog the median paired
savings were 10,465.5 ms and 13,581 ms. The smallest was 2,659 ms.

The number of MATLAB calls stayed at 11 and 21 respectively. The
new server grouped every file in these projects. For 2,048 files
the median time inside the MATLAB handler fell from 28,219.5 ms
to 7,327.5 ms. Across the three 1,024-file pairs with complete
handler timings, the time outside the handler increased by a
median of 455 ms. Sharing parser setup saved more time than that
increase cost.

These are small samples of short generated functions on one host.
Readiness ranged from 7,410 to 28,825 ms. Compare builds within a
trial. The samples do not establish how time scales with file count.
Projects with many scripts, classes or package files will use the
individual parser more often.

## Workloads and checks

The simple projects each use a single folder. Every file defines a
public function with assignments, arithmetic and a call to `sum`.
The optional mixed workload distributes 1,025 functions across 17 folders.
One quarter use six conditional blocks, a Unicode comment, varying
line endings and a UTF-8 BOM. Another quarter have a leading
comment and use the individual parser. The rest are simple
functions. Each MATLAB call carries up to 100 source texts. The
server groups up to 32 eligible functions inside the call.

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
directories. Workers ran in sequence. Launch order reversed in each
successive round. A cold launch used a new Node process, MATLAB
process and empty parse cache. Windows retained its file cache.
The host ran Windows 11 Pro, MATLAB R2026b, Node 26.15.1 and
Python 3.13.18 on an Intel Core Ultra 9 285H.

During the first 2,048-file candidate run we also launched a
diagnostic MATLAB process. This overlapped the session. A later
change restored empty cell dimensions in mixed function groups.
That first project contained only straight-line functions. Its
results had no mixed groups. We kept the measurement.
In the other pair the index took 33,275 ms on the baseline and
12,631 ms with grouping. The catalog arrived in 50,593 ms and
30,217 ms respectively.

The Windows connection stopped responding during the repeat runs.
The CSV contains the 12 sessions recovered from the benchmark output.
For the last baseline session in `medium`, we recovered all four
intervals in the table. The lookup, source, handler, first batch,
first handler, decode and outside-handler fields are unavailable.
We left those fields empty. We excluded the additional 2,048-file
pairs, the mixed layout and the saved-cache check because we could
not verify those outputs.

The language server passed 1,449 tests. The MATLAB parser comparison
and eight navigation checks passed. Serena's format and type checks
passed. The selected Serena tests had 363 passes, three skips and
one failure. The Node process exited with code 3221225477 during
initialization in
`test_runtime_matlab_outgoing_calls_consistency_and_attempt_budget`.
We could not verify the rerun. A separate Python test with a
simulated measurement function checked the 17-folder fixture,
file contents, order, CSV rows and cleanup. It supplied no timings.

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
```

Use these optional commands for the additional trials. They do
not contribute to the table.

```powershell
python $g --servers $new $base --files 1025 --folders 17 --workload mixed --cold-only --rounds 2 --matlab $matlab --output mixed.csv
python $g --servers $new --files 201 --workload branches --rounds 1 --matlab $matlab --output reuse.csv
python $g --servers $base $new --files 2048 --cold-only --rounds 2 --matlab $matlab --output repeat.csv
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
