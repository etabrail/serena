# MATLAB symbol queries after file and buffer edits

After an edit changed indentation, blank lines and comments,
the median time from the disk notification to the first matching
workspace result fell from **23.601 to 2.302 ms**. With 500 extra
assignment lines it fell from **399.580 to 5.109 ms**. The updated
server won all 96 paired comparisons across these two workloads.

We used the same Serena runtime (`7995988c`) for each worker.
We compared MATLAB-language-server `552d623` with [the updated
server](https://github.com/etabrail/MATLAB-language-server/blob/488b65a6ebab53cad550c4852b5dd644c7548842/docs/watched-edits.md).
The [earlier file visit study](matlab_file_visits.md) measured the
first addition of a nested function. We separated that case from
changing an existing declaration and from formatting a function.

## Time to the first result

Each timing cell gives the median / inclusive p95 in milliseconds.
Saved time is the median of the within-round differences. The last
column compares the two pooled medians. A win means that the new
worker returned the result sooner in the same round.

| Change | Baseline | Updated | Wins | Saved (ms) | Reduction |
| --- | ---: | ---: | ---: | ---: | ---: |
| Rename on disk | 23.990 / 57.954 | 2.484 / 3.108 | 64/64 | 21.616 | 89.6% |
| Indent on disk | 25.154 / 57.497 | 2.313 / 3.475 | 64/64 | 22.393 | 90.8% |
| Format on disk | 23.601 / 58.682 | 2.302 / 3.338 | 64/64 | 21.121 | 90.2% |
| Format large file on disk | 399.580 / 549.335 | 5.109 / 8.137 | 32/32 | 395.207 | 98.7% |
| Format open buffer | 27.083 / 59.848 | 2.453 / 3.006 | 64/64 | 24.072 | 90.9% |
| Add nested function on disk | 22.756 / 27.586 | 23.200 / 28.391 | 21/48 | -0.162 | -1.9% |

The updated server won all 288 pairs across the first five workloads.
It won 144 when it ran first and 144 when it ran second. A new nested
declaration still needs a MATLAB parse. The updated server won
21 of 48 pairs for this control. Its pooled median rose by 0.444 ms.
It won 8/24 pairs in AB and 13/24 in BA. We found no consistent
speedup for first additions.

## Launch order and follow-up requests

AB starts the baseline worker first. BA starts the updated worker
first. The first two timing columns give the medians for the first request,
always in baseline / updated order.
The last two columns show the pooled median / p95 of the second
request. All times are in milliseconds.

| Change | AB | BA | Follow-up baseline | Follow-up updated |
| --- | ---: | ---: | ---: | ---: |
| Rename on disk | 24.125 / 2.507 | 23.707 / 2.469 | 2.301 / 2.877 | 2.191 / 2.916 |
| Indent on disk | 37.102 / 2.512 | 21.785 / 2.158 | 2.304 / 3.524 | 1.994 / 3.093 |
| Format on disk | 24.314 / 2.346 | 20.883 / 2.266 | 2.178 / 3.154 | 1.875 / 2.482 |
| Format large file on disk | 408.838 / 4.594 | 377.705 / 6.254 | 3.019 / 5.978 | 3.311 / 6.535 |
| Format open buffer | 36.174 / 2.541 | 23.438 / 2.310 | 1.906 / 2.441 | 1.728 / 2.838 |
| Add nested function on disk | 23.884 / 24.338 | 19.338 / 19.184 | 2.129 / 2.716 | 2.286 / 2.883 |

For a disk edit the second request follows a rewrite of the same file
with CRLF line endings. For the open buffer it reads an unchanged
neighbor. Both servers can already reuse the normalized disk text.
For the large functions this second median rose by 0.293 ms.
Each worker won 16 of 32 pairs. The first request accounts for
the measured speedup.

## Attempts

1. **Reuse an existing function parse on disk.** The first 12-file
   trial mixed new and existing declarations. The first eight
   measured changes created a nested function. The updated server
   won three pairs. The next 28 changed an existing declaration.
   It won all 28. We changed the driver to start with a nested
   function on disk. This removed the dependency on earlier visits.
   The rename median fell from 19.735 to 2.013 ms over 20 new pairs.
2. **Adjust indentation alone.** When each line stayed in place,
   the median fell from 19.494 to 2.149 ms. When blank lines and
   comments moved code, the candidate won 8/16 pairs. We dropped
   this version.
3. **Match the code across line moves.** The combined edit fell from
   19.229 to 1.938 ms on 16 files. In an open file it fell from
   20.418 to 2.186 ms. This version checked unchanged lines too.
   The server measurements identified extra work on a digit edit
   near the end of a long function.
4. **Skip the unchanged prefix.** We kept this version after the
   isolated Node comparison. We reran the six workloads in fresh
   processes with both launch orders. The tables above use only
   these runs.

## Workloads and checks

[The driver](../../scripts/compare_matlab_symbols.py) creates a new
project for each comparison. Each worker has its own Python, Node
and MATLAB processes and data directory. It first requests the
complete workspace catalog. The workers share the project files.
They run serially and alternate who goes first each round. We discard
four warmup rounds in each launch order.

- `disk-rename` changes the nested name, its call and an integer.
  Each measured change visits a different indexed file.
- `disk-indent` alternates between four and two spaces per level.
  `disk-format` also adds or removes two comments and a blank line.
  Each pass through the files reverses the change. `disk-format-large`
  adds 500 assignment lines to both versions.
- `format` applies the combined edit repeatedly in one open buffer.
  It changes the document version each time.
- `disk` introduces a nested function in a previously simple function.
  We use enough files to avoid revisits in the final runs.

Disk timing starts after the write, before the watched-file notification.
It stops after Serena admits the first exact workspace result at depth
one. Open timing starts before the change notification and stops after
the exact nested symbol arrives. Both timers exclude session startup,
index construction, test assertions and result comparison.

The driver checks complete coverage, one matched root, qualified names
and the text at the nested selection range. It checks the submitted
version for an open file. It checks for distinct disk evidence after
the line-ending change. Both workers must return identical result
representations for both requests in each round. All matched.

The [CSV](../_static/matlab-watched-edits.csv) includes 1,264 worker
rows. Pair by `trial` and `round`. `position` records request order.
`launch` records startup order. `stage` identifies the four attempts
above as `gate`, `indent`, `layout` and `final`. `variant` identifies
the baseline (`base`) and that stage's candidate (`new`). The disk
columns are `changed` and `crlf`. The open columns are
`change_to_result` and `warm`. All intervals use milliseconds.

## Reproduce

Use PowerShell with Python assertions enabled. Set `$base` and
`$new` to the two server checkouts with dependencies installed.
Keep each bundle with its MATLAB directory. Run from this Serena
checkout with the project environment active.

```powershell
npm.cmd --prefix $base run package
npm.cmd --prefix $new run package
$compare = 'scripts/compare_matlab_symbols.py'
$matlab = 'C:\Program Files\MATLAB\R2026b'
$ab = @('--pair', 'base', '.', $base, '--pair', 'new', '.', $new)
$ba = @('--pair', 'new', '.', $new, '--pair', 'base', '.', $base)
$trials = @(
    @('format', 'disk-format', 16, 8, 32),
    @('big', 'disk-format-large', 8, 4, 16),
    @('rename', 'disk-rename', 256, 32, 32),
    @('indent', 'disk-indent', 16, 8, 32),
    @('open', 'format', 64, 8, 32),
    @('add', 'disk', 64, 8, 24)
)
foreach ($order in 'BA', 'AB') {
    $pairs = if ($order -eq 'AB') { $ab } else { $ba }
    foreach ($trial in $trials) {
        $name, $mode, $files, $folders, $rounds = $trial
        $work = @('--files', $files, '--folders', $folders, '--rounds', $rounds)
        $csv = $name + 'Final' + $order + '.csv'
        python $compare @pairs --matlab $matlab --edits $mode @work --output $csv
    }
}
```

We used Windows 11 Pro, an Intel Core Ultra 9 285H, MATLAB R2026b,
Node 26.15.1 and Python 3.13.18. Other tests ran during part of the
study. Each order used one pair of sessions per workload. These trials
describe the latency of a serial request on generated files. They do
not estimate the share of user edits that qualify for reuse.

Ruff and type checks passed. The MATLAB adapter, external target
and contract tests passed 986 cases. Two cases skipped because
safe delete refusals cannot carry collisions. Six live MATLAB tests
passed, including the end-to-end symbol query test.
