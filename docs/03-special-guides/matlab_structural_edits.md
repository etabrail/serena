# Structural edits in an open MATLAB buffer

In a 4,096-file workspace, the median time from a structural edit to
the first result fell from 29.901 to **4.346 ms**. Each edit added
or removed one assignment, renamed a nested function and its call,
and changed a number. The timer runs from the editor change through the
first exact workspace symbol result. It excludes opening the file,
starting MATLAB and indexing the workspace.

See [replacing assignments](matlab_assignment_edits.md) for changes to existing expressions.

The [previous comparison](matlab_fresh_edits.md) found no consistent
gain when a change moved the nested declaration to a different line.
The [server study](https://github.com/etabrail/MATLAB-language-server/blob/f9265675071f4830540ab685e784923a8170c575/docs/structural-edits.md)
explains the experiments with earlier parses, direct statement updates
and nested blocks. A key test was to grow the file on every edit.
A server that remembered two shapes could handle the alternating case
but gained little when the file kept growing.

## Time to the first result

Both workers used Serena `3c9ff140`. We compared server `893bc05`
with `f926567`. Timing cells give median / inclusive p95 in ms. A win
means the new worker finished sooner in the same round. The saving
is the median of baseline minus new time within pairs, in ms.

| Trial | Edit | Baseline | New | Wins | Saved | Median reduction |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| `scale` | Toggle one assignment, 4,096 files | 29.901 / 52.141 | 4.346 / 6.459 | 80/80 | 25.230 | 85.5% |
| `toggle` | Toggle one assignment, 64 files | 20.528 / 62.535 | 2.160 / 3.245 | 64/64 | 18.567 | 89.5% |
| `undo` | Toggle only the assignment | 19.969 / 46.606 | 1.736 / 2.754 | 48/48 | 18.180 | 91.3% |
| `grow` | Append one assignment | 24.906 / 58.593 | 1.852 / 3.108 | 64/64 | 22.739 | 92.6% |
| `remove` | Remove one assignment | 24.865 / 59.278 | 1.980 / 3.109 | 64/64 | 22.775 | 92.0% |
| `large` | Append after 500 assignments | 289.988 / 312.450 | 3.303 / 5.841 | 32/32 | 286.480 | 98.9% |
| `nested` | Grow the nested body | 24.273 / 40.373 | 2.152 / 3.202 | 48/48 | 22.491 | 91.1% |
| `conditional` | Toggle one if block | 18.949 / 55.435 | 1.886 / 3.018 | 48/48 | 16.932 | 90.0% |
| `branch` | Append a new if block | 32.763 / 62.599 | 2.296 / 4.473 | 48/48 | 29.651 | 93.0% |
| `loop` | Toggle a for loop | 19.831 / 29.150 | 20.494 / 26.197 | 23/48 | -0.086 | -3.3% |
| `fresh` | Change tokens only | 1.747 / 2.235 | 1.663 / 2.343 | 27/48 | 0.082 | 4.8% |

The new server finished sooner in all 496 pairs across the nine
supported structural workloads. The large function kept 500
unchanged assignment lines. Its median
fell 98.9% when each version added another assignment. The loop control
introduces a variable and still goes to MATLAB. Its median rose by
0.663 ms. The direction changed with launch order. The `fresh`
control exercises the existing update for names and numbers. We draw
no speed conclusion for either control.

## Launch order and neighbor query

The first two columns of results show the median for the edited
function in each launch order, in ms. AB starts the baseline worker
first. BA reverses that order. The next query targets `calc1.m`,
which stays unchanged. The last two columns give that query's
pooled median / p95 in ms.

| Trial | AB baseline / new | BA baseline / new | Neighbor baseline | Neighbor new |
| --- | ---: | ---: | ---: | ---: |
| `scale` | 29.200 / 4.398 | 31.304 / 3.870 | 2.980 / 4.017 | 2.561 / 4.076 |
| `toggle` | 20.528 / 2.163 | 20.501 / 2.126 | 1.632 / 2.359 | 1.327 / 1.820 |
| `undo` | 20.914 / 1.713 | 19.802 / 1.769 | 1.609 / 1.998 | 1.129 / 1.573 |
| `grow` | 26.115 / 1.852 | 24.452 / 1.851 | 1.568 / 2.148 | 1.296 / 1.737 |
| `remove` | 24.790 / 1.818 | 25.155 / 2.266 | 1.721 / 2.210 | 1.320 / 1.849 |
| `large` | 291.108 / 3.142 | 289.988 / 3.628 | 1.719 / 3.462 | 1.489 / 2.035 |
| `nested` | 25.157 / 2.129 | 23.573 / 2.156 | 1.653 / 1.941 | 1.427 / 1.843 |
| `conditional` | 19.301 / 1.938 | 18.152 / 1.862 | 1.492 / 2.181 | 1.305 / 1.630 |
| `branch` | 30.934 / 2.013 | 34.875 / 2.829 | 1.762 / 2.512 | 1.488 / 2.126 |
| `loop` | 20.768 / 19.769 | 19.397 / 20.855 | 1.772 / 2.231 | 1.673 / 2.237 |
| `fresh` | 1.832 / 1.684 | 1.627 / 1.613 | 1.210 / 1.643 | 1.144 / 1.556 |

The neighbor median fell by 0.066 ms for `fresh` and by up to
0.480 ms for `undo`. Each result includes
the effect of worker order and other activity on this machine.

## Method

The driver builds a separate tree for each trial. Each pair shares
the tree and uses separate persistent MATLAB and Node sessions.
We waited for the full index and opened `calc0.m` once. We queried
it at version 1 and discarded four edit rounds. The first measured
version was 6. We rotated the first worker every round.

The driver sends the whole buffer with `didChange`. It requests the
nested symbol immediately. The first timer includes the notification,
index update and workspace request. A second timer covers the neighbor
query. Outside the timers, the driver checks complete coverage, the
submitted version, the exact qualified names and the text at the
selection range. It compares both result representations between
workers, including the declaration ranges.

Most trials change the nested name, its direct call and a numeric value
on every edit. The structural change occurs before that declaration
unless the trial edits the nested body.

- `structure` toggles `y = abs(y);`. The `undo` mode keeps the name
  and value constant so it returns to the exact earlier text.
- `grow` appends one assignment with a new integer per version.
  `shrink` removes one per version and ends with none.
  `grow-large` starts with 500 additional assignments.
- `nested-body` adds one assignment inside the nested function.
  `block` toggles a three-line `if`. `new-block` appends a new
  `if` with a different threshold on every edit.
- `loop` toggles a three-line `for`. `fresh` keeps the line count
  constant.

We used Windows 11 Pro, an Intel Core Ultra 9 285H, MATLAB R2026b,
Node 26.15.1 and Python 3.13.18. Other tests ran on the host during
parts of the study. Each order used one pair of sessions. Results
describe serial symbol queries on this machine. They do not measure
diagnostic latency, typing throughput or the share of real edits
that qualify.

## Data

The [CSV](../_static/matlab-structural-edits.csv) records 1,760 worker
rows from 876 rounds in 33 trials. Pair by `stage`, `trial` and `round`.
The `position` column records the request order. `change_to_result`
and `warm` are milliseconds. Use only `stage == "final"` for the tables
above. The final comparisons contain 592 pairs.

- `baseline` ran the previous structural workload.
- `history` retained one earlier parse. `initial` compared the first
  statement updater with the baseline and, in two trials, history.
- `ordered` fixed block order and supported nested bodies. The nested
  workload exposed a missed update when a number changed above the
  insertion. We repeated these five trials with the final build.

## Reproduce

Set `$base` and `$new` to the two server checkouts with dependencies
installed. Keep each bundle with its own MATLAB folder. Run the commands
from this Serena checkout in an environment with Python assertions
enabled. Each command writes one trial file.

```powershell
npm.cmd --prefix $base run package
npm.cmd --prefix $new run package
$compare = 'scripts/compare_matlab_symbols.py'
$matlab = 'C:\Program Files\MATLAB\R2026b'
$ab = @('--pair', 'base', '.', $base, '--pair', 'new', '.', $new)
$ba = @('--pair', 'new', '.', $new, '--pair', 'base', '.', $base)
$trials = @(
    @('scale', 'structure', 4096, 40, 4096),
    @('toggle', 'structure', 64, 32, 8),
    @('undo', 'undo', 64, 24, 8),
    @('grow', 'grow', 64, 32, 8),
    @('remove', 'shrink', 64, 32, 8),
    @('large', 'grow-large', 32, 16, 8),
    @('nested', 'nested-body', 64, 24, 8),
    @('conditional', 'block', 64, 24, 8),
    @('branch', 'new-block', 64, 24, 8),
    @('loop', 'loop', 64, 24, 8),
    @('fresh', 'fresh', 64, 24, 8)
)
foreach ($order in 'AB', 'BA') {
    $pair = if ($order -eq 'AB') { $ab } else { $ba }
    foreach ($trial in $trials) {
        $name, $mode, $files, $rounds, $folders = $trial
        $work = @('--files', $files, '--rounds', $rounds, '--folders', $folders)
        python $compare @pair --matlab $matlab --edits $mode @work --output "$name$order.csv"
    }
}
```

## Checks

Ruff and the type checks passed. The MATLAB adapter and contract
selection passed 1,018 tests. Two cases skipped because safe delete
refusals cannot carry collisions. Six live tests passed. The live
server bundle resolved `bundleProbe.m` with protocol 56.

We also generated all 296 versions from the ten distinct 64-file
and 32-file sequences, including warmups. We parsed each version
independently in MATLAB. We used the first result of each sequence
as a starting point. All 259 local updates matched the corresponding
MATLAB result after excluding `timeToIndex`. The remaining 27 changes
toggled loops. All 27 used the MATLAB path.
