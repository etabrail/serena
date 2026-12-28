# Faster MATLAB workspace queries

See [workspace symbol queries after indexing](matlab_symbol_admission.md) for live trials with shared directory listings.

See [MATLAB reference request performance](matlab_reference_performance.md) for searches across callers.

The median time to return all 512 qualified functions fell from
**134.80 to 69.96 ms**. A lookup after one file changed fell from
**10.90 to 4.53 ms**. Each improved in all 32 pairs. With a running
MATLAB session and 200 indexed files the full response took **43.4%
less time** when only the client changed.

These tests measure queries against an existing index. They exclude
MATLAB startup, initial parsing, body reads and rendering. See the
[cold indexing study](matlab_cold_indexing.md) for those startup costs.

## Confirmation

The control used Serena `1711462f` and MATLAB-language-server `4f90181`.
The host ran Windows on an Intel Core Ultra 9 285H with Python 3.13.18,
Node 26.15.1 and MATLAB R2026b. Each cell gives median / inclusive p95
in ms. Wins count matched rounds with a lower elapsed time.

| Files | Query | Previous | New | Wins |
| ---: | --- | ---: | ---: | ---: |
| 8 | All | 1.990 / 3.674 | 1.633 / 2.592 | 28/32 |
| 32 | All | 5.965 / 9.842 | 5.504 / 7.963 | 20/32 |
| 512 | After one change | 10.900 / 16.243 | 4.532 / 7.655 | 32/32 |
| 512 | Warm exact | 2.007 / 3.804 | 1.699 / 3.181 | 23/32 |
| 512 | All | 134.799 / 160.326 | 69.956 / 78.344 | 32/32 |
| 512 | Client portion of all | 128.104 / 152.389 | 66.269 / 74.329 | 32/32 |
| 512 | Catalog replay | 15.340 / 19.197 | 12.349 / 15.409 | 27/32 |
| 512 nested | After one change | 13.254 / 19.745 | 4.439 / 6.476 | 24/24 |
| 512 nested | All | 153.691 / 178.086 | 84.700 / 92.537 | 24/24 |

The simple layout uses one package per file. The nested layout adds two
outer packages and a path with spaces and an accented character.
Each worker used the same folder and an independent Node process.
We rotated the first worker each round. We discarded four warmups.
One round commits a new parse of a fixture, looks up that function,
looks up another function and requests every symbol. The timers start
after the commit. The driver compares all three result representations
across workers after each round. Every result matched.

The [comparison CSV](../_static/matlab-symbol-comparisons.csv) includes
the request times, execution position and workload. The client interval
subtracts the stdio exchange, including JSON conversion. Catalog replay
decodes the same payload separately before project admission. These
intervals overlap. Do not add them.

## Separating server and client work

We crossed the two server versions with both client versions. Each
combination ran 24 times on 512 packages. Times are medians in ms.

| Variant | After one change | Warm exact | All |
| --- | ---: | ---: | ---: |
| base | 10.799 | 1.943 | 137.424 |
| server only | 4.808 | 1.944 | 139.242 |
| client only | 10.857 | 1.787 | 72.060 |
| both | 4.845 | 1.905 | 76.636 |

The [server study](https://github.com/etabrail/MATLAB-language-server/blob/main/docs/workspace-symbol-rebuilds.md)
measures declaration reuse and its memory cost. It explains most of
the first lookup gain. The full catalog spends most of its time in
Serena. The combined pair took 4.58 ms longer than the client-only
pair for all symbols in this run. Warm exact gains varied between runs.

Two source-harness tests failed at provider initialization outside the
server directory. The server now initializes the catalog in its constructor.
Both tests passed on rerun. We repeated the 512-file comparison after
this setup fix. The first lookup fell from 11.000 to 4.680 ms in the
median and improved in 15 of 16 pairs. The full response fell from
139.766 to 74.062 ms and improved in all 16 pairs. Catalog replay p95
rose from 20.726 to 26.089 ms in this shorter repeat.

## Trials and decisions

A separate cProfile run covered four warmups and eight measured rounds
on 512 packages. File admission used 2.564 s of 3.209 s in response
decoding. Windows made 12,612 final-path calls across the profiled run.
The ignore check used 0.502 s. Profiling adds overhead. We disabled it
for every comparison below.

The [trial CSV](../_static/matlab-symbol-trials.csv) uses
`server:client` labels. Compare rows within a trial. The machine's speed
varied between runs. Server variants are defined in the server study.

1. **Reduce file and path work.** In the 12-round pilot the baseline
   took 186.711 ms for all symbols. Reading the file type once (`stat`)
   took 175.452 ms and won only six rounds. Reusing a direct workspace
   match and slicing a matching root prefix (`scope`) took 174.222 ms.
   Also caching URI syntax checks (`lex`) took 154.581 ms. We kept
   the direct folder match. We retained the standard relative path
   conversion for aliases and other path forms.
2. **Overlap Windows lookups.** In the 16-round second pilot, `lex`
   took 147.036 ms. A four-thread prefetch (`pool`) took 81.186 ms.
   It did extra URI work. We replaced it with ordered batches after
   checking the authority and scope of each path. Reusing decoded paths
   without threads (`reuse`) took 111.879 ms. Adding a single file type
   read (`combo`) raised this to 118.207 ms. Both pilots changed the
   server too. We tested the client changes separately.
3. **Measure concurrency.** Each cell below gives the median full
   request time in ms over 16 rounds. All workers used the same server.
   Four threads won 10/16 rounds against sequential resolution at 16
   files and 16/16 at 32. We chose four threads starting at 32 files.
   Eight threads saved 2.188 ms at 512 and lost 0.855 ms at 32.

| Files | Sequential | Two | Four | Eight |
| ---: | ---: | ---: | ---: | ---: |
| 16 | 6.087 | 5.452 | 5.427 | 5.843 |
| 32 | 11.209 | 9.690 | 7.670 | 8.525 |
| 64 | 24.430 | 21.194 | 14.757 | 14.444 |
| 512 | 136.949 | 120.602 | 112.293 | 110.105 |

The 20-round `isolate` trial used 512 files. Sequential resolution
(`serial`) took 125.858 ms. Four threads with the same path operations
(`lean`) took 99.500 ms. The earlier `w4` trial code used Path.resolve
and cached URI checks. It took 112.733 ms. Reusing the decoded path
with cached checks and os.path.realpath (`pathreuse`) took 91.944 ms.
Adding a single file type read (`stat4`) took 82.710 ms.

We tested the final two choices over 24 rounds with one server version.
All variants already used four threads and kept the decoded source
path for one response. The combined change won 20 of 24 rounds.

| Client in choice trial | All, ms | Catalog replay, ms |
| --- | ---: | ---: |
| current | 87.739 | 17.001 |
| mode | 83.620 | 18.130 |
| validate | 81.691 | 13.058 |
| modevalidate | 79.283 | 12.619 |

The common ignore check reads one file type per decision. It still
uses the suffix for a missing path. The client retains up to 4096
URI syntax results and authorities. It resolves targets and applies
workspace, trust and ignore rules on every response. Only Windows
uses the thread pool. Workers return ordered batches. The caller checks
containment and duplicate targets and applies exclusions in wire order.
Each large response can use four temporary threads. These measurements
do not predict results on other systems, network drives or larger classes.

## Live MATLAB check

Four fresh sessions used the same final server build and the 200 simple
CRLF functions from `scripts/benchmark_matlab_startup.py`. We switched
the client in the order previous, new, new, previous. After startup
each session made four untimed workspace queries, including the first
index. We timed the next 20 calls to `ls.request_symbol_query` with
a workspace scope and `SymbolQueryAllSelector()`. We checked the complete
coverage, file ownership and equality of results across all calls.

The [session samples](../_static/matlab-symbol-live.csv) give medians
of 51.686, 25.347, 31.767 and 56.587 ms in run order. Across 40 requests
per client the median / p95 fell from 53.037 / 63.236 to 30.034 / 35.364 ms.
There were only two sessions per client. Repeated requests within one
session share a catalog and file system caches.

## Reproduce the indexed comparison

Use separate checkouts at the control revisions above. Install each
server's dependencies and run `npm.cmd run package` in each server.
Run these commands in the new Serena checkout with its Python environment.
Set the paths to the corresponding checkout roots.

```powershell
$old = '../serena-control'
$base = '../server-control'
$new = '../MATLAB-language-server'
$compare = 'scripts/compare_matlab_symbols.py'
python $compare --pair base $old $base --pair final . $new --files 8 32 512 --rounds 32 --output paired.csv
python $compare --pair final . $new --pair base $old $base --files 512 --layout nested --rounds 24 --output nested.csv
python $compare --pair base $old $base --pair server $old $new --pair both . $new --pair client . $base --files 512 --rounds 24 --output factor.csv
python $compare --pair base $old $base --pair final . $new --files 512 --rounds 16 --output repeat.csv
```

The driver runs the same benchmark code with each client's source tree
and each server's TypeScript harness. It needs Python assertions enabled.
The CSV uses milliseconds. The first four commands correspond to the
`paired`, `nested`, `factor` and `repeat` groups. The exploratory
variants exist only in the trial data.
