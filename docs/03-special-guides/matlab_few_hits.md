# MATLAB reference searches with one to four hits

See the [cold search follow-up](matlab_cold_references.md) for fresh sessions.

## Live results

The updated pair reduced median time from **7.162 to 4.892 ms**
across two runs with 2,048 functions. It won **363 of 384 rounds**.
Each hit count improved in both launch orders. Median RPC time
fell from 5.021 to 2.718 ms. Median client time was 2.029 ms for
Base and 2.009 ms for New.

The [server study](https://github.com/etabrail/MATLAB-language-server/blob/7d7abc2bc87a752b74146fd36df5184a70262734/docs/few-hits.md)
explains how the server reuses prepared files, narrows candidates
by name and checks local paths once per pass. It includes failed
trials and the conditions for refreshing files. The client change
is confined to the benchmark driver. This follows the
[sparse reference and test-impact study](matlab_sparse_impact.md).

### 2,048 functions

The figures below pool individual queries across the two launch
orders. Times show median / p95 in ms.

| Hits | Base | New | Reduction | Wins |
| ---: | ---: | ---: | ---: | ---: |
| 1 | 6.802 / 9.758 | 4.487 / 6.742 | 34.0% | 92/96 |
| 2 | 7.004 / 11.037 | 4.785 / 7.851 | 31.7% | 86/96 |
| 3 | 7.086 / 12.562 | 5.101 / 7.255 | 28.0% | 92/96 |
| 4 | 7.665 / 13.465 | 5.185 / 7.644 | 32.4% | 93/96 |

With Base launched first (`liveA`), total time fell from
7.302 / 12.827 to 5.185 / 7.778 ms. With New first (`liveB`),
it fell from 7.058 / 9.873 to 4.593 / 6.702 ms.

### 4,096 functions

Pooled median time fell **48.8%**, from 9.878 to 5.054 ms. The
updated pair won **367 of 384 rounds**. RPC time fell from 7.644 to
2.921 ms at the median. Client medians were 2.196 and 2.069 ms.

| Hits | Base | New | Reduction | Wins |
| ---: | ---: | ---: | ---: | ---: |
| 1 | 9.640 / 12.503 | 4.696 / 9.051 | 51.3% | 92/96 |
| 2 | 9.711 / 13.232 | 4.953 / 9.340 | 49.0% | 93/96 |
| 3 | 9.936 / 13.344 | 5.117 / 10.889 | 48.5% | 92/96 |
| 4 | 10.254 / 14.558 | 5.251 / 11.175 | 48.8% | 90/96 |

With New launched first (`liveLarge`), total time fell from
9.399 / 13.408 to 5.345 / 12.700 ms. Tail latency varied. For
four hits, p95 rose from 14.532 to 18.089 ms. The updated build
lost 13 rounds in the first half of this run and none in the
second half. Its ten slowest requests had a median RPC of
15.455 ms. With Base first (`liveReturn`), total time fell from
10.332 / 13.408 to 4.869 / 7.373 ms. Four-hit p95 fell from
14.358 to 8.136 ms in that run. The pooled improvement does
not guarantee a lower p95 in each session.

The server retains the last prepared workspace. Separate heap
measurements found an additional 91 KiB at 2,048 functions and
316 KiB at 8,192 functions after collection. The server study
includes the measurement procedure.

## Method

Both builds used the same Windows 11 Pro host, Intel Core Ultra 9
285H, Node 26.15.1 and Python 3.13.18. The live tests used MATLAB
R2026b and webpack production bundles. Each worker kept its own
client and server. Live workers also kept their own MATLAB session.
The driver issued one request at a time. It rotated worker order
after each round. A sweep used the hit sequence 1, 2, 3, 4, 4, 3,
2, 1 to balance first and second positions at each count.

The target was a public function selected by name. Workspace size
counts ordinary function files. Each sweep adds four target files.
Each hit comes from a different file unless stated otherwise. The
project files are short and share a directory. The measurements
describe this workload. Larger source files and more directories
can change the balance.

The clock covers `resolve_references` after source capture.
The RPC column includes JSON and transport. Client time is total
time minus RPC. The driver checks expected owners, locations,
order and complete coverage. It also compares the full result
across requests and variants for each target. Checks run outside
the timer. Warm timings exclude process startup and initial
indexing. Repetitions in one session share state.

Each timing pair gives the median and inclusive p95 in ms.
Reductions compare medians. A win means a lower total time for
the updated build in the same round. The [3,912 individual
measurements](../_static/matlab-few-hits.csv) include both builds.

## First search and new names

We started eight independent pairs with `--warmups 0`, alternating
the launch order. Each indexed project contained 2,048 functions
and four targets. The first request searched for one hit. The next
three searched for other names with two to four hits. The last
four repeated those names in reverse order, including the original
one-hit request.

| Requests | Base median, ms | New median, ms | Reduction | Wins |
| --- | ---: | ---: | ---: | ---: |
| First search | 46.921 | 44.618 | 4.9% | 6/8 |
| Other names | 6.217 | 4.757 | 23.5% | 20/24 |
| Repeated names | 5.271 | 3.432 | 34.9% | 32/32 |

The first request still prepares the workspace. Eight samples give
limited evidence for a first-search improvement. The next three
requests benefited even before the server had seen those names.
Hit counts differ between phases. Compare the two builds within
each row. This trial excludes MATLAB startup and project discovery.

## Indexed controls

The indexed harness uses the same provider with a fixed path map.
It removes the live MATLAB session and the initial workspace build.
The first four rows pool all four hit counts within a single sweep.

| Trial | Workload | Base | New | Wins |
| --- | --- | ---: | ---: | ---: |
| modest | 512 functions | 4.036 / 5.322 | 3.261 / 5.621 | 114/160 |
| medium | 2,048 functions | 5.252 / 8.314 | 4.034 / 5.687 | 139/160 |
| large | 8,192 functions | 12.893 / 19.547 | 4.224 / 5.756 | 160/160 |
| mixedSweep | 4,096 with path calls | 28.595 / 47.522 | 6.792 / 10.322 | 160/160 |
| oneSite | One hit among 4,096 | 5.752 / 8.301 | 2.789 / 4.542 | 72/72 |
| oneFile | Four hits in one file among 4,096 | 6.877 / 11.816 | 3.423 / 6.283 | 72/72 |
| tiny | One hit among eight | 2.873 / 4.399 | 2.648 / 3.726 | 60/100 |
| wide | 256 hits in 256 files | 26.122 / 35.181 | 21.744 / 28.262 | 28/40 |
| impact | 32 indirect test callers | 12.529 / 17.506 | 13.942 / 18.340 | 14/40 |

At 8,192 functions, median RPC time fell from 10.290 to 2.292 ms.
All four hit counts benefited. At 512 functions, p95 rose by
0.299 ms despite the lower median. MixedSweep includes unrelated
path-sensitive functions. The server shared local file checks
within each preparation pass. Their concentration in one directory
makes this a favorable case.

### Test-impact control

The first result for impact was slower. We repeated the control
in both orders, then added [80 supplemental samples](../_static/matlab-impact-order.csv)
to balance the number of rounds per launch order. All four trials
used the same 32 indirect callers. The main CSV contains the first
three trials.

| Trial | First build | Base | New | Wins |
| --- | --- | ---: | ---: | ---: |
| impact | New | 12.529 / 17.506 | 13.942 / 18.340 | 14/40 |
| impactA | Base | 13.038 / 18.179 | 11.830 / 15.418 | 50/80 |
| impactB | New | 12.990 / 16.935 | 15.450 / 19.999 | 16/80 |
| impactBalance | Base | 14.571 / 21.843 | 12.743 / 16.149 | 27/40 |

The build launched second had the lower median in each trial.
Pooled time changed from 13.131 / 19.315 to 13.431 / 19.307 ms.
New won 107 of 240 rounds. This is a **2.3% median slowdown**
in this control. The direction changed with launch order, so the
data do not isolate a server regression.

## Verification

The driver compared complete results across builds on every round.
Serena formatting, type checking and the separate driver check passed.
The MATLAB adapter, navigation, requests and impact selection tests
had 364 passes and three skips. The server passed 1,447 tests.
Its production build, TypeScript and lint checks passed. Both
production bundles reported seven webpack dependency warnings.

## Run the comparison

Set up sibling worktrees as shown below. Install identical Node
dependencies in both server trees. Use this Serena revision's Python
environment and run its driver from the repository root.

| Directory | Revision |
| --- | --- |
| `.` | This Serena revision |
| `../base-serena` | `43480db8` |
| `../MATLAB-language-server` | `7d7abc2` |
| `../base-MATLAB-language-server` | `9ba74df` |

```powershell
$f = 'scripts/compare_matlab_references.py'
$c = '../base-serena'
$b = '../base-MATLAB-language-server'
$m = '../MATLAB-language-server'
$pair = @('--pair','base',$c,$b,'--pair','new','.',$m)
$back = @('--pair','new','.',$m,'--pair','base',$c,$b)
$live = @('--matlab','C:\Program Files\MATLAB\R2026b','--interleave-live')
npm.cmd --prefix $b run package
npm.cmd --prefix $m run package
python $f @pair --files 2048 --sweep --warmups 8 @live --rounds 192 --output liveA.csv
python $f @back --files 2048 --sweep --warmups 8 @live --rounds 192 --output liveB.csv
python $f @back --files 4096 --sweep --warmups 8 @live --rounds 192 --output liveLarge.csv
python $f @pair --files 4096 --sweep --warmups 8 @live --rounds 192 --output liveReturn.csv
python $f @pair --files 512 --sweep --warmups 8 --rounds 160 --output modest.csv
python $f @back --files 2048 --sweep --warmups 8 --rounds 160 --output medium.csv
python $f @pair --files 8192 --sweep --warmups 8 --rounds 160 --output large.csv
python $f @back --files 4096 --sweep --warmups 8 --mixed --rounds 160 --output mixedSweep.csv
python $f @pair --files 4096 --callers 1 --sites 4 --spread --rounds 72 --output oneFile.csv
python $f @back --files 4096 --callers 1 --spread --rounds 72 --output oneSite.csv
python $f @pair --files 256 --callers 256 --rounds 40 --output wide.csv
python $f @back --files 96 --callers 32 --sites 8 --impact --indirect --rounds 40 --output impact.csv
python $f @pair --files 96 --callers 32 --sites 8 --impact --indirect --rounds 80 --output impactA.csv
python $f @back --files 96 --callers 32 --sites 8 --impact --indirect --rounds 80 --output impactB.csv
python $f @pair --files 96 --callers 32 --sites 8 --impact --indirect --rounds 40 --output impactBalance.csv
python $f @pair --files 8 --callers 1 --rounds 100 --output tiny.csv
foreach ($run in 1..8) {
    $order = if ($run % 2) { $pair } else { $back }
    python $f @order --files 2048 --sweep --warmups 0 --rounds 8 --output "first$run.csv"
}
```

`--sweep` selects ten different caller files at intervals of one
tenth of the directory. It assigns one to the first target, two to
the second, three to the third and four to the fourth. It overrides
`--callers`. Use at least ten functions. `--mixed` adds a path
lookup and a clear call to every 128th function, starting with the
first. It skips selected callers. `--warmups 0` includes the first
search. The default remains four warmups.

For each trial the raw CSV includes the launch position within the
round, variant, hit count in `callers` for the sweep, site count
per caller and the three times. A blank `warmups` means four.
Blank flags are off. A numeric `local_seeds` marks an impact trial.
To pool orders, concatenate the individual rows from liveA and
liveB. Repeat for liveLarge and liveReturn. Match variants by trial
and round before counting wins.
