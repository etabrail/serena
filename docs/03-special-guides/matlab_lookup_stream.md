# Consecutive single-worker MATLAB lookups

The [first-lookup study](matlab_first_lookups.md) recorded a p95
of 58.335 ms over 48 consecutive edits. A fresh comparison gave
**61.583 ms with the original server and 14.933 ms with the update**.
That reduced p95 by 75.8%. None of the 192 measured updates took
over 30 ms. The original server crossed that threshold 50 times.

We used the same Serena runtime at `26d6459a` with both servers.
The [server study](https://github.com/etabrail/MATLAB-language-server/blob/f3fb699dc3c26864399f1f1a831c66ab03be0c8a/docs/lookup-stream.md)
records the timing trace and the alternatives. The original server
was `c6fb5b7`. Both bundles used protocol 56.

## Test the original workload

We started one worker per launch. Each worker made four warmup
edits and 48 measured edits in a new 53-file project. Each edit
changed a nested call to a different workspace function. We timed
the buffer change and both requests for that call. Each block of
four rounds started with two definitions first and then two
reference searches first. There was no other worker between edits.

We added `first` and `follow` within each row and pooled the 192
measured rows per server. All times are in ms. P95 uses inclusive
linear interpolation. Each pair of launches below started fresh
processes. The observations are independent runs of the same
sequence. They do not measure time saved within a shared session.

| Launch order | Baseline median / p95 | Updated median / p95 |
| --- | ---: | ---: |
| Baseline 1 then update 1 | 16.388 / 65.201 | 6.179 / 10.507 |
| Update 2 then baseline 2 | 15.005 / 63.495 | 8.252 / 11.735 |
| Baseline 3 then update 3 | 15.976 / 43.883 | 7.116 / 13.861 |
| Update 4 then baseline 4 | 17.342 / 61.725 | 13.084 / 21.002 |
| **All four** | **16.388 / 61.583** | **8.386 / 14.933** |

| Part of the workload | Baseline p95 | Updated p95 |
| --- | ---: | ---: |
| Definition first, both requests | 62.560 | 15.008 |
| References first, both requests | 60.244 | 14.743 |
| Edit and first request | 56.852 | 8.309 |
| Second request | 5.622 | 7.128 |
| Both requests including all warmups | 65.392 | 16.716 |

The first request accounted for most of the gain. The second
request's p95 rose by 1.506 ms. The updated maximum after warmup
was 26.486 ms. The original maximum was 68.982 ms.

## Check the cost of the first group

The server asks MATLAB to verify up to 63 additional names in the
same folder. A single visit can pay for work the client never uses.
The median first warmup across four launches rose from **853.474
to 1062.507 ms**. The median sum of all 52 timed intervals fell
from **2137.952 to 1506.549 ms**. These sums exclude the driver
and result checks between requests.

Every first warmup includes work specific to the start of a
session. It is a noisy measure of the extra search cost. A build
overlapped the first baseline launch. Omitting the first launch of
each version gave p95 values of 61.055 and 15.495 ms. The machine
also slowed down during the later runs. The large-folder controls
below repeat the comparison in reverse order.

We also tested waiting until the disk cache held one result.
That put the cost on round -2. This round took 158.34 and
120.60 ms with the delay and 7.87 and 15.19 ms with immediate
verification. The two immediate runs gave a pooled p95 of
11.861 ms after warmup. The two delayed runs gave 17.476 ms.

## Larger folders and shuffled calls

We ran two launches per version with 261 files. Each launch
visited 260 names with four warmups and 256 measured visits.
The ordered stream advances through numbered functions. The
shuffled stream applies Python's `random.Random(42).shuffle`
to the same names before timing. The table pools 512 measured
visits per server for each order.

| Order | Baseline median / p95 | Updated median / p95 | Visits over 30 ms, baseline / updated | Maximum, baseline / updated |
| --- | ---: | ---: | ---: | ---: |
| Numbered | 16.638 / 45.924 | 8.553 / 12.623 | 97 / 4 | 68.426 / 84.100 |
| Shuffled | 16.024 / 60.296 | 10.918 / 20.802 | 108 / 5 | 103.720 / 90.135 |

The improvement persisted with both launch orders. The update
reduced the frequency of long waits. The slowest numbered visit
took longer than before. A new group can still require MATLAB
to check dozens of files. The median sum including warmups fell
from 6355 to 3459 ms in numbered order and from 6576 to 4728 ms
in shuffled order. A workload that visits only one name per group
has less opportunity to reuse these checks.

## Reproduce the single-worker runs

Start PowerShell in this Serena checkout with the project's Python
environment active. Enable Python assertions. Set `$old` and `$new`
to the two server directories. Install npm dependencies in each.

```powershell
npm.cmd --prefix $old run package
npm.cmd --prefix $new run package
$matlab = 'C:\Program Files\MATLAB\R2026b'
$driver = 'scripts/compare_matlab_symbols.py'
function Measure-MatlabLookupStream($label, $variant, $files, $mode) {
    $server = if ($variant -eq 'base') { $old } else { $new }
    $run = @('--pair', $variant, '.', $server, '--matlab', $matlab)
    $work = @('--files', $files, '--rounds', ($files - 5), '--edits', $mode)
    python $driver @run @work --record-warmups --output "$label.csv"
}
Measure-MatlabLookupStream bigBase base 261 path-stream
Measure-MatlabLookupStream shuffleBase base 261 path-shuffle
foreach ($label in 'base1','new1','new2','base2','base3','new3','new4','base4') {
    $variant = if ($label.StartsWith('base')) { 'base' } else { 'new' }
    Measure-MatlabLookupStream $label $variant 53 path-stream
}
Measure-MatlabLookupStream shuffleNew new 261 path-shuffle
Measure-MatlabLookupStream bigNew new 261 path-stream
Measure-MatlabLookupStream bigNewR new 261 path-stream
Measure-MatlabLookupStream shuffleNewR new 261 path-shuffle
Measure-MatlabLookupStream shuffleBaseR base 261 path-shuffle
Measure-MatlabLookupStream bigBaseR base 261 path-stream
```

The [4,336 timing rows](../_static/matlab-lookup-stream.csv) include
the individual launches. The driver writes `first` and `follow` in
ms. The combined file calls them `first_ms` and `follow_ms`.
Rounds -3 through 0 are warmups. The initial `pilotA` to `pilotC`
and `traced` runs predate warmup logging. The remaining trial names
identify the baseline with warmup logging (`coldbase`), immediate
folder verification (`eager`), early delivery (`delayed`), groups
of 32 (`page`) and waiting for another lookup (`second`).
`new5` and `new6` are the controls for the last trial. Use only
the eight specified launches for the main comparison.

```python
import csv
from statistics import median, quantiles

with open("docs/_static/matlab-lookup-stream.csv") as f:
    rows = list(csv.DictReader(f))

for variant in ("base", "new"):
    launches = {variant + str(i) for i in range(1, 5)}
    samples = [
        float(r["first_ms"]) + float(r["follow_ms"])
        for r in rows if r["launch"] in launches and int(r["round"]) > 0
    ]
    print(variant, len(samples), median(samples), quantiles(samples, n=20, method="inclusive")[-1])
```

## Result checks

Each worker checked the destination, definition start, reference
range, scope and coverage after timing. In a separate two-worker
run (`equivalence`) the complete replies agreed for 260 shuffled
names including the four warmups. Those times do not enter the
single-worker results.

All four selected live tests passed, including a local function
shadowing a neighboring file and its subsequent removal. The
adapter and request suites passed 324 tests. Two safe-delete
cases skipped because those refusals cannot carry collisions.
Ruff and both type checks passed.

```powershell
$pair = @('--pair', 'base', '.', $old, '--pair', 'new', '.', $new)
$work = @('--files', 261, '--rounds', 256, '--edits', 'path-shuffle')
python $driver @pair @work --matlab $matlab --record-warmups --output equivalence.csv
$env:MATLAB_PATH = $matlab
$env:SERENA_TEST_MATLAB_SERVER_SCRIPT = Join-Path $new 'out/index.js'
uv run poe lint
uv run poe type-check
uv run poe test -m matlab -k "matlab_first_lookups or matlab_path_across_edits or matlab_nested_capture or matlab_extract_and_inline_local"
uv run python -m pytest -q -rs test/solidlsp/matlab/test_matlab_adapter.py test/solidlsp/matlab/test_matlab_requests.py
```

We used Windows 11, Intel Core Ultra 9 285H, MATLAB R2026b,
Node 26.15.1 and Python 3.13.18. The timings exclude startup
and initial indexing. All workspaces were generated locally.
