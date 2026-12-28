# MATLAB workspace symbol queries after indexing

A full workspace query fell from **164.409 to 84.498 ms** at the
median on 1,024 functions in eight packages. The new pair won all
24 rounds. With four functions per package the median fell 8.0%.
These results measure requests in a running session. They exclude
startup, indexing, body reads and rendering.

See the [follow-up on edits in 4,096 packages](matlab_symbol_edits.md) for the first lookup after a change.

## Live comparison

The baseline used Serena `59b643a3` and MATLAB-language-server
`2520e30`. Both workers ran on Windows 11 Pro with an Intel Core
Ultra 9 285H, MATLAB R2026b, Node 26.15.1 and Python 3.13.18.
Each worker used its own built server, MATLAB process and data
directory. Both read the same generated project.

Each worker first requested a complete workspace catalog. We discarded
four warmup rounds. We alternated the first worker in each measured
round. Each worker requested an exact name, a qualified suffix, a
missing exact name and all symbols in that order. For example, the
first round used `model.part0.calc0`, `part0.calc0` and
`model.part0.calc0Missing`. The two lookups run at different points
in the round. Compare each lookup with its counterpart in the other
worker.

The timer covers `request_symbol_query` through file admission.
The driver checked coverage, root counts and qualified names outside
the timer. It compared the full result representations in each pair.
All matched. Each cell gives median / inclusive p95 in ms.
Reductions compare medians. A win means a shorter time in the same round.

| Files / packages | Query | Baseline | Updated | Reduction | Wins |
| --- | --- | ---: | ---: | ---: | ---: |
| 1,024 / 8 | Exact | 5.408 / 6.629 | 4.781 / 5.616 | 11.6% | 21/24 |
| | Suffix | 3.353 / 3.992 | 2.767 / 3.517 | 17.5% | 22/24 |
| | Miss | 1.812 / 2.779 | 1.307 / 2.231 | 27.9% | 22/24 |
| | All | 164.409 / 196.759 | 84.498 / 97.789 | 48.6% | 24/24 |
| 512 / 128 | Exact | 3.099 / 3.662 | 2.718 / 3.054 | 12.3% | 23/24 |
| | Suffix | 2.230 / 2.530 | 1.560 / 1.928 | 30.0% | 23/24 |
| | Miss | 1.158 / 1.646 | 0.828 / 1.109 | 28.4% | 22/24 |
| | All | 77.789 / 86.874 | 71.547 / 78.656 | 8.0% | 22/24 |

The median saving within a pair was 87.291 ms for the larger catalog
and 6.535 ms for the smaller one. The larger catalog improved in
12/12 rounds in each order. The smaller one improved in 10/12 when
the updated worker went first and 12/12 when it went second.
An earlier live pilot with 256 functions in one package took
43.369 / 46.616 ms before and 21.778 / 28.151 ms after the change.
It improved in all 16 pairs.

## What changed the time

A baseline run with 4,096 separate packages spent 627 of 656 ms
at the median outside the server exchange. We then profiled four
warmups and six rounds with 512 packages. File admission accounted
for 1.021 s of 1.451 s in response decoding. It included 0.331 s
in ignore checks and 0.206 s in repository path conversion. We ran
the comparisons without the profiler.

1. **Reuse the repository prefix.** For normalized paths under the
   exact repository prefix, use the suffix directly. Keep relative
   path conversion for aliases and other roots. In 12 rounds with
   512 nested packages this reduced the median full request from
   93.983 to 82.980 ms. It won nine pairs.
2. **Resolve each configured folder once across the folder lists.**
   The indexed and complete lists often contain the same root. Share
   the result within one request. In the second pilot these two
   changes together reduced the median full request from 147.475 to
   133.545 ms with 1,024 separate packages. They won 11 of 12 pairs.
3. **Share directory listings.** With at least 16 requested names
   in a local folder, a trusted Windows workspace can use the same
   bounded directory scan as navigation. An ordinary file supplies
   its resolved path and file type. Reparse points, alternate spellings
   and remaining files use individual lookups. The adapter still checks
   scope, resolved containment and ignore rules in response order.
   No directory entry survives the request.
   To isolate this change we ran the same updated server twice.
   Both clients used the prefix and folder changes. Only one shared
   directory listings. At 512 functions across eight packages the full
   median fell from 64.599 to 33.781 ms. It won 20/20 pairs. The p95
   fell from 72.433 to 42.143 ms. The single exact query rose from
   3.790 to 4.019 ms with nine wins. That query returns one file and
   cannot use a shared listing.
4. **Double the worker count.** For separate packages the directory
   listing cannot help. We tried eight workers for individual lookups.
   At 1,024 nested packages the full median fell from 174.500 to
   168.701 ms in the first 15 rounds. The eight-worker client won
   14 pairs. In 24 new rounds with reversed starting order it rose
   from 145.410 to 148.879 ms and won five pairs. At 32 packages the
   repeat rose from 6.158 to 6.521 ms. Keep four workers.

## Separate the two repositories

The indexed TypeScript harness supplied parsed declarations for
one function per package. The nested layout adds two outer packages
and directories with spaces and an accented character. Each round
committed a new parse of one fixture. It then queried that function,
a different function and the full catalog. The timers excluded the
commit. We rotated the four combinations across 24 rounds at 1,024
nested packages. The table gives medians in ms.

| Variant | After change | Warm exact | All | Client time in all |
| --- | ---: | ---: | ---: | ---: |
| Baseline | 6.711 | 2.236 | 187.217 | 178.945 |
| Server only | 6.189 | 1.910 | 189.338 | 180.625 |
| Client only | 6.639 | 2.247 | 174.559 | 165.886 |
| Both | 6.223 | 1.930 | 171.355 | 162.480 |

The server accounted for most of the lookup gain. The client accounted
for most of the full catalog gain. The server alone increased the full
median by 2.121 ms. The [server report](https://github.com/etabrail/MATLAB-language-server/blob/main/docs/symbol-query-costs.md)
covers component matching and the extra index trial.

On 4,096 separate packages the first exact query after a change
took 19.836 ms before and 19.924 ms after. It improved in only
three of twelve pairs. Warm exact queries fell from 4.285 to
3.926 ms with nine wins. The full query fell from 666.531 to
610.881 ms with ten wins. At eight packages the full median fell
from 1.669 to 1.545 ms, but p95 rose from 2.645 to 2.843 ms.
The samples come from one host with a warm file cache. The live
runs reuse sessions. They give limited evidence about tail latency
or other machines.

## Reproduce the study

Use a Python 3.13 Serena environment with assertions enabled. Check
out the two baselines in sibling folders. Install the server dependencies
in each checkout. Run these commands from the updated Serena checkout.
Keep each built bundle with its own MATLAB folder.

```powershell
$old = '../base-client'
$base = '../base-server'
$new = '../MATLAB-language-server'
$compare = 'scripts/compare_matlab_symbols.py'
$matlab = 'C:\Program Files\MATLAB\R2026b'
npm.cmd --prefix $base run package
npm.cmd --prefix $new run package
$pair = @('--pair', 'base', $old, $base, '--pair', 'both', '.', $new)
python $compare @pair --matlab $matlab --files 1024 --folders 8 --rounds 24 --output dense.csv
python $compare @pair --matlab $matlab --files 512 --folders 128 --rounds 24 --output sparse.csv
python $compare @pair --matlab $matlab --files 256 --folders 1 --rounds 16 --output live-pilot.csv
python $compare --pair base $old $base --pair server $old $new --pair both . $new --pair client . $base --files 1024 --layout nested --rounds 24 --output factor.csv
python $compare --pair both . $new --pair base $old $base --files 8 4096 --rounds 12 --output scale.csv
```

The [raw CSV](../_static/matlab-symbol-admission.csv) combines the
14 trials. It contains 1,800 rows and 4,398 timed requests, excluding
warmups and decoder replays. Group by `trial`, `files` and `round`. The `position` column
gives the execution order after the four warmups. All times are in ms. A blank cell means that
the trial omitted that measurement. The `client` column subtracts the
stdio exchange from `all`. The `catalog` column times a separate replay
of catalog decoding before admission. Do not add these intervals.

| Trial | Variants in worker launch order |
| --- | --- |
| `pilot` | Original pair, component matcher only, prefix only. |
| `roots` | Original pair, updated server only, prefix and folder reuse only, both changes together. |
| `live-pilot`, `dense`, `sparse` | Original pair then updated pair in live sessions. |
| `siblings` | Updated pair then updated server with the prefix and folder reuse client. |
| `factor` | Original pair, server only, updated pair, client only. |
| `scale` | Updated pair then original pair. |
| `alternatives` | Updated pair, extra server name index, eight client workers. |
| `lookups` | Extra name index, updated server, original server. All used the updated client. |
| `threads` | Eight workers then four. Both used the updated server. |
| `order` | Original server, updated server, one sort. All used the updated client. |
| `repeat` | One sort, original server, updated server. |
| `rotate` | Updated server, one sort, original server. |

The `base` label denotes the control within a trial. It denotes the
updated pair for `alternatives`, `threads` and all lookup-only trials. In `siblings`
it denotes the client before directory sharing on the updated server.
The exploratory variants used temporary checkouts. The server report
describes the lookup-only runs and the single-sort variant. To repeat
the eight-worker experiment, change `workers` in
`MatlabSourceTable.resolve_paths` from 4 to 8. To repeat the
directory comparison, use the same prefix and folder changes in
both clients. Leave `siblings` empty in the control for symbol queries.

## Verification

The Serena adapter and request selection reported 323 passes and
three skips. The navigation, symbol coverage and test impact
contracts and the live end-to-end symbol test passed 49 checks.
The new package test checks file order, ignore patterns and redirection
of a previously admitted directory to a location outside the workspace.
Ruff and both type checks passed. The server passed its live bundle
probe and 1,450 tests. The pair retains protocol version 56.
