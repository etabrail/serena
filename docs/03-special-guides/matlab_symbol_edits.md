# MATLAB symbol lookup after one edit in 4,096 packages

In a running MATLAB session the median time from an editor change to
the first exact result fell **10.2%**, from 110.410 to 99.140 ms.
The updated server returned the current document version sooner in
58 of 64 pairs. After the parse was already in the index, the median
lookup fell **74.2%**. The two measurements cover different work.

The [live edit study](matlab_live_edits.md) follows the remaining wait through the MATLAB response.

## What varied

The [previous study](matlab_symbol_admission.md) found that a change
of launch order could reverse the apparent gain. We held Serena at
`007faf5f` for all requests. Only the benchmark scripts changed here.
We compared MATLAB-language-server `c04dcbb` (`base`) with the
[updated catalog](https://github.com/etabrail/MATLAB-language-server/blob/main/docs/symbol-edits.md)
(`server`).

Two workers with **identical baseline code** gave different results.
With the same parse committed again, their first lookup medians were
11.993 and 8.022 ms. The second worker won 71/90 pairs. With new open
buffer text the medians were 11.074 and 6.613 ms. The second won 43/50.
Alternating request order alone did not remove the difference.
We therefore tested both launch orders in separate processes. These
runs do not identify a hardware or scheduler cause for the difference.

## Paired results

Times are median / inclusive p95 in ms. A win means the updated worker
took less time in the same round. We pooled individual observations
across the two launch orders. The rounds share worker processes and
do not represent independent machines or sessions.

| Workload and interval | Base | Server | Wins |
| --- | ---: | ---: | ---: |
| Live change through first result | 110.410 / 123.439 | 99.140 / 106.777 | 58/64 |
| Live neighbor lookup | 3.864 / 6.261 | 2.971 / 4.375 | 57/64 |
| Open buffer, commit parsed data | 0.362 / 0.582 | 0.365 / 0.606 | 98/200 |
| Open buffer, first lookup | 8.921 / 13.255 | 2.302 / 3.840 | 200/200 |
| Open buffer, commit plus first lookup | 9.350 / 13.628 | 2.685 / 4.410 | 199/200 |
| Open buffer, neighbor lookup | 3.051 / 4.550 | 1.764 / 2.787 | 185/200 |
| Same parse, first lookup | 8.716 / 14.293 | 2.400 / 3.478 | 200/200 |
| Same parse, commit plus first lookup | 9.133 / 14.923 | 2.819 / 4.095 | 200/200 |
| Same parse, neighbor lookup | 3.163 / 4.918 | 2.007 / 3.118 | 174/200 |

The commit plus lookup row adds times within each round. This checks
whether a faster query moved work into the write. In the open buffer
run the stdio exchange inside the first query fell from 7.522 to
1.260 ms at the median. It accounts for most of the gain.

| First result by launch order | Base launched first, base → server (ms) | Server launched first, base → server (ms) |
| --- | ---: | ---: |
| Live change | 106.180 → 98.176 | 113.147 → 99.752 |
| Open buffer, indexed | 10.306 → 2.291 | 8.201 → 2.416 |
| Same parse, indexed | 10.420 → 2.101 | 7.447 → 2.631 |

## Checks outside the main workload

With one package level and the same parse, we ran 70 pairs per size
in one launch order. At 32 packages the median fell from 0.973 to
0.903 ms but p95 rose from 1.986 to 2.135 ms. At 512 packages the
median fell from 2.440 to 1.468 ms. At 4,096 it fell from 6.936 to
1.639 ms. The updated server won 43, 60 and 70 pairs respectively.

We added a full query and decoder replay after each pair of lookups.
The initial 16 pairs (`full`, `fullReverse`) raised the full-query
median from 574.601 to 618.812 ms. Most of that difference occurred
in the unchanged client. Two baseline workers (`fullControl`, 12
rounds) measured 674.500 and 685.174 ms. The next 32 pairs
(`fullCheckAB`, `fullCheckBA`) reversed the first result, from
645.376 to 630.064 ms. Across all 48 comparison pairs the updated
server won 22 full queries and all 48 first lookups. We found no
consistent full-query gain. The first lookup median in this mixed
workload fell from 19.136 to 6.266 ms.

## Method

We ran Windows 11 Pro on an Intel Core Ultra 9 285H with Python 3.13.18,
Node 26.15.1 and MATLAB R2026b. Each worker kept its own interpreter
and server. Both workers used the same generated project. Each run
discarded four warmups. We rotated the first worker queried each round.
The driver timed requests with `perf_counter_ns`. Outside the timers
it checked coverage, root count and names, compared both result
representations and checked the submitted open document version.

- Live. Each built server used a separate MATLAB session and data
  directory. The driver required a complete catalog of 4,096 files
  across 4,096 leaf packages. It opened `+model/+part0/calc0.m` and
  queried it once. Each round alternated `x + 2` and `x + 1`. The clock
  started before `didChange` and stopped after the exact query returned.
  This includes the wait for MATLAB to parse the edit. The next query
  requested `model.part1.calc1`. Startup and the initial index are excluded.
- Indexed. The server's `querySymbolsHarness.ts` accepts parsed fixtures
  over stdio. The nested path includes spaces, an accented character and
  `+shared/+math/+pkgN`. Each round commits one fixture and requests the
  exact qualified name and its neighbor. `--edits reparse` cycles through
  the closed files without changing their text. `--edits open` changes
  the body of `pkg0.helper` using the two existing helper fixtures.
  It supplies the new version and parsed data together. This does not
  time the editor notification or a MATLAB parse.

## Reproduce the comparison

Use the Serena environment from this checkout. Set `$base` to a server
checkout at `c04dcbb` and `$new` to the updated checkout. Install the
server dependencies in both. Run from the Serena root.

```powershell
$compare = 'scripts/compare_matlab_symbols.py'
$matlab = 'C:\Program Files\MATLAB\R2026b'
npm.cmd --prefix $base run package
npm.cmd --prefix $new run package
$ab = @('--pair', 'base', '.', $base, '--pair', 'server', '.', $new)
$ba = @('--pair', 'server', '.', $new, '--pair', 'base', '.', $base)
foreach ($mode in 'open','reparse') {
    python $compare @ab --files 4096 --layout nested --edits $mode --rounds 100 --output "$mode-AB.csv"
    python $compare @ba --files 4096 --layout nested --edits $mode --rounds 100 --output "$mode-BA.csv"
}
python $compare @ab --matlab $matlab --files 4096 --folders 4096 --edits open --rounds 32 --output liveAB.csv
python $compare @ba --matlab $matlab --files 4096 --folders 4096 --edits open --rounds 32 --output liveBA.csv
python $compare @ab --files 32 512 4096 --edits reparse --rounds 70 --output flat.csv
```

The [raw observations](../_static/matlab-symbol-edits.csv) use ms.
Group by `trial`, `files` and `round` to pair rows. `position` gives
request order. Round one also gives launch order. `reindexed` is the
first query after `commit`. Columns ending in `_rpc` time the exchange
within a query. `warm` is the neighbor. `change_to_result` includes the
live change. Empty cells indicate intervals outside that trial.

- `control` and `openControl` used two copies of `base`. `livePilot`
  checked the live driver on 16 packages with one updated worker.
- `links`, `inc` and `filter` are the server trials in the linked
  catalog report. `incOpen` used the open buffer. The other pilots
  committed the same parse.
- `ab` and `ba` repeated the same parse. `openAB` and `openBA` used
  new text. `liveAB` and `liveBA` used built servers.
- For the `full` runs omit `--edits`. `all` times the full query,
  `client` deducts the stdio exchange, and `catalog` separately
  replays decoding. The default comparison retains these columns.

Ruff and both project type checks passed. The adapter and request
selection had 323 passes and three skips. The navigation, coverage
and test impact contracts and live end-to-end query had 49 passes.
