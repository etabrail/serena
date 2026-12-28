# Live MATLAB edits across 4,096 packages

The [earlier study](matlab_symbol_edits.md) measured 99.140 ms from
a change in an open buffer to the first exact result. The same build
took 90.965 ms in a new 32-round check. With fresh paired runs the
median fell from **91.552 to 24.498 ms** (73.2%). The new server
won all 80 pairs for the original edit.

The [server study](https://github.com/etabrail/MATLAB-language-server/blob/main/docs/live-symbol-edits.md)
traces most of the delay to the return from MATLAB. For a local
Windows session, MATLAB sends an early copy of the same parsed data
over a named pipe. The original request still returns its result.
The client and protocol stay the same.

See [file visits and watched changes](matlab_file_visits.md) for the cost of opening and closing files.

## Is the result current?

The original benchmark alternates two bodies. A cache of recent
text could do well on that workload. The new `--edits fresh` mode
creates a different nested function at each document version.
The exact query requests that new declaration by name, for example
`model.part0.calc0/step6`. Both workloads check the returned open
version, complete coverage, root count and exact qualified names.
The driver compares the result representations from the two workers
outside the timers. The neighbor query requests `model.part1.calc1`.

## Paired confirmation

Serena `effabc11` supplied the client for both workers. Only the
comparison driver changed here. We compared server `bb8a238` with `1d70cb8`.
Each entry gives median / inclusive p95 in ms. A win means the
updated server took less time in the same round.

| Request | Reference | Updated | Wins |
| --- | ---: | ---: | ---: |
| Edit body and look up the function | 91.552 / 104.360 | 24.498 / 34.633 | 80/80 |
| Next lookup in another package | 2.538 / 4.292 | 2.366 / 4.198 | 50/80 |
| Edit and look up a new nested name | 95.241 / 106.446 | 23.361 / 34.784 | 80/80 |
| Next lookup in another package | 2.887 / 3.923 | 2.689 / 4.241 | 54/80 |

The median paired saving for the body edit was 69.450 ms.
The median for a new declaration fell 75.5%.
The change targets the wait for a new parse. Warm lookups showed
much smaller differences. The warm p95 after a new declaration rose
from 3.923 to 4.241 ms.

| Trial | First server launched | Reference median (ms) | Updated median (ms) |
| --- | --- | ---: | ---: |
| `openAB` | Reference | 93.192 | 29.889 |
| `openBA` | Updated | 90.970 | 20.254 |
| `freshAB` | Reference | 90.908 | 21.860 |
| `freshBA` | Updated | 102.588 | 29.206 |

The [observations](../_static/matlab-live-edits.csv) record ms per
worker, with the launch order in round one. Pair by `trial` and
`round`. The `repro` run has only the reference. We pooled the two
launch orders per workload. Each worker kept its MATLAB and Node
processes, so 80 pairs represent two session pairs. The updated
server varied by session even when it consistently won. Other tests
ran on the host during parts of workspace setup. These numbers
apply to small open functions on one Windows host. Other platforms
and remote MATLAB sessions use the ordinary response.

## Repeat

Use Windows 11, Node 26 and a local MATLAB installation. This run
used an Intel Core Ultra 9 285H, Node 26.15.1, MATLAB R2026b and
Python 3.13.18. Set `$base` and `$new` to server checkouts with
their dependencies installed. Use the Serena environment and run
from its repository root.

```powershell
$compare = 'scripts/compare_matlab_symbols.py'
$matlab = 'C:\Program Files\MATLAB\R2026b'
npm.cmd --prefix $base run package
npm.cmd --prefix $new run package
$ab = @('--pair', 'base', '.', $base, '--pair', 'server', '.', $new)
$ba = @('--pair', 'server', '.', $new, '--pair', 'base', '.', $base)
$size = @('--matlab', $matlab, '--files', '4096', '--folders', '4096', '--rounds', '40')
python $compare @ab @size --edits open --output openAB.csv
python $compare @ba @size --edits fresh --output freshBA.csv
python $compare @ba @size --edits open --output openBA.csv
python $compare @ab @size --edits fresh --output freshAB.csv
```

Each worker starts with its own MATLAB process and data directory.
The workers share a generated workspace with one function per leaf
package. The driver waits for a complete catalog, opens `calc0.m`,
queries it and discards four edit rounds. It rotates the first
worker on each round. `change_to_result` starts just before the full
buffer `didChange` notification and stops when the first request
returns. `warm` times the next query separately. Neither timer
includes startup, the initial index or result comparisons.

The driver and project passed Ruff and type checks. The adapter and
request selection had 323 passes and three skips. The navigation,
coverage, test impact and live symbol checks had 49 passes.
