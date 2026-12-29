# MATLAB reference owners and project filters

See [the follow-up study](matlab_reference_rows.md) for the cost of decoding owner metadata.

In the final live MATLAB comparison, the updated pair cut median
repeat time **5.4%**, from **17.509 to 16.556 ms**. It won 108 of
144 repeat requests across 128 callers. The first-visit median fell
1.0% and p95 rose 12.7%. The main gain is in repeated queries.

The baseline used Serena `0398cca7` and server `0da4e49`.
The paired trials used server
[9983ce3](https://github.com/etabrail/MATLAB-language-server/blob/9983ce3cd269b9b2b478215494ccd5bedc50a058/docs/physical-owners.md).
The first trials checked whether the ignore matcher was empty.
The final runs checked its compiled patterns directly. The server
report covers parse reuse, shared line offsets, deferred metadata
and memory cost. The [previous study](matlab_search_peaks.md)
focused on path lookups. Protocol 56 stays compatible.

## Final pair

The [measurements](../_static/matlab-owner-searches.csv) include
all launch orders and warmups. Each row pools two orders.
Times show median / inclusive p95 in ms. Wins compare total time
within a round. The live test used 128 callers and 36 target names.
The indexed controls used fixed path answers. We also tested two
active ignore patterns and 256 callers with different call columns.
Each trial has its own baseline.

| Workload | Visits | Base | New | Wins |
| --- | --- | ---: | ---: | ---: |
| Live | First | 23.396 / 27.259 | 23.151 / 30.733 | 36/64 |
| Live | Repeat | 17.509 / 26.641 | 16.556 / 24.767 | 108/144 |
| Fixed paths | First | 15.403 / 17.404 | 14.071 / 15.746 | 49/64 |
| Fixed paths | Repeat | 15.919 / 17.954 | 14.327 / 16.184 | 130/144 |
| Two patterns | First | 10.802 / 14.391 | 10.732 / 14.913 | 34/64 |
| Two patterns | Repeat | 15.209 / 18.454 | 14.041 / 17.562 | 98/144 |
| 256 callers | First | 28.839 / 34.870 | 25.529 / 33.244 | 42/64 |
| 256 callers | Repeat | 29.878 / 36.886 | 25.462 / 31.396 | 138/144 |

With Base launched first, the live repeat median fell from
18.801 to 17.983 ms. With New launched first it fell from
16.748 to 15.696 ms. The first-visit p95 rose in the former
order and fell in the latter.

For live repeats, median RPC fell from 8.380 to 7.396 ms.
Median client time fell from 9.204 to 9.101 ms. Warmups summed
to 8,950.3 and 7,693.1 ms. Across both orders the timed intervals
after warmup summed to 4,311.4 and 4,119.8 ms. The slowest first
visit rose from 40.291 to 43.105 ms. The slowest repeat fell
from 73.130 to 65.196 ms.

The four earlier live launches below used the same server update
and a different check for an empty ignore matcher. They showed a
9.0% drop in median repeat latency. Baseline latency also changed
between sessions. Use each comparison on its own. The difference
between 9.0% and 5.4% does not isolate the effect of the matcher.

## First live trials

Each cell gives median / inclusive p95 in ms. A win means the new
pair took less time in the same round. The last row pools individual
requests across launches. See the [request data](../_static/matlab-owner-searches.csv).

| Run | Started first | First visits, base | First visits, new | Wins | Repeats, base | Repeats, new | Wins |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| liveA | Base | 19.108 / 29.620 | 18.537 / 21.433 | 23/32 | 12.166 / 14.622 | 10.967 / 13.553 | 58/72 |
| liveB | New | 23.122 / 25.854 | 22.005 / 26.791 | 20/32 | 16.159 / 20.511 | 15.018 / 18.859 | 51/72 |
| liveC | New | 21.026 / 33.667 | 22.942 / 29.359 | 15/32 | 10.719 / 13.600 | 10.103 / 11.729 | 52/72 |
| liveD | Base | 19.563 / 27.219 | 17.656 / 29.720 | 23/32 | 12.746 / 17.091 | 11.742 / 17.740 | 53/72 |
| Pooled | Both | 20.666 / 30.104 | 19.829 / 27.678 | 81/128 | 12.574 / 19.056 | 11.443 / 17.826 | 214/288 |

Median repeat RPC time fell from 6.133 to 5.401 ms. Median client
time fell from 6.250 to 5.929 ms. First-visit RPC fell from 14.112
to 13.297 ms. Client time fell from 6.545 to 6.378 ms. Component
medians need not sum to the median total.

The measured intervals after warmup summed to 6,743.9 ms for Base
and 6,299.8 ms for New. The slowest repeat fell from 72.252 to
63.486 ms. But repeat p95 rose in liveD, and first-visit p95 rose
in liveB and liveD.

### Launch order

The first warmup took 696–1,019 ms for the first worker launched
and 4,878–5,863 ms for the second. Both workers started before the
first request. The earlier worker had more time to index. The 16
warmup intervals per build summed to 12,569.3 and 12,196.6 ms.
These runs cannot establish a startup gain.

## Client trials

A Python profile of 104 queries with 256 callers put 1.288 of
2.686 s of decoder time in navigation file parsing. Two range
checks per entity consumed 0.328 s. Project admission took 1.043 s,
including 0.179 s in path matching. These are cumulative times
under instrumentation. We used unprofiled workers for comparisons.

Keep the server at `0da4e49`. The [client samples](../_static/matlab-owner-client.csv)
cover two trials. Both used the indexed harness with 36 target
names. Each row gives median / inclusive p95 total time in ms,
then client medians.

| Trial | Visits | Base | Trial | Client base | Client trial | Wins |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| range | First | 12.681 / 19.116 | 12.489 / 17.764 | 6.614 | 6.562 | 30/64 |
| range | Repeat | 13.084 / 16.501 | 13.318 / 16.746 | 6.967 | 6.917 | 60/144 |
| empty | First | 20.773 / 29.069 | 21.418 / 26.823 | 9.977 | 9.823 | 74/128 |
| empty | Repeat | 21.554 / 27.355 | 21.012 / 26.344 | 11.039 | 10.531 | 195/288 |

**Drop the range trial.** For 128 callers, replace the list and
endpoint loop in `validate_lsp_range` with two calls to a helper
that returns a coordinate pair. Check dictionary length and read
the two required values. The repeat client saving was 0.050 ms.
The total repeat median rose 1.8%. We restored the original parser.

**Keep the empty-pattern shortcut.** For 256 callers, leave directory
and extension checks in force. When the configured pattern list is
empty, finish the decision before requesting the directory flag or
normalizing the path for matching. Repeat client medians fell in
all four launches. Total first-visit median rose 3.1% despite a
lower client median. Both builds used identical server code.

### Cost when ignore patterns are active

The initial shortcut tested `if not ignore_spec`. That calls
`PathSpec.__len__`. The final code tests `if not ignore_spec.patterns`
directly. Both checks read the current rules on each decision.

One process ran both versions of `SolidLanguageServer.is_ignored_path`
on the same 256 directory entries. The table shows median ms per
pass. Lower times are better. Each row compares against a fresh
baseline in the same process. We ran the final check twice.

| Pattern set | Initial base / trial | Final base / trial 1 | Final base / trial 2 |
| --- | ---: | ---: | ---: |
| Empty | 0.3679 / 0.1405 | 0.3439 / 0.1176 | 0.3677 / 0.1345 |
| Two nonmatching | 0.4510 / 0.4719 | 0.4250 / 0.4283 | 0.4873 / 0.4970 |
| One matching | 0.7041 / 0.7339 | 0.6405 / 0.6449 | 0.6805 / 0.6952 |

The empty case won all 26 paired samples in each run.
The nonempty cases still cost 0.003–0.015 ms extra per 256
entries in the final checks. This matters for projects that
always configure patterns. The table isolates matching from
directory enumeration, MATLAB and transport.

Our first check used separate processes in base, trial, trial,
base order. Each process timed 11 sets of 100 passes.
With two nonmatching patterns the initial shortcut took 0.542
and 0.564 ms against 0.485 and 0.475 ms. With one matching
pattern it took 0.486 and 0.547 ms against 0.437 and 0.446 ms.
The same-process check above reduced variation between workers.

To repeat the isolated test, put `client/src` and `client` on
`PYTHONPATH`. Run this script from the sibling worktrees' parent.
Use the baseline `ls.py` for the first method. For the initial
shortcut only, remove `.patterns` from the final condition.

```python
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import os, statistics, sys, tempfile, timeit
from test.solidlsp.test_is_ignored_path_missing import _IgnoredPathServer
from solidlsp.ls_config import LanguageServerId

spec = spec_from_file_location("solidlsp.ls_base", "base-client/src/solidlsp/ls.py")
base = module_from_spec(spec)
sys.modules[spec.name] = base
spec.loader.exec_module(base)
methods = (base.SolidLanguageServer.is_ignored_path, _IgnoredPathServer.is_ignored_path)
with tempfile.TemporaryDirectory() as name:
    root = Path(name)
    for i in range(256):
        (root / f"caller{i:04}.m").touch()
    with os.scandir(root) as files:
        entries = list(files)
    for patterns in ((), ("generated/", "*.asv"), ("caller00*.m",)):
        ls = _IgnoredPathServer(root, LanguageServerId.MATLAB, ignore_lines=patterns)
        samples = [[], []]
        for i in range(26):
            for k in (i % 2, 1 - i % 2):
                method = methods[k]
                def count():
                    return sum(method(ls, e.name, dir_entry=e) for e in entries)
                assert count() == (100 if patterns == ("caller00*.m",) else 0)
                samples[k].append(20 * timeit.timeit(count, number=50))
        print(patterns, *map(statistics.median, samples), sum(b<a for a,b in zip(*samples)))
```

## Initial indexed controls

Each cell gives median / inclusive p95 in ms. These runs used the
initial client shortcut and the updated server.

| Workload | Visits | Base | New | Wins |
| --- | --- | ---: | ---: | ---: |
| Plain, 128 callers | First | 12.484 / 25.258 | 13.636 / 20.601 | 76/128 |
| Plain | Repeat | 16.111 / 27.509 | 15.160 / 29.011 | 207/288 |
| Wide, 256 distinct columns | First | 22.254 / 32.152 | 19.096 / 26.193 | 48/64 |
| Wide | Repeat | 24.852 / 35.815 | 21.709 / 29.294 | 126/144 |
| Two ignore rules | First | 12.667 / 15.115 | 12.423 / 16.374 | 31/64 |
| Two ignore rules | Repeat | 14.156 / 20.290 | 13.493 / 17.410 | 96/144 |
| Sparse, one caller | First | 3.351 / 4.937 | 3.359 / 4.905 | 35/64 |
| Sparse | Repeat | 3.371 / 4.534 | 3.187 / 4.632 | 79/144 |
| Dense, 64 calls per caller | Repeat | 12.736 / 21.025 | 12.122 / 20.663 | 100/192 |
| Indirect test impact | Repeat | 13.991 / 30.856 | 13.665 / 29.937 | 101/192 |

The widest stream cut median repeat time by 12.6%. A single caller
showed little absolute change. In the plain indexed stream the
first-visit median rose **9.2%**. The first worker had the higher
first-visit median in all four runs. First-visit RPC medians fell
from 6.125 to 5.317 ms, but client medians rose from 6.230 to
8.290 ms. Repeat p95 also rose. In plainD the new pair peaked
at 92.135 ms against 37.699 ms. The live results do not guarantee
an improvement in every session.

We repeated the plain, dense and impact controls after seeing
opposite outcomes by launch order. For dense calls the first two
runs gave 14.239 versus 14.968 ms, a 5.1% slowdown. The second two
gave 11.379 versus 11.252 ms. For impact the first pair gave
15.765 versus 14.785 ms, then 12.789 versus 12.622 ms. The new pair
won close to half the dense and impact rounds. Those controls give
weak evidence of a gain. All four runs contribute to each pooled row.

## Method and reproduction

Use Windows on an Intel Core Ultra 9 285H with Node 26.15.1,
Python 3.13.18 and MATLAB R2026b. Use four sibling worktrees.
Place the baseline client in `base-client` and the baseline server in
`base-server`.
Place the updates in `client` and `server`. Use the same installed
dependencies for both builds. Run from the parent directory with
Serena's Python environment.

The driver writes short functions to a single directory. Each live
worker has a production bundle, a client and a MATLAB process.
Indexed controls use the same navigation provider with a fixed
path map and no MATLAB session. Launch both workers sequentially.
Rotate request order each round. The clock covers
`resolve_references` after target capture or `resolve_test_impact`.
Client time is the remainder after the timed RPC. The driver verifies
owners, locations, order and coverage, or the expected impact chains.
It compares complete result representations across builds outside the
timer. All measured rounds agreed.

For 36 names, warmups query names 32 through 35. Then visit names
0 through 31 for the first time. Continue for two full cycles.
Every stream includes 104 timed rounds plus four warmups.
The CSV records warmups as rounds −3 through 0. First visits concern
new names in a session with the same callers. Dense and impact runs
repeat one request after four warmups. Repeated requests share
state. Treat the results as workload measurements on this host.

```powershell
npm.cmd --prefix base-server run package
npm.cmd --prefix server run package
$driver = 'client/scripts/compare_matlab_references.py'
$base = @('--pair','base','base-client','base-server')
$new = @('--pair','new','client','server')
$work = @('--files',128,'--callers',128,'--stream',36,'--rounds',104,'--include-warmups')
$live = @('--matlab','C:\Program Files\MATLAB\R2026b','--interleave-live')
python $driver @base @new @work @live --output liveA.csv
python $driver @new @base @work @live --output liveB.csv
python $driver @new @base @work @live --output liveC.csv
python $driver @base @new @work @live --output liveD.csv
```

For the final live runs repeat A and B with the committed code.
Use the filenames `confirmA.csv` and `confirmB.csv`.
For the indexed trials omit `@live`. Keep `--include-warmups`.
Use the table to replace the other workload arguments. The launch
column lists the first worker for each suffix in order from A.
B means Base. N means the trial or final pair.

| Runs | Launch | Files | Callers | Rounds | Other arguments |
| --- | --- | ---: | ---: | ---: | --- |
| fixed | NB | 128 | 128 | 104 | `--stream 36` |
| active | NB | 128 | 128 | 104 | `--stream 36 --ignore "generated/" --ignore "*.asv"` |
| varied | BN | 256 | 256 | 104 | `--stream 36 --vary-columns` |
| range | BN | 128 | 128 | 104 | `--stream 36` |
| empty | BNNB | 256 | 256 | 104 | `--stream 36` |
| plain | NBBN | 128 | 128 | 104 | `--stream 36` |
| wide | BN | 256 | 256 | 104 | `--stream 36 --vary-columns` |
| rules | NB | 128 | 128 | 104 | `--stream 36 --ignore "generated/" --ignore "*.asv"` |
| sparse | BN | 128 | 1 | 104 | `--stream 36 --spread` |
| dense | NBBN | 64 | 32 | 48 | `--sites 64` |
| impact | BNNB | 96 | 32 | 48 | `--sites 8 --impact --indirect` |

Use the committed condition for fixed, active and varied.
Use the initial condition for plain, wide, rules, sparse, dense,
impact and liveA through liveD.

For the client trials replace `$new` with
`@('--pair','client','client','base-server')`. Apply the range
experiment alone for `range`. Use the initial shortcut for `empty`.
The rules control applies two nonmatching patterns. Keep measured
callers visible so the fixture still has the expected complete result.
Match by run and round to count wins. Pool times by workload,
phase and variant before computing percentiles.

## Checks

Formatting, type checks and the separate driver check passed.
The selected Serena suite had 1,172 passes and three skips.
Two skips cover inapplicable safe-delete collision cases. One
concerns Scala. Four further live tests passed for within-file
and cross-file references, live synchronization and test impact.
The directory test checks empty and nonempty patterns alongside
unsupported extensions and a nested ignored directory.

The first test run used five workers. A six-worker rerun lost
one worker during the sampled nested-call case. Windows restarted
before that run finished. The incomplete run contributes no counts.

To repeat the checks after building both servers, use the client
development environment and run from the parent directory.

```powershell
node server/build/buildPairedHarnesses.cjs harness
$env:SERENA_TEST_MATLAB_PAIRED_HARNESS_DIR = "$PWD\harness"
$env:SERENA_TEST_MATLAB_SERVER_SCRIPT = "$PWD\server\out\index.js"
$env:MATLAB_PATH = 'C:\Program Files\MATLAB\R2026b'
Set-Location client
uv run --no-sync poe lint
uv run --no-sync poe type-check
uv run --no-sync ty check scripts/compare_matlab_references.py
uv run --no-sync poe test -k "(matlab or test_is_ignored_path_missing) and not test_matlab_basic" -n 4 --dist worksteal -rs
$cases = "test_matlab_find_references or test_cross_file_references_diagnostics_and_live_sync or test_matlab_find_impacted_tests_live"
uv run --no-sync pytest -q -rs test/solidlsp/matlab/test_matlab_basic.py -k $cases
```
