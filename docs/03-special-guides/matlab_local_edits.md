# MATLAB locals after an edit

The [nested binding study](matlab_nested_bindings.md) continues the capture control below.

On a function with 500 extra assignments, the median time from a
buffer edit to the first symbol fell from **286.277 to 3.164 ms**.
Using Serena's editor API to change a small function and find
references took **4.846 ms**, down from 24.350 ms. A separate
client trial found a smaller saving on the following definition
request when both operations used the same revision.

We compared MATLAB-language-server `448f7cd` with
[the local variable updater](https://github.com/etabrail/MATLAB-language-server/blob/411a447e0afa7dd89e0ef47b47ff308f33268ed8/docs/local-edits.md).
Both workers ran the Serena runtime from `7b10fd5e`. The new driver
and integration test exercise the existing public APIs. The client
does not cache file revisions between independent requests.

## What changed after an edit?

The timing cells give median / inclusive p95 in milliseconds.
A win means the updated worker finished sooner in the same round.
Saved time is the median of the paired differences. Reduction
compares pooled medians. The last two rows are controls.

| Workload | Baseline | Updated | Wins | Saved (ms) | Reduction |
| --- | ---: | ---: | ---: | ---: | ---: |
| One local | 20.412 / 28.534 | 2.063 / 4.658 | 64/64 | 18.198 | 89.9% |
| Two dependent locals | 20.953 / 44.130 | 1.744 / 2.785 | 48/48 | 18.853 | 91.7% |
| Name in a comment | 24.068 / 55.031 | 2.342 / 4.990 | 48/48 | 21.405 | 90.3% |
| Read an earlier local | 22.888 / 59.037 | 2.174 / 3.301 | 48/48 | 20.539 | 90.5% |
| Insert or delete lines | 22.645 / 59.456 | 2.278 / 3.189 | 48/48 | 20.746 | 89.9% |
| 500 extra assignments | 286.277 / 356.341 | 3.164 / 4.985 | 32/32 | 282.873 | 98.9% |
| Watched file | 20.618 / 59.930 | 2.093 / 4.591 | 64/64 | 18.424 | 89.9% |
| References | 24.350 / 35.024 | 4.846 / 5.894 | 64/64 | 19.839 | 80.1% |
| Nested capture | 18.530 / 33.045 | 21.506 / 35.623 | 14/48 | -1.595 | -16.1% |
| Parameters only | 2.247 / 4.207 | 2.165 / 3.886 | 27/48 | 0.205 | 3.7% |

The updated server won **416/416 pairs** for the first eight
workloads. These include 208 additions and 208 removals. Both
directions benefited. The parameter control already used the
incremental path. The nested capture control still requires MATLAB.

### Separate additions from removals

The timing columns give baseline / updated medians in milliseconds.
For the reference workload, an addition searches for the new local.
A removal searches for the input whose reads remain. Compare each
direction with the same direction on the other build.

| Workload | Add | Wins | Remove | Wins |
| --- | ---: | ---: | ---: | ---: |
| One local | 20.329 / 2.468 | 32/32 | 20.488 / 2.006 | 32/32 |
| Two dependent locals | 22.248 / 1.769 | 24/24 | 19.326 / 1.735 | 24/24 |
| Name in a comment | 23.825 / 2.474 | 24/24 | 24.628 / 2.010 | 24/24 |
| Read an earlier local | 21.038 / 2.433 | 24/24 | 25.275 / 2.095 | 24/24 |
| Insert or delete lines | 22.283 / 2.295 | 24/24 | 23.852 / 2.267 | 24/24 |
| 500 extra assignments | 283.115 / 2.993 | 16/16 | 286.277 / 3.346 | 16/16 |
| Watched file | 20.992 / 2.086 | 32/32 | 20.377 / 2.116 | 32/32 |
| References | 24.291 / 4.711 | 32/32 | 24.350 / 4.983 | 32/32 |
| Nested capture | 18.831 / 21.407 | 8/24 | 17.920 / 21.507 | 6/24 |

### Check launch order and subsequent requests

AB starts the baseline first. BA starts the updated worker first.
The AB and BA cells show baseline / updated medians for the first
request. The last two columns show median / p95 for the next
request. All intervals use milliseconds.

| Workload | AB | BA | Follow-up baseline | Follow-up updated |
| --- | ---: | ---: | ---: | ---: |
| One local | 21.570 / 2.045 | 19.703 / 2.409 | 1.662 / 2.492 | 1.377 / 2.978 |
| Two dependent locals | 18.488 / 1.606 | 21.337 / 1.976 | 1.607 / 2.038 | 1.210 / 1.890 |
| Name in a comment | 28.801 / 2.474 | 21.097 / 1.911 | 1.982 / 3.817 | 1.572 / 2.796 |
| Read an earlier local | 22.101 / 2.535 | 23.896 / 1.824 | 1.764 / 2.392 | 1.552 / 2.334 |
| Insert or delete lines | 25.334 / 2.310 | 21.624 / 2.157 | 1.773 / 2.379 | 1.474 / 2.208 |
| 500 extra assignments | 276.647 / 2.993 | 311.487 / 3.270 | 1.715 / 3.075 | 1.483 / 2.616 |
| Watched file | 19.274 / 1.994 | 28.100 / 2.150 | 2.000 / 3.664 | 1.672 / 4.617 |
| References | 24.488 / 4.781 | 24.258 / 4.946 | 3.662 / 5.838 | 3.121 / 4.723 |
| Nested capture | 17.950 / 19.814 | 19.233 / 22.265 | 1.810 / 2.559 | 1.585 / 2.754 |
| Parameters only | 1.900 / 1.768 | 2.612 / 2.758 | 1.599 / 2.430 | 1.476 / 3.541 |

For open symbol queries, the second request looks up an unchanged
neighbor. The watched-file test rewrites the file with CRLF line
endings and repeats the query. The reference test follows a read
back to its definition. We measure each separately from the first
request.

## What did we try?

1. **Test the previous control.** The [assignment study](matlab_assignment_edits.md)
   found little improvement when a change added or removed a local.
   In a fresh baseline run the first result took 32.092 / 80.302 ms
   over 32 edits. The neighbor took 1.683 / 2.494 ms. The first
   reference probe took 23.823 / 28.494 ms across eight edits.
2. **Limit a new name to the edited statements.** The first version
   checked every retained line for the name. The median fell from
   28.561 to 1.798 ms in 20 pairs. Adding a comment that mentioned
   the variable increased the updated time to 21.467 ms against a
   22.127 ms baseline, with only 11/20 wins.
3. **Ignore whole comment lines and group the names.** We checked
   that the commented edit agreed with MATLAB. One scan per new name
   took 308.05 microseconds for 32 locals in the second Node trial.
   One scan for the group took 105.75 microseconds. One local cost
   2.35 microseconds more. We kept the grouped version. The comment
   workload improved in 48/48 final pairs.
4. **Retain an ambiguous use.** Binding `abs` in a parent function
   can change `abs(v)` in a nested function from a call to variable
   indexing. Independent MATLAB parses confirmed both meanings.
   The server requests a full parse in either direction.
   In the first comparison the median increased 16.1%, from 18.530
   to 21.506 ms. The update won 14/48 pairs. We repeated this
   control separately with 64 pairs per launch order. Baseline
   median / p95 was 20.575 / 27.407 ms. The update took
   20.343 / 26.386 ms and won 61/128 pairs. The median paired
   change was a 0.068 ms increase. The repeat did not reproduce
   the initial slowdown. We found no consistent speed gain here.

## Can Serena reuse a selection within one edit?

After a reference request we timed two ways to follow the same read
back to its definition. One captured the open source again. The other
used the snapshot from the reference request. Both constructed a
`BoundPositionTarget` and called `resolve_definition`. No edit occurred
between the requests. We alternated the order separately for each
edit direction. Both methods had to return equal results and point
to the expected declaration.

| Session | Capture again (ms) | Reuse (ms) | Reuse wins |
| --- | ---: | ---: | ---: |
| First | 2.628 / 3.797 | 1.909 / 2.422 | 78/80 |
| Second | 1.806 / 3.073 | 1.414 / 2.259 | 77/80 |
| Pooled | 2.377 / 3.282 | 1.708 / 2.375 | 155/160 |

The median fell **28.2%**. Reuse won 78/80 when it ran first and
77/80 when it ran second. The median paired saving was 0.584 ms.
After an addition it won 79/80. After a removal it won 76/80.
The [observations](../_static/matlab-local-followup.csv) use
`first` for method order and `edit` for direction.

Use this pattern when the caller wants both answers for the same
revision. Here `declaration` and `read` are `NavigationPosition`
values in that revision. Capture a fresh source after the next edit.

```python
from solidlsp.navigation import BoundPositionTarget

nav = ls.get_authoritative_navigation()
source, view = nav.capture_source_view(relative_path)
refs = nav.resolve_references(
    BoundPositionTarget(source=source, position=declaration), include_imports=True
)
definition = nav.resolve_definition(BoundPositionTarget(source=source, position=read))
```

## Workloads and checks

- `replace-local` alternates a direct expression with
  `offset = x + N;` followed by `y = y - offset;`. Each addition
  uses the next even revision number. Direct expressions alternate
  between `abs(x)` and `sin(y)`.
- `local-chain` adds `adjusted = abs(offset);` and uses `adjusted`.
  `local-comment` mentions `offset` in an unchanged comment.
  `local-input` reads an existing local called `scale`.
- `local-insert` inserts or deletes the pair of statements before
  a retained assignment. `local-large` puts 500 assignments before
  the replacement. `disk-local` visits eight files and reverses the
  edit after each pass.
- `local-references` calls `set_file_buffer_contents` and
  `request_references_with_status`. The timer includes both calls.
  It checks complete coverage and the expected read. It then times
  `request_definition_with_status` and checks the declaration.
- `local-capture` keeps the nested use of `abs` described above.
  `replace` changes expressions using parameters only.

Symbol timing starts before the buffer or watched-file notification.
Disk writes finish first. The timer stops when Serena returns the
exact nested symbol or the depth-one disk result. The driver checks
coverage, matched root counts, qualified names, selection text and
version or disk evidence. It compares full result representations
between workers outside the timers. All completed pairs matched.

The [raw data](../_static/matlab-local-edits.csv) use milliseconds.
Pair by stage, mode, launch and round. The `first_ms` and `follow_ms`
columns give the two intervals described above. The `position`
column gives request order. The file includes 40 baseline rows, 80
pilot rows, 1,024 final worker rows and 256 control repeat rows.

## Reproduce

Use PowerShell with Python assertions enabled. Set `$base` to the
server checkout at `448f7cd` and `$new` to `411a447`. Install
dependencies in both. Keep each bundle with its own MATLAB directory.
Run from this Serena checkout with the project environment active.

```powershell
npm.cmd --prefix $base run package
npm.cmd --prefix $new run package
$compare = 'scripts/compare_matlab_symbols.py'
$matlab = 'C:\Program Files\MATLAB\R2026b'
$ab = @('--pair', 'base', '.', $base, '--pair', 'new', '.', $new)
$ba = @('--pair', 'new', '.', $new, '--pair', 'base', '.', $base)
$trials = @(
    @('replace-local', 64, 8, 32),
    @('local-chain', 64, 8, 24),
    @('local-comment', 64, 8, 24),
    @('local-input', 64, 8, 24),
    @('local-insert', 64, 8, 24),
    @('local-large', 8, 4, 16),
    @('disk-local', 8, 4, 32),
    @('local-references', 16, 4, 32),
    @('local-capture', 64, 8, 24),
    @('replace', 64, 8, 24)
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
    $work = @('--files', 64, '--folders', 8, '--rounds', 64)
    python $compare @pairs --matlab $matlab --edits local-capture @work --output "control$order.csv"
}
foreach ($run in 1, 2) {
    $work = @('--files', 16, '--folders', 4, '--rounds', 80)
    python $compare --pair new . $new --matlab $matlab --edits local-followup @work --output "follow$run.csv"
}
```

We used Windows 11 Pro, an Intel Core Ultra 9 285H, MATLAB R2026b,
Node 26.15.1 and Python 3.13.18. Workers used independent processes
and data directories with a common generated project per comparison.
They requested the full catalog before four discarded warmups. They
then took turns going first in each pair. Startup, initial indexing
and assertions fall outside the timings. The two final launch orders
ran concurrently in opposite workload order. Other tests overlapped
some sessions. We ran the control repeat separately. These timings
describe generated functions on one host. They do not measure the
frequency of eligible edits in other projects.

Ruff and type checks passed. The selected adapter and contract suites
passed 350 tests. Two safe-delete cases skipped because those refusals
cannot carry collisions. Three live tests passed, including a new
test for both reads of an extracted local, its declaration and the
restored input reference after inlining. The server passed 1,470
tests and matched 521 independent MATLAB edit comparisons.
