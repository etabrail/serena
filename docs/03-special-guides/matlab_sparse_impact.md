# MATLAB sparse references and test impact

See the [follow-up on one to four hits in large workspaces](matlab_few_hits.md).

The updated pair cut median live latency **43.4%** for a reference
search with one hit in each of 256 files. It cut latency **36.8%**
for impact through 32 indirect callers and **30.0%** for 64 direct
callers. Four hits among 512 files saved only 0.240 ms.

The largest gain came from reducing Windows file lookups when many
files share a directory. The server also reduced repeated work
during reverse traversal. Small result sets still pay the cost
of searching a workspace.

## Live MATLAB R2026b

Times show the median and inclusive p95 in milliseconds for the full
query. Wins compare the updated pair with Base in the same round.
We started fresh sessions in the opposite order for the two repeats.

| Trial | Workload | First build | Base | New | Wins |
| --- | --- | --- | ---: | ---: | ---: |
| liveWide | 256 callers | Base | 53.214 / 62.385 | 28.566 / 34.290 | 47/48 |
| liveSwap | 256 callers | New | 55.421 / 59.278 | 33.083 / 39.297 | 48/48 |
| liveImpact | 32 indirect tests | New | 25.341 / 29.904 | 15.633 / 20.462 | 48/48 |
| liveRepeat | 32 indirect tests | Base | 27.926 / 34.494 | 16.816 / 21.581 | 47/48 |
| liveDirect | 64 direct tests | New | 39.839 / 51.563 | 27.893 / 38.781 | 40/40 |
| liveFew | 4 of 512, spread | Base | 5.628 / 7.322 | 5.388 / 6.968 | 36/60 |

Pooling individual samples across both orders gives 54.483 / 61.138
versus 30.833 / 39.151 ms for wide references. Indirect impact took
26.225 / 33.874 versus 16.584 / 21.177 ms. Each comparison had 95
wins in 96 rounds. The median paired savings were 22.859 and
9.285 ms respectively. Percent reductions compare pooled medians.
The direct and four-hit trials each used one session per build.

## How we measured

The [2,928 raw measurements](../_static/matlab-sparse-impact.csv) record
each request. The host ran Windows 11 Pro on an Intel Core Ultra 9
285H with Python 3.13.18, Node 26.15.1 and MATLAB R2026b. Base uses
Serena `74659c97` and server `c98c9c1` from the
[previous study](matlab_reference_blocks.md). New uses the updated
pair. No protocol change is required.

The driver creates a target and a directory of MATLAB functions.
Each wide caller has one reference. Each indirect impact caller has
eight references and a test script that invokes it via `feval`.
Each direct impact caller has one reference and a test script that
calls it by name. The indirect fixture uses 32 callers among 96
functions. The direct fixture uses 64 among 256. These counts
exclude the target and test scripts.

Each worker runs four warmups. The driver sends one request at a
time and rotates workers every round. Live runs keep one MATLAB
session open per build. The clock measures `resolve_references`
after target capture or `resolve_test_impact` including seed binding.
RPC time includes JSON and transport. Client time is the remainder.
The driver compares complete results after each request. It checks
locations, owners, coverage, visited counts, roots and test chains
against the generated project. It excludes setup, initial indexing
and comparison time.

A win means lower elapsed time in the same round. The p95 uses
inclusive linear interpolation. Repeated queries in one session
share state. These are warm measurements on generated projects in
one directory. They do not predict startup cost, cold searches or
a typical multi-folder project.

## What did each side contribute?

We ran the four client and server combinations against the indexed
stdio harness. The provider used a fixed path map and closed files.
Total times below show medians in ms.

| Trial | Rounds | Base | Client only | Server only | Both |
| --- | ---: | ---: | ---: | ---: | ---: |
| factorWide, 256 callers | 36 | 44.843 | 25.437 | 47.580 | 27.799 |
| factorImpact, 32 indirect tests | 40 | 26.436 | 19.370 | 24.951 | 16.887 |

For references, the client portion fell from 32.417 to 13.544 ms
with both changes. The server alone cost 6.1% more total time in
this trial. It won only eight rounds. See the
[server follow-up](https://github.com/etabrail/MATLAB-language-server/blob/main/docs/sparse-impact.md)
for the repeat with a fixed client and reversed startup order.
For impact, the client portion fell from 12.789 to 5.385 ms and
the RPC from 13.747 to 11.549 ms. Both changes together beat Base
in all 76 rounds across the two trials. Component medians need
not add up to the median total.

## Could one directory listing serve many files?

A separate Python profile of 24 wide searches counted 6,168
workspace path resolutions. Each result carried 256 callers and
the target. The Windows client resolved paths, checked existence
and looked up file type for each one. We tested two ways to
reduce those operations. Both used the base server and four
directory entries per requested name as the scan limit.

| Trial | Workload | Base | Scan | Entry |
| --- | --- | ---: | ---: | ---: |
| siblings | 256 single-site callers | 41.354 | 19.048 | 15.772 |
| suites | 32 indirect tests | 15.120 | 7.608 | 6.414 |
| partial | First 12 callers of 512 | 4.431 | 2.352 | 1.843 |

These are median client times over 36 rounds each. **Scan** resolved
the parent once for groups of at least eight files. **Entry** also
passed the Windows directory entry to the existing ignore matcher.
It won 32 of 36 client comparisons with Scan for siblings. The
extra change had less effect on total time for suites. The median
rose from 23.489 to 23.869 ms while p95 fell from 35.437 to 31.619 ms.

### Correct the filename bias

The first fixture put all matching callers near the start of the
directory. We added `--spread` to space the same number of matches
across the names. Each row uses the same server with the dispatch
changes. The columns show median client ms. The numbers in the
headings give the maximum entries read per requested name.

| Trial | Rounds | Callers / files | Base | Short (4) | Mid (32) | Long (128) |
| --- | ---: | --- | ---: | ---: | ---: | ---: |
| budget4 | 60 | 4 / 512 | 2.477 | 2.382 | | 2.381 |
| budget12 | 42 | 12 / 1,024 | 3.897 | 4.249 | | 3.843 |
| budget32 | 30 | 32 / 512 with indirect tests | 13.197 | 11.679 | | 4.509 |
| far | 40 | 12 / 2,048 | 3.882 | | 4.728 | 5.561 |
| medium | 42 | 32 / 1,024 | 7.603 | | 5.419 | 4.023 |
| range32 | 30 | 32 / 512 with indirect tests | 13.841 | | 5.944 | 5.657 |

Short and Mid required eight names. Long required four. Short used
the ordinary resolver for the four-caller case. Long lost every
client comparison against Base in `far`. Mid lost 35 of 40.
Long did best for `medium` but spends up to four times the directory
work of Mid. We chose a minimum of **16 names per folder** and
a limit of **32 entries per name**. This avoids the loss for 12
scattered files. It also gives up the win for 12 clustered files.
These are tuning choices for this Windows workload.

Only trusted local Windows paths qualify. The client checks the
workspace parent before listing it. It takes exact matches for
ordinary files. It resolves reparse points, other spellings and
unmatched names individually. It keeps lexical paths for ignore
rules and resolved paths for file identity. Each response uses a
fresh listing. It preserves result order and source checks.
Untrusted projects keep the existing per-path checks.

## Check the boundaries

These results compare the original and final pairs through the
indexed harness. The last column counts rounds with lower total
time. Each reference caller has one site unless stated otherwise.

| Trial | Workload | Base | New | Wins |
| --- | --- | ---: | ---: | ---: |
| scattered | 4 of 512, spread | 3.010 / 4.340 | 2.931 / 4.434 | 38/64 |
| farControl | 12 of 2,048, spread | 5.921 / 8.244 | 5.487 / 7.025 | 32/48 |
| mediumControl | 32 of 1,024, spread | 8.385 / 12.122 | 8.237 / 11.676 | 24/48 |
| alternate | Two targets, 64 of 256, spread | 12.122 / 15.484 | 9.019 / 12.667 | 41/48 |
| direct | 64 direct tests | 30.632 / 46.208 | 20.851 / 30.179 | 38/40 |
| seeds | 32 indirect tests, 15 extra seeds | 17.376 / 20.809 | 13.757 / 16.760 | 33/36 |
| spreadImpact | 32 of 512, indirect tests, one site | 22.866 / 31.244 | 14.167 / 20.048 | 36/36 |
| tiny | 1 of 8 | 2.242 / 3.163 | 2.259 / 3.199 | 48/100 |
| untrusted | 256 callers, untrusted | 48.092 / 61.437 | 42.540 / 54.575 | 22/36 |
| dense | 80 callers, 64 sites, distinct columns | 29.440 / 35.223 | 20.113 / 25.641 | 34/36 |

The single-hit trial regressed by 0.017 ms at the median.
The final 32-of-1,024 comparison split the rounds evenly. The
pilot advantage did not repeat reliably for that distribution.
The untrusted trial bypasses the listing. Its variation illustrates
why a single before-and-after timing can mislead.

## Reproduce the study

Use this Serena revision and its matching MATLAB language server.
Put the four trees side by side. Check out Serena `74659c97` in
`base-serena` and the server `c98c9c1` in
`base-MATLAB-language-server`. Install the same Node dependencies
in both server trees. Use the updated Serena Python environment.
Run the following commands from the updated Serena directory.
Set the MATLAB path for the live runs.

```powershell
$f = 'scripts/compare_matlab_references.py'
$c = '../base-serena'
$b = '../base-MATLAB-language-server'
$m = '../MATLAB-language-server'
$pair = @('--pair','base',$c,$b,'--pair','new','.',$m)
$back = @('--pair','new','.',$m,'--pair','base',$c,$b)
$four = @('--pair','new','.',$m,'--pair','server',$c,$m,'--pair','base',$c,$b,'--pair','client','.',$b)
$wide = @('--files',256,'--callers',256)
$few = @('--files',512,'--callers',4)
$impact = @('--files',96,'--callers',32,'--sites',8,'--impact','--indirect')
$direct = @('--files',256,'--callers',64,'--impact')
$big = @('--files',80,'--callers',80,'--sites',64,'--vary-columns')
$live = @('--matlab','C:\Program Files\MATLAB\R2026b','--interleave-live')
npm.cmd --prefix $b run package
npm.cmd --prefix $m run package
python $f @pair @wide @live --rounds 48 --output liveWide.csv
python $f @back @impact @live --rounds 48 --output liveImpact.csv
python $f @pair @few --spread @live --rounds 60 --output liveFew.csv
python $f @back @direct @live --rounds 40 --output liveDirect.csv
python $f @back @wide @live --rounds 48 --output liveSwap.csv
python $f @pair @impact @live --rounds 48 --output liveRepeat.csv
python $f @four @wide --rounds 36 --output factorWide.csv
python $f @four @impact --rounds 40 --output factorImpact.csv
python $f @pair @few --spread --rounds 64 --output scattered.csv
python $f @back --files 2048 --callers 12 --spread --rounds 48 --output farControl.csv
python $f @pair --files 1024 --callers 32 --spread --rounds 48 --output mediumControl.csv
python $f @back @direct --rounds 40 --output direct.csv
python $f @back @impact --local-seeds 15 --rounds 36 --output seeds.csv
python $f @pair --files 512 --callers 32 --spread --impact --indirect --rounds 36 --output spreadImpact.csv
python $f @pair @wide --untrusted --rounds 36 --output untrusted.csv
python $f @back --files 8 --callers 1 --rounds 100 --output tiny.csv
python $f @pair @big --rounds 36 --output dense.csv
python $f @back --files 256 --callers 64 --alternate --spread --rounds 48 --output alternate.csv
```

For the client pilots, use one `--pair LABEL CLIENT SERVER`
argument per column from left to right. Use the base server for
siblings, suites and partial. For Scan, apply the admission change
with the eight-name minimum and factor four. List the resolved
parent and construct each lexical path from the original parent
and entry name. Omit the last constructor argument and leave
`ls.py` at Base. Entry also supplies the directory entry and
includes the `ls.py` change. The spread pilots use the server
Literal variant. They list the lexical parent as in the final
code. Set the minimum and factor from the table. All pilots used
one site per caller except suites, which used `$impact`.
Use the CSV columns to select the workload. A blank
`local_seeds` means a reference query. Zero means an impact
query with only the main seed. Blank optional flags are off.
`position` records execution order within a round.

Formatting, type checks and the driver check passed. The selected
Serena tests passed 488 cases and skipped five. They cover the
MATLAB adapter, navigation, requests, impact and path handling.
The new case checks response order, file-level ignores and
deletion between requests. A separate Windows junction check
matched the individual resolver for 20 files inside the workspace
and excluded 20 files outside it.
