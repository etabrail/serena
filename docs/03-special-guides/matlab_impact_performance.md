# MATLAB test-impact request performance

See [workspace scans and path projection](matlab_workspace_paths.md) for the next set of trials.

A live MATLAB R2026b request took **37.470 ms** in the median, down
from **117.625 ms**. The request traced one function through 32 callers
to 32 test scripts. It also selected 15 local functions in the seed file.
Both versions returned the same seeds, chains, suites and coverage.

The timer covers Serena's `resolve_test_impact` call. It includes source
capture, the RPC and project admission. It excludes process startup,
first indexing, Git diff collection, rendering and test execution.
See the [server trials](https://github.com/etabrail/MATLAB-language-server/blob/main/docs/test-impact-scans.md)
for the changes to reverse search.

## Indexed runs

Each caller uses the same public function. A separate test script calls
each caller. All other functions are unrelated. The files column counts
function files other than the seed file. The tree therefore contains
`files + callers + 1` files. Each caller has one call site except in
`repeat`, which has 16. Each trial below uses a single named seed.

The table shows the median / inclusive p95 in ms. Wins count rounds
where the new pair took less time. All runs used Windows on an Intel
Core Ultra 9 285H, Node 26.15.1 and Python 3.13.18.

| Trial | Files | Callers | Control | New pair | Wins |
| --- | ---: | ---: | ---: | ---: | ---: |
| tiny | 8 | 1 | 4.092 / 6.087 | 4.184 / 6.366 | 13/32 |
| single | 256 | 0 | 6.026 / 6.895 | 4.932 / 6.290 | 26/32 |
| branch | 256 | 32 | 95.201 / 120.062 | 30.831 / 43.152 | 32/32 |
| dense | 64 | 64 | 103.688 / 119.298 | 51.226 / 63.963 | 32/32 |
| sparse | 1024 | 4 | 43.015 / 51.427 | 14.617 / 18.729 | 24/24 |
| repeat | 32 | 16 | 31.513 / 38.270 | 19.636 / 32.454 | 23/24 |

The small tree showed no consistent improvement. The largest reduction
came when many reverse searches shared the same files. Repeated call
sites still require verification in their original scope.

## Isolate path resolution and server work

A file can have many named seeds. The client shared the captured source
but resolved its path for each name. We tested one lookup per distinct
relative path within the request. Each different spelling still goes
through project checks. Canonical file identity still determines which
selections share a snapshot. Each selector retains its input position.

We crossed both clients with both servers. The `names` trial used
32 selectors in one file, eight other functions and one test script.
The `factor` trial used 16 selectors, 128 other functions and 16 test
scripts. Only the primary function has callers. Each pair ran 24 rounds.
The columns show independent medians in ms. The client interval subtracts
the timed RPC from each request before aggregation.

| Pair | Names total | Names client | Factor total | Factor RPC | Factor client |
| --- | ---: | ---: | ---: | ---: | ---: |
| Control | 27.231 | 18.684 | 45.866 | 29.575 | 15.265 |
| Server only | 26.908 | 19.191 | 29.219 | 13.175 | 15.142 |
| Client only | 9.950 | 3.423 | 35.556 | 26.207 | 8.312 |
| Both | 10.933 | 3.454 | 21.289 | 11.105 | 10.227 |

The client alone won all 24 `names` rounds against the control. The
server alone won 9. The client improvement is specific to shared paths.
The `factor` workload benefited from both changes. No protocol change
is required.

The [individual samples](../_static/matlab-impact-timings.csv) include
three pilot comparisons. In `prep` and `bind`, the new pair combined
path reuse and prepared files. In `client`, both clients used the
server with prepared files and the public function filter. Client
time fell from 8.421 to 2.126 ms with 32 selectors. These exploratory
runs used different process groups. We kept them separate from the
confirmation runs.

## Live confirmation

Each production session used a generated tree of 289 files. The first
four sessions shared one tree. We reversed the build order on a second
tree to check the variation between sessions. The table gives session
medians in ms, in execution order.

| Trial | First | Second | Third | Fourth |
| --- | ---: | ---: | ---: | ---: |
| live | Control 99.543 | New 44.397 | New 24.620 | Control 102.623 |
| reverse | New 37.984 | Control 126.901 | Control 123.388 | New 35.689 |

The next table pools 80 requests per pair. Each session reused its index.

| Interval | Control median / p95, ms | New median / p95, ms |
| --- | ---: | ---: |
| Complete request | 117.625 / 145.339 | 37.470 / 47.955 |
| RPC | 93.333 / 121.039 | 19.558 / 27.585 |
| Client | 23.583 / 29.790 | 17.388 / 23.247 |

The median fell 68.1%. Only four sessions per pair were independent.
The workload uses short functions in one directory. Class hierarchies,
long files, path changes and network drives can change the result.
The measurement gives no estimate of time saved while running MATLAB tests.

## Method and reproduction

The control used Serena `d737c11f` and MATLAB-language-server `60d71a6`.
Each indexed worker used its own Python process and Node stdio server.
The navigation harness supplied parsed declarations and a fixed path map.
All variants shared one temporary tree. The first worker moved to the
end each round. Live sessions used MATLAB's own parser and path resolver.
The driver discarded four warmups per worker. It compared the full result
representation outside the timer on every request, including warmups.
The CSV position gives worker order or live session number.

Use the new Serena checkout and its Python environment. Install Node
dependencies in both server checkouts. Keep Python assertions enabled.
Run the following from Serena. Adjust the checkout paths as needed.

```powershell
$c = '../serena-control'
$b = '../server-control'
$m = '../MATLAB-language-server'
$f = 'scripts/compare_matlab_references.py'
$pair = @('--pair','base',$c,$b,'--pair','new','.',$m)
$four = @('--pair','base',$c,$b,'--pair','server',$c,$m,'--pair','new','.',$m,'--pair','client','.',$b)
python $f @pair --impact --files 8 --callers 1 --rounds 32 --output tiny.csv
python $f @pair --impact --files 256 --callers 0 --rounds 32 --output single.csv
python $f @pair --impact --files 256 --callers 32 --rounds 32 --output branch.csv
python $f @pair --impact --files 64 --callers 64 --rounds 32 --output dense.csv
python $f @pair --impact --files 1024 --callers 4 --rounds 24 --output sparse.csv
python $f @pair --impact --files 32 --callers 16 --sites 16 --rounds 24 --output repeat.csv
python $f @four --impact --files 8 --callers 1 --local-seeds 31 --rounds 24 --output names.csv
python $f @four --impact --files 128 --callers 16 --local-seeds 15 --rounds 24 --output factor.csv
npm.cmd --prefix $b run package
npm.cmd --prefix $m run package
$matlab = 'C:\Program Files\MATLAB\R2026b'
python $f @pair --pair new . $m --pair base $c $b --impact --files 256 --callers 32 --local-seeds 15 --matlab $matlab --rounds 20 --output live.csv
python $f --pair new . $m --pair base $c $b @pair --impact --files 256 --callers 32 --local-seeds 15 --matlab $matlab --rounds 20 --output reverse.csv
```
