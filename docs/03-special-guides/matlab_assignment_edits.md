# MATLAB query latency after assignment edits

When a user replaced one assignment after 500 other assignments,
the median time to the first nested symbol fell from **264.193 to
2.665 ms**. The updated server won all 224 pairs across four edit
workloads. It won 112 when it ran first and 112 when it ran second.

We measured the two repositories separately. The server-only trials hold
Serena's runtime at `4f4df02b`. The [catalog trials](#full-catalog-queries)
hold the server fixed within each trial. This isolates the cost of
reading a package directory in Serena from the cost of a MATLAB
parse after an edit. Do not add the two reductions.

See [local variable edits](matlab_local_edits.md) for the follow-up on new bindings and references.

## Time from an edit to the first result

The baseline used MATLAB-language-server `488b65a`. The updated worker
used [the assignment updater](https://github.com/etabrail/MATLAB-language-server/blob/448f7cd603ddc9d0f2134db7aacc79b8f399a8c8/docs/assignment-edits.md).
Timing cells show median / inclusive p95 in milliseconds. A win means
that the new worker returned sooner in the same round. Saved time is
the median of the paired differences. Reduction compares pooled medians.

| Edit | Baseline | Updated | Wins | Saved (ms) | Reduction |
| --- | ---: | ---: | ---: | ---: | ---: |
| Replace one assignment | 21.598 / 59.513 | 2.362 / 5.208 | 64/64 | 19.904 | 89.1% |
| Alternate one and three | 26.268 / 58.835 | 2.976 / 6.145 | 64/64 | 23.470 | 88.7% |
| Replace on disk | 27.710 / 60.702 | 2.318 / 4.809 | 64/64 | 23.998 | 91.6% |
| Replace after 500 assignments | 264.193 / 379.169 | 2.665 / 5.562 | 32/32 | 261.423 | 99.0% |
| Add or remove a local | 19.087 / 28.595 | 18.417 / 29.842 | 24/48 | -0.192 | 3.5% |
| Change a number | 2.115 / 3.564 | 2.135 / 4.064 | 23/48 | -0.027 | -1.0% |

The first four workloads replace expressions that use existing
parameters. The last two are controls. The local variable changes
the set of bindings and needs MATLAB. A single decimal change in the
nested function can already use the token update on both servers.
Neither control showed a consistent win. The local edit reversed
direction between launch orders. The number change won 20 of 24
pairs when the updated worker ran first and only three when it ran
second. Its pooled p95 increased by 0.500 ms.

**Both changes together.** We repeated the one-to-three edit with
both updated repositories against both baselines. Across 48 fresh
pairs the median fell from 28.000 to 2.797 ms and p95 fell from
54.902 to 4.447 ms. The updated pair won all 48. The median fell
from 22.961 to 2.216 ms in AB and from 32.773 to 3.789 ms in BA.
The neighbor median rose from 1.765 to 1.814 ms. The catalog
optimization below does not apply to a single nested name.

### How the experiments changed the implementation

1. In a single baseline run, 24 one-line replacements took 20.989 ms
   at the median and 29.043 ms at p95. The unchanged neighbor took
   1.638 / 2.121 ms. We tested whether we could keep the old parse
   outside the changed line.
2. The one-line pilot reduced the median from 22.584 to 2.026 ms
   across 20 pairs. A second pilot alternated between one and three
   assignments. It won only 11 of 20 pairs, at 18.777 ms versus
   19.438 ms. We dropped the one-line limit.
3. The server identified the old and new spans between unchanged
   lines. It checked both sides against the parsed scope. Isolated Node
   measurements showed that this also rebuilt records for a one-digit
   change. At 500 extra assignments, that edit rose from 40.55 to
   74.60 microseconds. We kept the existing digit update and removed
   the line array copy. The repeat measured 39.00 microseconds against
   46.70 for the baseline. These times exclude MATLAB and transport.

### Launch order and follow-up requests

AB starts the baseline first. BA starts the updated worker first.
The first two columns show baseline / updated medians within that
launch order. The follow-up columns show pooled median / p95 for the
second request. All times are in milliseconds.

| Edit | AB | BA | Follow-up baseline | Follow-up updated |
| --- | ---: | ---: | ---: | ---: |
| Replace one assignment | 20.751 / 1.868 | 31.164 / 3.132 | 1.701 / 3.680 | 1.487 / 3.858 |
| Alternate one and three | 24.123 / 2.492 | 27.801 / 3.527 | 2.055 / 5.996 | 2.101 / 7.021 |
| Replace on disk | 33.501 / 2.263 | 23.242 / 2.367 | 2.152 / 4.233 | 1.878 / 5.033 |
| Replace after 500 assignments | 250.960 / 2.510 | 315.205 / 3.188 | 1.715 / 3.819 | 1.559 / 2.898 |
| Add or remove a local | 19.179 / 18.132 | 18.137 / 19.066 | 1.553 / 2.010 | 1.549 / 2.041 |
| Change a number | 2.255 / 2.261 | 1.994 / 2.080 | 1.605 / 2.897 | 1.570 / 2.959 |

The open-buffer follow-up queries an unchanged neighbor. The disk
follow-up rewrites the file with CRLF endings and repeats the query.
The server can already reuse normalized text in this case. These
follow-ups did not show a consistent reduction across workloads.

### What changed in each round?

- `replace` cycles through an addition, `abs(x)`, a subtraction
  and `sin(y)` between a stable call and its nested declaration.
  `replace-large` adds 500 assignments before that change.
- `replace-span` adds two more assignments on even revisions.
  `replace-local` instead introduces `offset` and uses it in the
  next assignment. Odd revisions remove the local variable.
- `disk-replace` cycles through the indexed files. A pass through
  16 files advances the expression once. Each round writes the
  changed text before the timer starts.
- `literal` changes the number in the body of the nested function.
  The four warmups include its initial declaration.

For open files, timing starts before the change notification and
ends when Serena returns the exact nested symbol. For disk files,
timing starts before the watched-file notification and ends after
the exact depth-one query. The driver checks the version or disk
evidence, complete coverage, matched root count, qualified names
and the text at the nested selection. Both workers must return
identical result representations for both requests.

[Edit measurements](../_static/matlab-assignment-edits.csv) contain
24 baseline rows, 80 one-line pilot rows, 640 server comparison
rows and 96 combined rows.
Pair by `stage`, `mode`, `launch` and `round`. The `change_to_result`
and `warm` columns hold the first and second timings. For disk runs
these correspond to `changed` and `crlf` in the driver.

## Full catalog queries

The [previous directory trial](matlab_symbol_admission.md) shared
a listing when a response included at least 16 files from a local
directory. With four or eight functions per package, even a complete
catalog used an individual path lookup for every file. We compared
the two methods on 256 indexed functions spread across 64 or 32
packages.

**Pilot.** We lowered the minimum to four in `resolve_siblings` for
all callers. Both workers used server `488b65a`. For four files per
package the full median fell from 42.925 to 34.852 ms with 42/48
wins. With eight it fell from 47.275 to 31.462 ms with 48/48 wins.
Exact names, suffixes and misses did not show a consistent gain.

**Scope the change.** The pilot measured complete packages. It gave
no evidence for changing navigation or filtered queries that can
return a small subset of a large directory. We kept the lower minimum
only for unfiltered workspace queries for all symbols. Both workers
in this repeat used server `448f7cd`.

| Files per package | Request | Baseline | Updated | Wins | Reduction |
| ---: | --- | ---: | ---: | ---: | ---: |
| 4 | Exact | 2.570 / 3.247 | 2.428 / 2.970 | 31/48 | 5.5% |
| 4 | Suffix | 1.787 / 2.429 | 1.758 / 2.363 | 25/48 | 1.6% |
| 4 | Miss | 0.915 / 1.774 | 0.848 / 1.635 | 27/48 | 7.3% |
| 4 | All | 41.576 / 56.246 | 36.897 / 46.731 | 39/48 | 11.3% |
| 8 | Exact | 2.691 / 3.241 | 2.626 / 3.290 | 24/48 | 2.4% |
| 8 | Suffix | 1.896 / 2.576 | 1.823 / 2.591 | 25/48 | 3.9% |
| 8 | Miss | 0.906 / 1.274 | 0.851 / 1.424 | 26/48 | 6.1% |
| 8 | All | 40.406 / 57.779 | 26.840 / 36.613 | 48/48 | 33.6% |

For four files per package the new client won 20/24 in AB and
19/24 in BA. The median saving within a pair was 6.174 ms. For eight
files it won every pair and saved 15.509 ms at the median. The three
small queries return at most one file. They cannot share a directory
listing. We attribute the gain to full queries only. These runs did
not test packages with many unrelated files.

The [query adapter](../../src/solidlsp/language_servers/matlab_symbol_query.py)
requests this path only for a full catalog. The [source table](../../src/solidlsp/language_servers/matlab_sources.py)
keeps the existing restrictions on trusted Windows workspaces,
local paths, ordinary files and the number of entries inspected.
It still resolves reparse points and remaining paths individually.
Directory entries live for one response. The test repeats the request
after redirecting the package outside the workspace. It checks ignores
and ordering for both four and twenty files.

The [catalog measurements](../_static/matlab-sibling-trials.csv)
contain 384 worker rows. `four` identifies the pilot. `catalog`
identifies the final comparison. `mode` gives the package count.
Each round runs an exact lookup (`warm`), suffix, miss and full
catalog (`all`) in sequence. It checks coverage, counts and names.
The full results must agree across workers.

## Reproduce

Each pair used independent Python, Node and MATLAB sessions with a
shared generated project and separate data directories. Each worker
requested the full index before the trials. We dropped four warmups
per launch order. The workers ran serially within each comparison
and alternated the first request each round. `position` records this
order. Timings exclude project creation, process startup, initial
indexing, assertions and pair comparisons.

We used Windows 11 Pro, an Intel Core Ultra 9 285H, Python 3.13.18,
Node 26.15.1 and MATLAB R2026b. Test runs and some independent
comparisons overlapped on the host. Compare workers within the
same trial. These samples describe serial queries on generated
files. They do not estimate the frequency of eligible edits, the
cost of startup or performance on other operating systems.

Use PowerShell with assertions enabled. Set `$old` to Serena
`4f4df02b`, `$base` to server `488b65a` and `$new` to server
`448f7cd`. Install the server dependencies in each checkout.
Run from the new Serena checkout with its Python environment active.

```powershell
npm.cmd --prefix $base run package
npm.cmd --prefix $new run package
$compare = 'scripts/compare_matlab_symbols.py'
$matlab = 'C:\Program Files\MATLAB\R2026b'
$trials = @(
    @('replace', 64, 8, 32),
    @('replace-span', 64, 8, 32),
    @('disk-replace', 16, 8, 32),
    @('replace-large', 8, 4, 16),
    @('replace-local', 64, 8, 24),
    @('literal', 64, 8, 24)
)
foreach ($order in 'AB', 'BA') {
    $a = @('--pair', 'base', $old, $base)
    $b = @('--pair', 'new', $old, $new)
    $pairs = if ($order -eq 'AB') { $a + $b } else { $b + $a }
    foreach ($trial in $trials) {
        $mode, $files, $folders, $rounds = $trial
        $work = @('--files', $files, '--folders', $folders, '--rounds', $rounds)
        python $compare @pairs --matlab $matlab --edits $mode @work --output "$order-$mode.csv"
    }
}
foreach ($order in 'AB', 'BA') {
    $a = @('--pair', 'base', $old, $base)
    $b = @('--pair', 'new', '.', $new)
    $pairs = if ($order -eq 'AB') { $a + $b } else { $b + $a }
    $work = @('--files', 64, '--folders', 8, '--rounds', 24)
    python $compare @pairs --matlab $matlab --edits replace-span @work --output "combined$order.csv"
}
foreach ($order in 'AB', 'BA') {
    $a = @('--pair', 'base', $old, $new)
    $b = @('--pair', 'new', '.', $new)
    $pairs = if ($order -eq 'AB') { $a + $b } else { $b + $a }
    foreach ($folders in 64, 32) {
        $work = @('--files', 256, '--folders', $folders, '--rounds', 24)
        python $compare @pairs --matlab $matlab @work --output "catalog$order-$folders.csv"
    }
}
```

Ruff and type checks passed. The MATLAB adapter and contract suite
passed 1,044 tests. Two cases skipped because safe delete refusals
cannot carry collisions. We selected six of 34 live tests. All six
passed, including the end-to-end symbol query test. The server passed
1,469 tests and matched fresh MATLAB results on 385 successive edits.
