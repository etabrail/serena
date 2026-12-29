# MATLAB navigation after an unsaved edit

See [the follow-up study](matlab_first_lookups.md) for first visits to new names.

When a nested call returned to a workspace function, the median
time for an edit, definition and reference search fell from
**177.407 ms to 9.487 ms**. The updated server won 48/48 pairs.
A first call to a different name still needs MATLAB. Repeating that
name on the next revision saved more time.

The [previous study](matlab_binding_expressions.md) reduced the
cost of introducing a local binding. Removing it still took about
93 ms for a definition. We tested the path lookup with Serena
`730fdba1`, server `5245475` and the
[updated server](https://github.com/etabrail/MATLAB-language-server/blob/dd14d76be7bd21a93f1321bef8bfc9114cb4692a/docs/path-edits.md).
The runtime change is in the server. Serena supplies the paired
driver and a live test of shadowing and disk edits. Both servers
use protocol 56.

## Paired results

Each timing cell gives median / inclusive p95 in milliseconds.
Reduction compares medians. Saved time is the median of baseline
minus update within each pair. A win means lower elapsed time
on the same revision and expression. For two requests, we summed
the times in each row before computing statistics.

| Workload | Baseline | Updated | Wins | Reduction | Saved (ms) |
| --- | ---: | ---: | ---: | ---: | ---: |
| Definition, restored | 93.006 / 94.938 | 5.646 / 7.209 | 112/112 | 93.9% | 87.217 |
| Definition, local | 5.256 / 6.808 | 5.197 / 6.907 | 59/112 | 1.1% | 0.121 |
| Navigation, restored | 177.407 / 203.636 | 9.487 / 11.430 | 48/48 | 94.7% | 167.786 |
| Navigation, local | 7.833 / 9.166 | 7.675 / 10.453 | 19/48 | 2.0% | -0.193 |
| Rotating names, first use | 193.532 / 228.731 | 103.632 / 146.034 | 48/48 | 46.5% | 83.308 |
| Rotating names, repeat | 180.049 / 193.742 | 9.378 / 13.059 | 48/48 | 94.8% | 169.930 |

The update won all 256 pairs that selected a workspace function.
The two local controls account for the other 160 pairs. We did
not pool timings across workloads.

### What each row measures

- **Definition** uses seven package callers and `gain.m`. We
  inserted and removed `gain = x;` in the parent of a nested
  function. Each timer covers the edit and the first definition
  of the nested read. We rotated the first caller. The seven
  expressions match the previous study.
- **Navigation** uses one caller and `gain.m`. Each revision
  changes an integer and switches the assignment between
  `gain = x + N;` and `y = x + N;`. The nested read stays
  `gain(v)`. We timed the edit and both requests. A restored
  call selects the declaration in `gain.m`. A local read selects
  the parent assignment.
- **Rotating names** uses one caller and 26 functions. Each
  function appears on two consecutive revisions with different
  integers. The first four warmup edits use two functions. The
  48 measured edits visit the other 24. First use changes both
  the call and the integer. Repeat changes only the integer.
  Compare builds within each row. The difference between rows
  also includes the cost of changing the call.

Local requests do not need a MATLAB path lookup. The
local navigation median fell 2.0%, but the update won only
19 of 48 pairs. Its p95 increased. We found no consistent
improvement for local navigation.

### Order checks

AB starts the baseline first. BA starts the update first. In
each launch we alternated the first worker every round. Each
cell gives baseline / update medians in milliseconds. The last
two columns group two-request samples by the first API called.

| Workload | AB | BA | Definition first | References first |
| --- | ---: | ---: | ---: | ---: |
| Definition, restored | 92.667 / 5.802 | 93.678 / 5.619 | n/a | n/a |
| Definition, local | 5.521 / 5.332 | 5.067 / 5.110 | n/a | n/a |
| Navigation, restored | 175.759 / 9.570 | 178.718 / 9.229 | 183.401 / 9.463 | 167.201 / 9.537 |
| Navigation, local | 7.893 / 7.848 | 7.643 / 7.492 | 7.893 / 7.778 | 7.681 / 7.483 |
| Rotating names, first use | 192.806 / 104.017 | 193.688 / 103.315 | 196.924 / 100.509 | 189.442 / 105.593 |
| Rotating names, repeat | 177.287 / 8.874 | 183.480 / 9.464 | 185.171 / 9.378 | 171.046 / 9.386 |

## Hypotheses and rejected trials

A 20-round pilot reproduced the original delay. With definition
first, the five restored calls took 182.077 ms at the median for
both requests. With references first the other five took 169.542 ms.

| Trial on restored calls | Baseline ms | Trial ms | Wins | Decision |
| --- | ---: | ---: | ---: | --- |
| Share a lookup across scopes | 175.533 | 97.758 | 11/12 | Limit sharing to expressions already selected for verification. |
| Keep all path results across edits | 178.077 | 11.196 | 12/12 | Reject indefinite growth and retained misses. |
| Clear the map above 1,024 entries | 175.228 | 9.126 | 48/48 | Reject the loss of all hits at 1,025 entries. |
| Split disk and revision entries | 177.407 | 9.487 | 48/48 | Keep up to 1,024 successful lookups across edits. |

The first two trials isolated each mechanism. The third combined
them. It won all 48 first visits and all 48 repeat visits in the
rotating workload. The server probe then found that adding a single
entry could trigger 1,025 repeat lookups. The final build repeated
one lookup in that case. Additional paths and misses remain available
throughout the current revision. Disk and path events clear the
retained results. See the server study for the size sweep.

## Can Serena skip the definition request?

When a caller needs only a declaration selection and its uses,
the existing reference response can supply both. We ran 40 rounds
on the final server. Each method used one source capture per edit.
We replayed the same removal and addition for each method and
alternated which method ran first. We checked the exact selection,
occurrence and coverage outside the timer.

| Edit | Separate requests (ms) | Reference target (ms) | Wins | Median paired saving (ms) |
| --- | ---: | ---: | ---: | ---: |
| Remove local binding | 6.993 / 9.192 | 4.737 / 5.908 | 40/40 | 2.560 |
| Add local binding | 5.983 / 7.336 | 3.848 / 4.475 | 40/40 | 2.233 |

Each method went first 20 times. Target reuse won in both orders
for both directions. Use [the existing reference API](matlab_nested_bindings.md)
for this narrower request. Keep a separate definition request
when the caller needs definition status, ambiguity candidates or
external metadata. The two APIs retain their distinct contracts.

## Reproduce

Build both servers with their dependencies installed. Set `$base`
and `$new` to those checkouts. Run from this Serena checkout with
the project environment active and Python assertions enabled.

```powershell
npm.cmd --prefix $base run package
npm.cmd --prefix $new run package
$matlab = 'C:\Program Files\MATLAB\R2026b'
$compare = 'scripts/compare_matlab_symbols.py'
$ab = @('--pair', 'base', '.', $base, '--pair', 'new', '.', $new)
$ba = @('--pair', 'new', '.', $new, '--pair', 'base', '.', $base)
$trials = @(
    @('binding-definitions', 8, 16),
    @('path-cycle', 27, 48),
    @('capture-navigation', 2, 48)
)
foreach ($order in 'ab', 'ba') {
    $pairs = if ($order -eq 'ab') { $ab } else { $ba }
    if ($order -eq 'ba') { [array]::Reverse($trials) }
    foreach ($trial in $trials) {
        $mode, $files, $rounds = $trial
        $argsForRun = @('--files', $files, '--rounds', $rounds, '--edits', $mode)
        python $compare @pairs --matlab $matlab @argsForRun --output "$order-$mode.csv"
    }
}
python $compare --pair split . $new --matlab $matlab --files 2 --rounds 40 --edits capture-target --output target.csv
```

The [1,724 observations](../_static/matlab-path-edits.csv) include
the pilot, two isolated trials, the cutoff and the final comparison.
The trial labels in order are `pilot`, `scope`, `unbounded`, `cutoff`
and `split`. The pilot used one baseline worker. All 852 paired
comparisons agreed on the returned results.
Pair on trial, launch, case, round and expression. Use
`first_ms` for definitions. Add `follow_ms` for the two-request
workloads. The [client trial](../_static/matlab-path-target.csv)
gives one row per round. Odd rounds ran separate requests first.
The cutoff trial used 14 rounds for definitions. Each isolated
trial used 24 rounds of `capture-navigation` in AB order.

We waited for the catalog and discarded four warmup rounds per
worker. Timers start before the buffer change. We checked the
destination, range and coverage where applicable. We compared
complete replies across workers after timing. The live test also
switched one of two identically spelled reads between a local
variable and a function. A watched edit moved that function's
declaration by two lines.

Measurements used Windows 11, Intel Core Ultra 9 285H, Node
26.15.1, Python 3.13.18 and MATLAB R2026b. Other tests and some
builds overlapped the runs. The figures describe these generated
projects on one machine. They exclude startup and indexing.

## Verification

Serena passed 1,044 MATLAB tests outside the live test module.
Two safe-delete cases skipped because those refusals cannot carry
collisions. All three selected live tests passed. Ruff and both
type checks passed. We used the updated server for these checks.

```powershell
$env:MATLAB_PATH = $matlab
$env:SERENA_TEST_MATLAB_SERVER_SCRIPT = Join-Path $new 'out/index.js'
uv run poe lint
uv run poe type-check
uv run python -m pytest -q -rs test/solidlsp/matlab --ignore=test/solidlsp/matlab/test_matlab_basic.py
uv run poe test -m matlab -k "matlab_path_across_edits or matlab_nested_capture or matlab_extract_and_inline_local"
```
