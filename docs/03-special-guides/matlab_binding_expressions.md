# The fourteen deferred nested binding edits

The [path lookup study](matlab_path_edits.md) measures the remaining delay after binding removal.

The server now updates all seven expressions in both directions
without another MATLAB parse. For the original edits the median
time to the first nested symbol fell from **26.365 to 3.691 ms**.
The update won all 980 symbol pairs across the original, fresh
and large workloads. These included 490 introductions and 490
removals. Restoring a definition in a different file showed
little change in median latency.

The [previous study](matlab_nested_bindings.md) deferred seven
expressions in two directions. We paired server `b048d5c` with
[the updated server](https://github.com/etabrail/MATLAB-language-server/blob/5245475910b46a820ac87b679b64c86f8486256c/docs/binding-expressions.md)
using the Serena runtime at `8e9da5d9`. Both workers used the same
project. We changed the benchmark and navigation test in Serena.
The server performs the incremental update.

## Hypotheses and trials

1. **The retained syntax triggers a full parse.** We reproduced
   all 14 deferrals. On the baseline, 98 edits took 18.898 ms
   at the median and 57.190 ms at p95. The first prototype
   accepted more assignments. Both directions of `abs.v` gave
   incorrect results. We rejected it before live timing.
2. **The first component identifies the parent variable.** This
   fixed all 14 cases. In a wider sample, nine removals with
   bare colons still gave wrong results. The final server leaves
   `abs(:)` to MATLAB but updates `abs(1:2)` incrementally.
3. **Reusing a previous revision might explain the speedup.**
   We repeated each edit with a different number on every
   revision. We then put 500 assignments before the changed
   line. Neither trial reused the same source text.
4. **Navigation may still need to resolve an external function.**
   We changed the name to `gain` and supplied `gain.m`. In a
   baseline pilot the median definition time was 24.236 ms
   after an addition and 93.894 ms after a removal. We measured
   these directions separately in both launch orders.

## Paired results

Each timing cell gives median / inclusive p95 in milliseconds.
A win means that the updated worker finished sooner for the same
expression and revision. Reduction compares pooled medians.
Saved time is the median of the paired differences in milliseconds.

| Workload | Baseline | Updated | Wins | Reduction | Saved |
| --- | ---: | ---: | ---: | ---: | ---: |
| binding-exact | 26.365 / 72.260 | 3.691 / 5.930 | 392/392 | 86.0% | 22.283 |
| binding-fresh | 23.372 / 72.353 | 3.263 / 5.076 | 392/392 | 86.0% | 19.466 |
| binding-large | 263.637 / 348.006 | 3.897 / 6.607 | 196/196 | 98.5% | 259.087 |
| capture-full-navigation add | 24.944 / 32.135 | 7.149 / 8.689 | 32/32 | 71.3% | 17.870 |
| capture-full-navigation remove | 170.374 / 194.776 | 172.170 / 207.442 | 12/32 | -1.1% | -6.022 |
| capture-fresh | 2.269 / 3.004 | 2.073 / 2.816 | 35/56 | 8.6% | 0.167 |
| binding-definitions add | 25.977 / 69.685 | 5.281 / 11.359 | 195/196 | 79.7% | 19.883 |
| binding-definitions remove | 93.949 / 119.607 | 93.395 / 96.405 | 122/196 | 0.6% | 0.969 |

The first three rows time the buffer update through the first
nested symbol. The definition rows time the edit through the
first definition. The two navigation rows include a definition
and a reference search. The control `capture-fresh` was already incremental
on the baseline. Its timer starts at the change notification.

## Each expression in both directions

We opened seven files in one package. Each parent calls a nested
function that assigns the expression to `z`. For `binding-exact`
we inserted or removed `abs = x;`. For `binding-fresh` we switched
between `abs = x + N;` and `y = x + N;`. Each revision used a new
integer. The `binding-large` trial also put 500 assignments in front
of this change.

| Expression | Retained nested code |
| --- | --- |
| result_field | `z = abs(v).field;` |
| dotted | `z = abs.v;` |
| same_line | `z = abs(v); z = abs(v);` |
| comment | `z = abs(v) % abs;` |
| vector | `z = abs([1 v]);` |
| range | `z = abs(1:2);` |
| two_lines | `z = abs(v)` then `z = z + abs(1);` on the next line |

Add and remove cells give baseline / updated medians in milliseconds.

| Workload | Expression | Add | Wins | Remove | Wins |
| --- | --- | ---: | ---: | ---: | ---: |
| binding-exact | result_field | 36.374 / 3.746 | 28/28 | 26.370 / 3.895 | 28/28 |
| binding-exact | dotted | 25.334 / 3.574 | 28/28 | 25.508 / 3.644 | 28/28 |
| binding-exact | same_line | 27.701 / 3.858 | 28/28 | 26.299 / 3.436 | 28/28 |
| binding-exact | comment | 26.107 / 3.703 | 28/28 | 24.024 / 3.697 | 28/28 |
| binding-exact | vector | 28.364 / 3.650 | 28/28 | 31.715 / 3.648 | 28/28 |
| binding-exact | range | 27.235 / 3.815 | 28/28 | 24.115 / 3.850 | 28/28 |
| binding-exact | two_lines | 26.410 / 3.628 | 28/28 | 27.208 / 4.004 | 28/28 |
| binding-fresh | result_field | 26.213 / 3.305 | 28/28 | 23.441 / 3.354 | 28/28 |
| binding-fresh | dotted | 21.365 / 3.119 | 28/28 | 20.224 / 3.388 | 28/28 |
| binding-fresh | same_line | 23.213 / 3.046 | 28/28 | 24.084 / 3.315 | 28/28 |
| binding-fresh | comment | 27.861 / 3.319 | 28/28 | 23.380 / 3.244 | 28/28 |
| binding-fresh | vector | 23.108 / 3.146 | 28/28 | 22.568 / 3.109 | 28/28 |
| binding-fresh | range | 23.422 / 3.265 | 28/28 | 22.327 / 3.333 | 28/28 |
| binding-fresh | two_lines | 23.521 / 3.298 | 28/28 | 24.137 / 3.332 | 28/28 |
| binding-large | result_field | 260.369 / 4.067 | 14/14 | 260.149 / 3.849 | 14/14 |
| binding-large | dotted | 265.719 / 4.138 | 14/14 | 263.208 / 3.811 | 14/14 |
| binding-large | same_line | 273.024 / 4.170 | 14/14 | 270.921 / 3.879 | 14/14 |
| binding-large | comment | 263.050 / 3.920 | 14/14 | 263.984 / 3.805 | 14/14 |
| binding-large | vector | 259.162 / 3.827 | 14/14 | 261.964 / 3.823 | 14/14 |
| binding-large | range | 268.200 / 3.921 | 14/14 | 254.651 / 3.743 | 14/14 |
| binding-large | two_lines | 269.137 / 3.931 | 14/14 | 256.276 / 4.192 | 14/14 |

## Definition results

When the parent declares `gain`, the first read resolves to that
assignment. Removal restores the external function. The timer
includes `set_file_buffer_contents` and
`request_definition_with_status`. Each worker checked the
destination file and exact declaration position. The table gives
median / p95 in milliseconds.

| Expression | Add baseline | Add updated | Wins | Remove baseline | Remove updated | Wins |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| result_field | 23.005 / 61.812 | 4.969 / 9.137 | 28/28 | 94.584 / 110.260 | 93.001 / 95.417 | 18/28 |
| dotted | 35.260 / 72.261 | 4.907 / 10.811 | 28/28 | 93.725 / 109.380 | 93.055 / 95.590 | 17/28 |
| same_line | 25.008 / 58.268 | 5.217 / 11.530 | 27/28 | 93.949 / 111.273 | 93.413 / 96.135 | 15/28 |
| comment | 32.009 / 71.091 | 5.006 / 10.054 | 28/28 | 93.898 / 134.337 | 92.685 / 103.351 | 24/28 |
| vector | 25.424 / 57.188 | 5.256 / 11.296 | 28/28 | 93.860 / 109.065 | 93.759 / 95.798 | 17/28 |
| range | 29.176 / 78.453 | 5.696 / 11.897 | 28/28 | 94.071 / 121.485 | 93.797 / 98.333 | 14/28 |
| two_lines | 24.671 / 64.865 | 5.749 / 10.782 | 28/28 | 93.820 / 144.031 | 93.683 / 96.768 | 17/28 |

The updated server won 195/196 additions. The median fell from
25.977 to 5.281 ms. Removing the assignment restored an external
lookup. The median changed only 0.6%, from 93.949 to 93.395 ms.
The p95 fell from 119.607 to 96.405 ms. The two directions have
different destinations and costs.

The live regression test checks the location of each captured
read, including the second read on the same line or the next line.
It checks that removal restores the original workspace references.
The unbound dotted name `gain.v` resolves to the external declaration
at the first token. Its reference set can differ from a direct
call. The test compares the original and restored sets.

## Controls and launch order

The earlier `capture-full-navigation` control uses `gain([v])`.
The workload keeps its original name. The updated server now
handles this vector incrementally. We alternated definitions
and references as the first request within each edit direction.
First and second cells give baseline / updated medians. Total
cells give median / p95 of the sum in each round. All times
use milliseconds.

| Edit | First request | First | Second | Baseline total | Updated total | Wins |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| add | definition | 20.417 / 4.006 | 3.419 / 3.216 | 24.173 / 31.338 | 7.231 / 8.302 | 16/16 |
| add | references | 22.329 / 4.083 | 3.274 / 2.992 | 25.561 / 39.316 | 7.048 / 10.076 | 16/16 |
| remove | definition | 91.929 / 87.470 | 91.981 / 93.299 | 174.381 / 220.496 | 178.743 / 241.424 | 6/16 |
| remove | references | 160.259 / 166.950 | 4.185 / 3.991 | 163.816 / 185.660 | 170.959 / 174.062 | 6/16 |

AB starts the baseline first. BA starts the update first.
The cells give baseline / updated medians in milliseconds.

| Workload | AB | Wins | BA | Wins |
| --- | ---: | ---: | ---: | ---: |
| binding-exact | 26.370 / 3.358 | 196/196 | 26.148 / 3.919 | 196/196 |
| binding-fresh | 20.319 / 3.025 | 196/196 | 25.014 / 3.618 | 196/196 |
| binding-large | 263.843 / 4.100 | 98/98 | 262.004 / 3.761 | 98/98 |
| capture-full-navigation add | 23.469 / 6.908 | 16/16 | 25.448 / 7.549 | 16/16 |
| capture-full-navigation remove | 154.156 / 171.549 | 1/16 | 183.865 / 175.328 | 11/16 |
| capture-fresh | 2.116 / 1.812 | 17/28 | 2.421 / 2.287 | 18/28 |
| binding-definitions add | 26.803 / 5.216 | 97/98 | 25.784 / 5.326 | 98/98 |
| binding-definitions remove | 93.725 / 93.723 | 51/98 | 94.641 / 92.988 | 71/98 |

Adding a binding reduced the combined navigation time by 71.3%.
After removal it rose 1.1% with only 12/32 wins. The update was
11.3% slower in AB and 4.6% faster in BA. We found no consistent
improvement for this workspace lookup. The already incremental
`capture-fresh` control improved in 35/56 pairs.

## Reproduce

Install dependencies at both server revisions. Set `$base` and
`$new` to their respective checkouts. Keep each bundle with its
MATLAB directory. Run from this Serena checkout with the project
environment active and Python assertions enabled.

```powershell
npm.cmd --prefix $base run package
npm.cmd --prefix $new run package
$matlab = 'C:\Program Files\MATLAB\R2026b'
$compare = 'scripts/compare_matlab_symbols.py'
$ab = @('--pair', 'base', '.', $base, '--pair', 'new', '.', $new)
$ba = @('--pair', 'new', '.', $new, '--pair', 'base', '.', $base)
$trials = @(
    @('binding-exact', 7, 28),
    @('binding-fresh', 7, 28),
    @('binding-large', 7, 14),
    @('capture-full-navigation', 2, 32),
    @('capture-fresh', 16, 28)
)
foreach ($order in 'ab', 'ba') {
    $pairs = if ($order -eq 'ab') { $ab } else { $ba }
    if ($order -eq 'ba') { [array]::Reverse($trials) }
    foreach ($trial in $trials) {
        $mode, $files, $rounds = $trial
        $work = @('--files', $files, '--folders', 1, '--rounds', $rounds)
        python $compare @pairs --matlab $matlab --edits $mode @work --output "$order-$mode.csv"
    }
    $work = @('--files', 8, '--folders', 1, '--rounds', 28)
    python $compare @pairs --matlab $matlab --edits binding-definitions @work --output "$order-binding-definitions.csv"
}
```

The [3,124 observations](../_static/matlab-binding-expressions.csv)
include the initial 98 symbol edits, 42 pilot definition edits
and both workers in 1,492 final pairs. Join workers on launch,
mode, round and expression. The driver emits seven timing columns
for each binding round. The published file uses one row per
expression. `position` gives worker order. `file_order` gives
position within the round. The last two timing columns use
milliseconds. We measured a follow-up only in the controls.

Each worker loaded the catalog and discarded four rounds before
measurement. The first file rotated each round. Worker order
alternated. We checked the open revision, qualified symbol and
its selection range in each symbol test. We compared complete
replies outside the timed intervals. All pairs agreed.

We used Windows 11 Pro, an Intel Core Ultra 9 285H, Node 26.15.1,
Python 3.13.18 and MATLAB R2026b. Some definition runs and tests
overlapped the symbol runs. The commands above run the comparisons
sequentially. The observations describe generated files on one
host. They do not estimate the frequency of these edits.

The server matched 744 incremental results with independent MATLAB
parses and passed 1,472 tests. All three selected live Serena tests
passed. The focused adapter, request, navigation and symbol coverage
suites passed 362 tests. Two safe-delete cases skipped because
those refusals cannot carry collisions. Ruff and type checks passed.
