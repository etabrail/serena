# MATLAB nested bindings after an edit

The [follow-up study](matlab_binding_expressions.md) covers the 14 deferred edits.

Introducing or removing a parent variable changed how MATLAB
resolved a retained nested read. In the original slow case the
median time from the edit to the first symbol fell from **24.130
to 2.515 ms**. With 500 earlier assignments it fell from **313.773
to 3.358 ms**. A vector subscript still requires a full MATLAB
parse. Restoring an external function call still incurs the cost
of a workspace lookup.

We used the Serena runtime at `330c59f1` with two server builds.
The baseline was `411a447`. The [updated server](https://github.com/etabrail/MATLAB-language-server/blob/b048d5cfc1b7931f7378add81e23946cf8f599ea/docs/nested-bindings.md)
can change the meaning of a retained expression without parsing
the entire file again. The live tests use MATLAB R2026b. A separate
client experiment compares two ways to get a declaration and its
references for the same revision.

## Did the original slow case improve?

The [previous study](matlab_local_edits.md) found no consistent gain
when a parent assignment changed the meaning of `abs(v)` in a nested
function. We repeated 32 edits. The first result took 20.109 ms at
the median and 60.078 ms at p95. The neighbor took 1.849 / 2.500 ms.
The first prototype handled one argument in parentheses. It won all
32 pairs at 2.105 ms against 19.753 ms. It still declined composed
calls. The server report documents the failed transfers and the
expression checks that led to the final build.

### Paired results

Timings are median / inclusive p95 in milliseconds. The symbol rows
measure the edit through the first symbol. Navigation rows include
both the definition and reference results. A win means the new build
finished sooner in the same pair. Reduction compares pooled medians.
Saved time is the median of baseline minus updated time in each pair.

| Workload | Baseline | Updated | Wins | Reduction | Saved (ms) |
| --- | ---: | ---: | ---: | ---: | ---: |
| local-capture | 24.130 / 58.009 | 2.515 / 4.121 | 64/64 | 89.6% | 21.171 |
| capture-fresh | 29.269 / 62.971 | 2.907 / 4.582 | 64/64 | 90.1% | 25.506 |
| capture-large | 313.773 / 511.185 | 3.358 / 6.201 | 32/32 | 98.9% | 309.417 |
| capture-many | 31.042 / 38.675 | 2.519 / 3.520 | 48/48 | 91.9% | 28.326 |
| capture-deep | 26.635 / 60.569 | 2.247 / 3.640 | 48/48 | 91.6% | 23.604 |
| capture-argument | 29.300 / 63.667 | 2.868 / 4.087 | 48/48 | 90.2% | 26.421 |
| disk-capture | 34.541 / 58.583 | 3.208 / 8.233 | 64/64 | 90.7% | 30.872 |
| capture-navigation add | 26.448 / 36.221 | 7.994 / 12.586 | 48/48 | 69.8% | 18.532 |
| capture-navigation remove | 171.747 / 250.272 | 174.660 / 196.663 | 24/48 | -1.7% | 0.071 |
| capture-full-navigation add | 29.600 / 45.944 | 28.853 / 41.056 | 31/48 | 2.5% | 1.676 |
| capture-full-navigation remove | 186.772 / 260.707 | 186.232 / 292.804 | 17/48 | 0.3% | -21.882 |
| capture-full | 17.992 / 38.997 | 22.069 / 41.451 | 27/64 | -22.7% | -1.118 |
| replace-local | 2.788 / 4.698 | 2.687 / 3.961 | 32/64 | 3.6% | 0.072 |

The update won **368/368 pairs** across the first seven symbol
workloads. This includes 184 additions and 184 removals. It won
only 32/64 for the already incremental local control. In the
vector-subscript control the median rose 22.7%. The separate
repeat below tests whether that slowdown persists.

### Separate the edit directions

Add and remove cells give baseline / updated medians in milliseconds.
An addition introduces the parent assignment. A removal restores
the external call or unbound read. In the local control the nested
expression does not change meaning.

| Workload | Add | Wins | Remove | Wins |
| --- | ---: | ---: | ---: | ---: |
| local-capture | 23.721 / 2.688 | 32/32 | 25.067 / 2.241 | 32/32 |
| capture-fresh | 38.484 / 2.960 | 32/32 | 27.592 / 2.864 | 32/32 |
| capture-large | 297.378 / 3.769 | 16/16 | 313.773 / 3.312 | 16/16 |
| capture-many | 30.413 / 2.471 | 24/24 | 32.002 / 2.529 | 24/24 |
| capture-deep | 23.864 / 2.327 | 24/24 | 28.088 / 2.247 | 24/24 |
| capture-argument | 35.428 / 2.976 | 24/24 | 28.649 / 2.767 | 24/24 |
| disk-capture | 34.195 / 4.047 | 32/32 | 34.913 / 3.155 | 32/32 |
| capture-full | 17.537 / 19.746 | 15/32 | 18.803 / 24.042 | 12/32 |
| replace-local | 2.870 / 2.711 | 13/32 | 2.770 / 2.580 | 19/32 |

### Check launch order and the next query

AB launches the baseline first. BA launches the updated server first.
Each cell in those columns gives baseline / updated medians. The
last two columns give median / p95 for the neighbor query or the
second disk query. All values use milliseconds.

| Workload | AB | BA | Next baseline | Next updated |
| --- | ---: | ---: | ---: | ---: |
| local-capture | 21.472 / 2.380 | 26.524 / 2.625 | 1.945 / 2.817 | 1.806 / 2.563 |
| capture-fresh | 29.196 / 2.933 | 29.414 / 2.879 | 2.038 / 3.656 | 2.056 / 4.475 |
| capture-large | 248.705 / 3.153 | 362.975 / 3.838 | 1.704 / 3.638 | 1.604 / 3.307 |
| capture-many | 30.345 / 2.619 | 32.237 / 2.447 | 1.812 / 2.281 | 1.725 / 2.261 |
| capture-deep | 22.616 / 2.081 | 30.011 / 2.650 | 1.770 / 3.686 | 1.607 / 3.263 |
| capture-argument | 28.087 / 2.535 | 31.789 / 3.053 | 1.938 / 3.195 | 2.114 / 3.408 |
| disk-capture | 31.550 / 2.717 | 36.370 / 4.500 | 2.304 / 4.533 | 3.315 / 6.548 |
| capture-full | 21.418 / 28.297 | 17.225 / 16.560 | 1.576 / 2.678 | 1.523 / 3.500 |
| replace-local | 3.520 / 3.206 | 2.039 / 2.058 | 1.985 / 4.839 | 1.923 / 4.277 |

### Check the meaning of the retained read

The trial project contains `trial.m` and `gain.m`. With a parent
assignment, the nested `gain(v)` indexes a variable. Without it,
the token resolves to a function in `gain.m`. We checked the
declaration file and position, the exact occurrence range, complete
coverage and the change between file and workspace scope. The
full-parse control uses `gain([v])` at the same position.

We alternated which request went first within each direction. The
first interval includes the edit. First and second cells give
baseline / updated medians in milliseconds. Each total uses the sum
of the two intervals in one round before computing the median / p95.

| Workload | Edit | First request | First | Second | Baseline total | Updated total | Wins |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: |
| capture-navigation | add | definition | 22.168 / 4.414 | 3.913 / 3.492 | 26.290 / 33.265 | 7.927 / 11.433 | 24/24 |
| capture-navigation | add | references | 23.362 / 4.694 | 3.690 / 3.431 | 26.926 / 43.702 | 8.004 / 13.157 | 24/24 |
| capture-navigation | remove | definition | 92.116 / 92.136 | 93.434 / 93.692 | 184.704 / 288.003 | 186.466 / 243.217 | 13/24 |
| capture-navigation | remove | references | 167.240 / 166.192 | 4.404 / 4.394 | 171.236 / 190.746 | 170.953 / 187.079 | 11/24 |
| capture-full-navigation | add | definition | 25.905 / 24.866 | 4.591 / 4.142 | 29.785 / 39.822 | 28.826 / 35.321 | 16/24 |
| capture-full-navigation | add | references | 25.857 / 24.268 | 4.438 / 4.246 | 29.588 / 51.442 | 28.853 / 42.027 | 15/24 |
| capture-full-navigation | remove | definition | 93.167 / 93.826 | 93.683 / 93.270 | 187.599 / 257.316 | 187.219 / 321.815 | 7/24 |
| capture-full-navigation | remove | references | 180.284 / 179.768 | 4.838 / 4.942 | 185.776 / 251.765 | 184.221 / 234.236 | 10/24 |

With a new local, the two requests took 7.994 ms at the median
against 26.448 ms. The update won all 48 comparisons. Removing
the local restored a workspace lookup. The updated build then won
24/48. When definitions ran first the following reference search
still took 93.692 ms at the median. When references ran first,
the following definition took 4.394 ms. Looking at the second
request alone would miss the cost of the first.

### Repeat the full-parse control

The vector-subscript removal medians differed by less than 1 ms
but the update won only 17/48. Its p95 rose from 260.707 to
292.804 ms. For symbols alone the update was 32.1% slower in AB
and 3.9% faster in BA. We repeated both vector workloads after
the other tests and comparisons finished. We ran 64 rounds per
launch order, one order at a time. The navigation rows give the
combined time for both requests. The symbol rows time only the
first query. All values use milliseconds.

| Edit | Baseline | Updated | Wins | Reduction | Saved (ms) |
| --- | ---: | ---: | ---: | ---: | ---: |
| navigation add | 25.352 / 30.993 | 25.559 / 32.379 | 33/64 | -0.8% | 0.115 |
| navigation remove | 170.998 / 203.483 | 177.009 / 234.061 | 23/64 | -3.5% | -9.482 |
| symbol add | 21.172 / 25.749 | 19.927 / 24.310 | 42/64 | 5.9% | 1.232 |
| symbol remove | 21.343 / 27.450 | 20.631 / 25.761 | 33/64 | 3.3% | 0.151 |

The symbol slowdown did not repeat. Across directions the median
fell from 21.172 to 20.357 ms with 75/128 wins. The update won
32/64 in AB and 43/64 in BA. Navigation after removal remained
slower overall. The median rose 3.5% and the p95 rose from
203.483 to 234.061 ms. The update won 5/32 in AB and 18/32 in
BA. The effect reversed with launch order. These results do not
show a consistent speed gain on the full-parse path.

## Can a caller avoid one lookup?

The reference result already carries a target. We compared a separate
definition and reference lookup with a reference lookup alone. Both
methods captured the current source once. Each method measured the
buffer change, source capture and all requests. We replayed a removal
and an addition for each method and alternated method order. Both
methods saw the same source text for each direction in a round.
The edit number changed on the next round. We compared declaration
selections, occurrences and coverage outside the timer.

In the eight-round direct pilot, reuse won all eight additions
and seven removals. We ran two more sessions of 32 rounds per
workload on the updated server. Cells give
median / p95 in milliseconds. The last two columns count wins for
target reuse when the separate request ran first and when reuse
ran first.

| Workload | Edit | Separate | Reuse | Wins | Reduction | Saved (ms) | Separate first | Reuse first |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| capture-target | add | 7.602 / 13.893 | 4.554 / 7.439 | 63/64 | 40.1% | 2.524 | 31/32 | 32/32 |
| capture-target | remove | 180.184 / 198.791 | 169.815 / 198.180 | 44/64 | 5.8% | 3.712 | 25/32 | 19/32 |
| capture-full-target | add | 29.258 / 43.992 | 23.611 / 35.375 | 54/64 | 19.3% | 3.706 | 27/32 | 27/32 |
| capture-full-target | remove | 164.744 / 272.274 | 161.419 / 262.696 | 39/64 | 2.0% | 3.515 | 19/32 | 20/32 |

For direct additions, reuse won 63/64 pairs. With a vector subscript
it won 54/64 even though every edit still required MATLAB. Removals
showed less benefit. For the full-parse removal the separate and
reuse medians were 156.322 and 150.219 ms in session one. They were
181.855 and 218.941 ms in session two. The pooled 2.0% reduction
does not establish a reliable gain for that case.

Use the existing API when the caller needs the reference target and
its locations on one revision. For this example the cursor is on the
nested read. The fixture always has one resolved target.

```python
from solidlsp.navigation import BoundPositionTarget, NavigationPosition

nav = ls.get_authoritative_navigation()
source, _ = nav.capture_source_view("trial.m")
read = BoundPositionTarget(source=source, position=NavigationPosition(line=4, character=12))
refs = nav.resolve_references(read, include_imports=True)
declaration = refs.target
uses = refs.occurrences
```

Use a definition request when the caller needs definition status,
ambiguity candidates or external target details. This experiment
does not change Serena's request behavior or cache results across
edits.

## Workloads and data

- `local-capture` repeats the earlier control. Its removal alternates
  between two expressions. `capture-fresh` includes a new number in
  every revision. It alternates `abs = x + N;` and `y = x + N;`.
- `capture-large` adds 500 earlier assignments. `capture-many` uses
  32 nested reads. `capture-deep` reads the name in a grandchild.
  `capture-argument` uses `sin(abs)`. This also changes the first
  argument recorded on `sin`.
- `disk-capture` visits eight files and flips the binding on each
  pass. A second notification changes only the line endings to CRLF.
  Both intervals exclude the disk write.
- `capture-full` uses `abs([v])` and goes to MATLAB. `replace-local`
  measures an edit the baseline could already handle.
- `capture-navigation` and `capture-full-navigation` use two editor
  requests in both orders. The corresponding `target` modes test
  the single lookup.

The [server comparisons](../_static/matlab-nested-bindings.csv)
include 32 initial observations, 96 pilot observations, 1,376 final
observations and 512 observations from the separate repeats.
Pair by stage, mode, launch and round. The `position` column gives
worker order. The `request` column identifies the first request.
The [client timings](../_static/matlab-nested-target.csv) pair both
methods in one row. We kept the eight pilot rounds separate from
the 128 measured rounds in sessions 1 and 2. Each row records a removal and an addition in
milliseconds. The `first` column gives method order.

## Reproduce

Set `$base` and `$new` to the two server checkouts. Install their
dependencies. Keep each bundle with its MATLAB directory. Run from
Serena with the project environment active and assertions enabled.

```powershell
npm.cmd --prefix $base run package
npm.cmd --prefix $new run package
$matlab = 'C:\Program Files\MATLAB\R2026b'
$compare = 'scripts/compare_matlab_symbols.py'
$ab = @('--pair', 'base', '.', $base, '--pair', 'new', '.', $new)
$ba = @('--pair', 'new', '.', $new, '--pair', 'base', '.', $base)
$trials = @(
    @('local-capture', 16, 4, 32),
    @('capture-fresh', 16, 4, 32),
    @('capture-large', 8, 4, 16),
    @('capture-many', 16, 4, 24),
    @('capture-deep', 16, 4, 24),
    @('capture-argument', 16, 4, 24),
    @('disk-capture', 8, 4, 32),
    @('capture-navigation', 2, 1, 48),
    @('capture-full-navigation', 2, 1, 48),
    @('capture-full', 16, 4, 32),
    @('replace-local', 16, 4, 32)
)
foreach ($order in 'AB', 'BA') {
    $pairs = if ($order -eq 'AB') { $ab } else { $ba }
    if ($order -eq 'BA') { [array]::Reverse($trials) }
    foreach ($trial in $trials) {
        $mode, $files, $folders, $rounds = $trial
        $work = @('--files', $files, '--folders', $folders, '--rounds', $rounds)
        python $compare @pairs --matlab $matlab --edits $mode @work --output "$order-$mode.csv"
    }
}
foreach ($order in 'AB', 'BA') {
    $pairs = if ($order -eq 'AB') { $ab } else { $ba }
    $work = @('--files', 2, '--folders', 1, '--rounds', 64)
    python $compare @pairs --matlab $matlab --edits capture-full-navigation @work --output "repeat-$order.csv"
}
foreach ($order in 'BA', 'AB') {
    $pairs = if ($order -eq 'AB') { $ab } else { $ba }
    $work = @('--files', 16, '--folders', 4, '--rounds', 64)
    python $compare @pairs --matlab $matlab --edits capture-full @work --output "symbol-$order.csv"
}
$modes = @('capture-target', 'capture-full-target')
foreach ($session in 1, 2) {
    if ($session -eq 2) { [array]::Reverse($modes) }
    foreach ($mode in $modes) {
        $work = @('--files', 2, '--folders', 1, '--rounds', 32)
        python $compare --pair new . $new --matlab $matlab --edits $mode @work --output "$mode$session.csv"
    }
}
```

Each comparison used separate workers and data directories with a
shared generated project. After the initial catalog and four warmups,
workers alternated the first position. The driver checked complete
results across workers outside the timer. For symbols it also checked
the qualified name and current open version or disk evidence.

We ran the two launch orders concurrently in reverse workload order.
Some tests and client sessions overlapped them. The commands above
run the same workloads sequentially. The host ran Windows 11 Pro on
an Intel Core Ultra 9 285H with Node 26.15.1, MATLAB R2026b and
Python 3.13.18. The samples describe generated functions on that
host. They do not estimate how often these edits occur.

The server passed 1,471 tests. Its incremental results matched
692 independent MATLAB comparisons. We also checked 44 transitions
from these live generators. All 36 accepted transitions matched
MATLAB. The two vector workloads deferred the other eight.

Serena passed 1,044 MATLAB adapter and contract tests. Two safe
delete cases skipped because those refusals cannot carry collisions.
Three selected live tests passed. The new test resolves the nested
read to the external function, then the parent variable and then
the function again. It checks references from each declaration.
Ruff and type checks passed.
