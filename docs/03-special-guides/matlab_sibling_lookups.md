# MATLAB navigation across sibling files

On Windows with MATLAB R2026b, the median search across 96 callers in
an untrusted project fell from **16.930 to 7.739 ms**. Median client time
fell by 8.255 ms. With eight nearby callers in a trusted
project, the total median fell from **4.041 to 3.651 ms**.
The gain depends on how many requested files share a directory and
where they occur in the listing. One scattered workload took 22.4%
longer in the ordinary runs. The [CPU placement study](matlab_sparse_scheduling.md)
repeats that comparison and measures exact lookups for scattered callers.

See the [final requests](../_static/matlab-sibling-validation.csv) and
[candidate trials](../_static/matlab-sibling-candidates.csv). The
[previous study](matlab_reference_rows.md) covers the wire format.
This comparison keeps the server fixed.

## Live searches

Each row gives the baseline and updated median / inclusive p95 in ms.
A win means lower total latency in the same round. Each launch used
a new project and two independent MATLAB sessions. We reversed launch
order for the second project. The first four requests visited four
different names. We excluded these warmups. The next 12 requests
visited new names. The last 48 revisited names in the same files.

| Trial | Visits | Baseline | Updated | Wins |
| --- | --- | ---: | ---: | ---: |
| `matlab`, 96 untrusted | All timed | 16.930 / 27.717 | 7.739 / 16.677 | 120/120 |
| | First | 24.837 / 33.784 | 15.023 / 22.783 | 24/24 |
| | Repeat | 15.268 / 21.652 | 7.138 / 10.485 | 96/96 |
| `nearby`, 8 trusted | All timed | 4.041 / 13.128 | 3.651 / 10.877 | 76/120 |
| | First | 10.968 / 18.504 | 10.293 / 16.496 | 18/24 |
| | Repeat | 3.580 / 6.717 | 3.304 / 5.748 | 58/96 |

For 96 callers, the two launch medians fell from 15.613 to 7.801 ms
and from 18.706 to 7.321 ms. Pooled client medians fell from 11.758
to 3.503 ms. RPC medians were 3.952 and 3.739 ms. For eight callers,
client medians fell from 1.769 to 1.349 ms while RPC medians rose
from 1.987 to 2.135 ms. Each interval has its own median.

## Which operations can share work?

In a separate cProfile run, 24 untrusted requests for 96 callers and
one target made 2,328 calls to `_resolve_workspace_path`. Project
admission took 423 of 523 ms in the reference decoder. Windows
`realpath` took 215 ms across the requests. The trusted control used
24 workspace resolutions and spent 82 ms on admission. Cumulative
profile times overlap. We excluded these runs from the tables.

**Share a checked parent.** The [resolver](../../src/solidlsp/language_servers/matlab_sources.py)
groups local Windows paths by directory. For navigation it needs at
least four distinct names, including the target if present. It checks
the parent under the current workspace policy before opening a listing.
It accepts exact names of regular files without reparse points. Each
scan reads at most 32 entries per requested name. The individual
resolver handles other spellings, links and remaining files. The client
applies ignore rules and binds each source in response order.

An untrusted project checks the path to the parent for links and
checks its resolved location against the workspace. A directory entry
provides the final component and its attributes. Untrusted workspace
symbol queries keep their separate checks, including the root itself.
Trusted full catalogs still use four names and filtered catalogs use 16.
Other operating systems use individual resolution.

**Repeat the profile.** With the updated client, the same 24 requests
used 24 workspace resolutions. Admission took 75 of 163 ms in the
decoder. Use `--files 96 --callers 96 --stream 12 --rounds 20 --untrusted`
with one worker. Run `nav.resolve_references` via `cProfile.Profile.runcall`
with the same profiler for all 24 calls, including warmups.

## Decisions from the trials

The [candidate samples](../_static/matlab-sibling-candidates.csv) keep
all measured variants. Each comparison uses its own baseline. Times
below are total medians in ms unless specified.

| Hypothesis | Experiment | Result and decision |
| --- | --- | --- |
| The parent check and file attributes suffice for ordinary siblings. | In `pilot`, compare the baseline, a scan that also walks every file path for links (`guard`), and a scan that checks the parent and each entry (`scan`). Keep the 16-name minimum. | 16.979, 9.140 and 7.898 ms. The entry check beat the extra walk in 78/88 rounds. Keep the entry check. |
| Smaller groups benefit from a short scan. | Start at four names. Read up to four (`small`) or 32 (`long`) entries per name below 16 names. | Eight nearby callers in `cluster` took 5.540, 4.673 and 4.615 ms for baseline, small and long. For 12 of 2,048 in `far`, the same variants took 4.983, 5.283 and 5.421 ms. Reject unconditional scans. |
| The old minimum protects scattered searches. | In `boundary`, scan for 16 untrusted callers among 2,048 files. | 6.242 to 7.085 ms. Only 31/96 wins. The minimum alone cannot predict the cost. |
| A directory and count predict the next search. | In `hint` and `advise`, skip a scan for equal or smaller groups if the prior listing missed over half the names (`adapt`). | Against repeated scans, median paired client savings were 0.551 ms for 12 callers and 0.608 ms for 16. Test a different set of callers next. |
| The count also works when callers change. | Alternate 16 nearby callers with 16 scattered callers in one directory (`reverse`). | For nearby callers, the count rule took 4.458 ms against 3.372 ms and won 4/64. Reject the directory-wide rule. |
| The actual misses predict when to skip a scan. | Repeat both layout orders with the missed names. | Keep one bounded hint. Both orders recovered the clustered median and improved the scattered median. See the table below. |

The `count` runs used the directory and count rule in the navigation
resolver. In `minimum`, three callers plus the target took 2.230
versus 2.217 ms with 59/120 wins. Four files mark eligibility.
We found no reliable gain at that size. A first sparse request can still pay for
one unproductive listing.

### Alternate the layout

Both queries used the same directory of 2,048 functions plus two
targets. One target had callers 1 through 16. The other had every
128th caller. We switched which target had the scattered callers to
check the effect of the target's position in the listing. Each trial
pooled two opposite worker launch orders.

| Trial | Callers | Baseline | Updated | Wins |
| --- | --- | ---: | ---: | ---: |
| `layout` | Clustered | 3.059 / 3.894 | 3.042 / 4.326 | 33/64 |
| | Scattered | 4.623 / 6.276 | 3.868 / 5.541 | 55/64 |
| `flipped` | Clustered | 5.251 / 8.201 | 5.059 / 8.358 | 33/64 |
| | Scattered | 6.202 / 8.894 | 5.443 / 7.710 | 48/64 |

Clustered p95 rose in both orders. The updated resolver retains a
single parent path, the request count and at most 128 missed names.
It records a hint only when a listing missed a majority and the
misses fit the limit. A later group can skip the listing only in that
directory, with the same or smaller scan budget, when a majority of
the requested names match those misses. Every path then goes through
individual resolution. The hint holds no directory entries,
admission decisions or source revisions. A stale hint can cost time after
a directory changes.

## Indexed controls and limits

These runs used the navigation provider with a fixed MATLAB path map.
The two rules were `generated/` and `*.asv`. Both left all callers
visible. The impact request followed 32 wrappers to test scripts
via `feval`. The 192-caller control crossed the threshold for parallel
individual lookups in the baseline.

| Trial | Workload | Baseline | Updated | Wins |
| --- | --- | ---: | ---: | ---: |
| `parallel` | 192 untrusted, varied columns, two rules | 32.378 / 39.532 | 12.926 / 16.220 | 64/64 |
| `steady` | 96 trusted, varied columns, two rules | 7.989 / 11.845 | 7.552 / 10.640 | 66/120 |
| `impact` | Untrusted test impact | 21.183 / 27.474 | 11.616 / 15.257 | 80/80 |
| `twelve` | 12 of 2,048, trusted | 4.210 / 6.389 | 4.266 / 6.239 | 54/120 |
| `sixteen` | 16 of 2,048, untrusted | 6.081 / 9.269 | 7.443 / 9.483 | 80/240 |
| `fixed` | Same 16 callers, clients on CPU 0 | 4.335 / 6.017 | 4.272 / 5.819 | 60/120 |
| `fixedWide` | 96 untrusted, clients on CPU 0 | 14.387 / 17.590 | 6.687 / 9.602 | 120/120 |

**The sparse regression remains a risk.** The ordinary 16-caller
median rose 22.4% across four launches. A separate 24-request profile
recorded one listing and 23 decisions to use individual lookups.
Pinning both Python workers to the same logical CPU after server launch
gave client medians of 2.335 and 2.353 ms. The servers kept their
normal CPU assignments. The large gain for 96 callers held under
this control.

We also rotated three unpinned workers through every launch position
(`noise` in the candidate samples). Two ran identical baseline code.
In launch B their medians were 5.984 and 7.986 ms. Across the three
launches those medians were 6.770 and 6.961 ms against 6.672 ms for
the update. Worker variation limits attribution. Budget for the
ordinary result when estimating sparse query cost.

### Next candidates

1. Measure the first sparse lookup separately from later requests in
   a large folder. A shorter scan saved little in `far` and still lost
   58/80 rounds. Measure directories with different entry orders before
   changing the scan budget.
2. Test interleaved queries across several large packages. A second
   sparse directory can displace the first hint. Measure the number
   of extra listings and retained memory before increasing capacity.
3. Profile the first live visit to a new name. For eight callers its
   updated RPC median was 8.623 ms out of a 10.293 ms total median.
   Separate path lookup from server analysis before changing the client.

## Reproduce the comparisons

Use sibling checkouts named `baseline` (Serena `6b551d78`), `client`
(`1ed73bba`) and `server` ([MATLAB-language-server `daf54b2`](https://github.com/etabrail/MATLAB-language-server/tree/daf54b2ed097487d054e5de2882405c4a71ed76d)).
Install the server dependencies and Serena's development extra.
Run from the parent directory with the client's Python environment.
The host used Windows 11 Pro, a Core Ultra 9 285H, Python 3.13.18,
Node 26.15.1 and MATLAB R2026b on a local drive.

```powershell
npm.cmd --prefix server run package
$driver = 'client/scripts/compare_matlab_references.py'
$base = @('--pair','base','baseline','server')
$new = @('--pair','new','client','server')
$work = @('--files',96,'--callers',96,'--stream',16,'--rounds',60,'--untrusted','--include-warmups')
$live = @('--matlab','C:\Program Files\MATLAB\R2026b','--interleave-live')
python $driver @base @new @work @live --output matlabA.csv
python $driver @new @base @work @live --output matlabB.csv
```

Keep `--include-warmups` for all runs. Use `@live` only for live trials.
Replace the other workload arguments as shown below. B means baseline
launched first and N means updated client launched first. Run each
letter in a fresh pair of processes. The two ignore rules use
`--ignore 'generated/' --ignore '*.asv'`.

| Trial | Order | Files | Callers | Rounds | Other arguments |
| --- | --- | ---: | ---: | ---: | --- |
| matlab | BN | 96 | 96 | 60 | `--stream 16 --untrusted`, live |
| nearby | NB | 32 | 8 | 60 | `--stream 16`, live |
| layout | BN | 2,048 | 16 | 64 | `--alternate-layouts` |
| flipped | NB | 2,048 | 16 | 64 | `--alternate-layouts --spread` |
| twelve | BN | 2,048 | 12 | 60 | `--spread` |
| sixteen | NBBN | 2,048 | 16 | 60 | `--spread --untrusted` |
| fixed | BN | 2,048 | 16 | 60 | `--spread --untrusted --client-cpu 0` |
| fixedWide | NB | 96 | 96 | 60 | `--stream 16 --untrusted --client-cpu 0` |
| parallel | BN | 192 | 192 | 32 | `--stream 12 --untrusted --vary-columns`, two rules |
| steady | NB | 96 | 96 | 60 | `--stream 16 --vary-columns`, two rules |
| impact | BN | 96 | 32 | 40 | `--sites 8 --impact --indirect --untrusted` |

For candidate trials, take the file counts, settings and launch order
from the candidate CSV. The last round gives the round count. The
`spread` column describes the current target. For alternating layouts,
use the value for `callee` to set the command line. The early `adapt`
pilot stored the directory and count directly on the server object.
The `count` variant kept that rule in the resolver. Both used a minimum
of four names. The final trials used the missed-name rule. The CPU
control used `psutil.Process().cpu_affinity([0])` in the benchmark worker
after server launch. The driver exposes the same setting via
`--client-cpu 0`.

### Timing and checks

The [driver](../../scripts/compare_matlab_references.py) alternates
which worker goes first each round. Each worker sees the same generated
files. The timer covers `resolve_references` after target capture or
`resolve_test_impact` including the seeds. RPC includes transport and
JSON. Client time is the difference for each request. Startup, result
checks and display are outside the timer. These results describe
repeated requests on this host. Requests within a session share state.

The driver checked targets, physical owners, site order, coordinates
and coverage or the expected impact chains. It compared complete
result representations across workers. All 1,360 timed pairs and
96 warmup pairs in the final sample agreed.

To recalculate a row, filter the validation CSV by trial and keep
positive rounds. Pair by launch and round. For the layout tables,
filter by `spread` first. Pool individual times across launches.

```python
import csv
from statistics import median, quantiles

with open("docs/_static/matlab-sibling-validation.csv", newline="") as samples:
    rows = [r for r in csv.DictReader(samples) if r["trial"] == "matlab" and int(r["round"]) > 0]

def times(variant):
    return {(r["launch"], r["round"]): float(r["total_ms"]) for r in rows if r["variant"] == variant}

base, new = times("base"), times("new")
assert base.keys() == new.keys()
for values in (base.values(), new.values()):
    p95 = quantiles(values, n=100, method="inclusive")[94]
    print(f"{median(values):.3f} / {p95:.3f}")
print(sum(new[key] < base[key] for key in base), len(base))
```

The adapter, path, navigation, coverage, revision and impact selections
passed 438 tests including the bundle handshake. Two safe-delete
cases did not apply. Pytest also skipped Scala during collection.
Four additional live MATLAB tests passed for references, diagnostics,
synchronization and test impact. Tests cover ignored and restored
files, alternate URI spellings and replacement of a file or its
directory with an internal link in an untrusted project.
