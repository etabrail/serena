# MATLAB workspace admission and repeat queries

See [repeat reference queries](matlab_reference_ranges.md) for trials with many calls per file.

A repeat test-impact request on 1,585 indexed files took
**48.469 ms** in the median, down from **63.546 ms** with live
MATLAB R2026b. The median fell **23.7%**. Both builds returned the same
48 test chains and coverage in each workspace.

The [server study](https://github.com/etabrail/MATLAB-language-server/blob/main/docs/reference-preparation.md)
covers parse reuse, memory costs and the first scan. The
[request samples](../_static/matlab-workspace-admission.csv) cover
client experiments, indexed comparisons and live MATLAB sessions.

## Separate the client and server effects

We used Serena `e5d2fd71` and MATLAB-language-server `38fbf6d` as
controls. Each of four workers used its own client and server. The
`factor` trial had 1,536 other functions. Of these, 48 called the target.
Each caller had one test script. The `refs` trial returned one direct
call from each of 256 functions. Times are medians in ms. Wins count complete requests
that beat the control in the same round.

| Trial | Combination | Total | RPC | Client | Total p95 | Wins |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| factor | Control | 67.759 | 46.556 | 22.004 | 79.279 | |
| factor | Server only | 55.936 | 32.913 | 22.329 | 65.269 | 30/32 |
| factor | Client only | 65.608 | 46.237 | 19.070 | 77.591 | 21/32 |
| factor | Both | 51.650 | 31.745 | 19.082 | 62.003 | 32/32 |
| refs | Control | 62.269 | 16.806 | 45.388 | 96.605 | |
| refs | Server only | 61.898 | 15.750 | 44.651 | 76.160 | 18/32 |
| refs | Client only | 51.402 | 16.305 | 34.131 | 58.972 | 32/32 |
| refs | Both | 49.380 | 14.153 | 35.338 | 60.096 | 30/32 |

The server accounted for most of the gain on the larger workspace. The
client saved most of the time when it admitted 257 sources. In that
case, the client alone had the lowest total p95. Both changes work
with the existing protocol.

## Locate and reduce client costs

A separate cProfile run measured 20 impact queries after four warmups.
Each query had 1,024 other functions and 48 callers. Admission called
`_resolve_workspace_path` 1,940 times for 97 sources per query.
Those calls took 0.257 s, including physical path resolution and
containment. The profile also recorded 3,960 containment tests in
0.049 s. The totals overlap. Timed trials ran without profiling.

An initial PowerShell invocation split the impact flag into characters.
The driver rejected it before timing. We passed each argument as a
separate list item for the measurements.

The first series held the control server fixed. All trials used 256
other functions. `paths48` measured impact. The other two measured
references. Only `paths96` used an untrusted workspace. The table
shows median client time in ms and wins against the preceding variant.

| Trial | Control | Real path | Wins | Prefix | Wins |
| --- | ---: | ---: | ---: | ---: | ---: |
| paths48 | 21.592 | 20.119 | 22/30 | 18.705 | 22/30 |
| paths256 | 38.903 | 35.511 | 25/30 | 31.988 | 27/30 |
| paths96 | 26.048 | 23.872 | 18/30 | 21.210 | 22/30 |

1. **Real path.** Use `os.path.realpath` on each matched file. This
   returns the physical path string directly. The pilot left the
   cached root lookup unchanged.
2. **Prefix.** After normalizing both paths and their case, test the
   folder plus a separator. This distinguishes `repo` from
   `repo-other`. Keep `commonpath` for the remaining cases, including
   equality and drive roots.
3. **Link checks.** An untrusted project also checks the components
   below the matched folder. Take the suffix when the exact root
   and separator match. Use `relpath` for other spellings. Split the
   relative path once for the parent check and the component walk.

The second series compared Prefix (`base` in these two trials) with
Link checks. Both used the control server and untrusted projects.
The table shows client time in ms as median / inclusive p95.

| Trial | Callers | Prefix | Link checks | Wins |
| --- | ---: | ---: | ---: | ---: |
| links96 | 96 | 21.708 / 27.947 | 13.010 / 21.116 | 26/32 |
| links256 | 256 | 43.427 / 53.153 | 36.704 / 45.007 | 28/32 |

We kept all three changes. The final client also uses `realpath` for
the configured root lookup. It still checks link components in
untrusted projects and verifies physical containment in both modes.
No file decision persists between requests. Tests cover nested roots,
mixed case, ignored files and removal of a sibling workspace in both
trust modes.

## Other indexed workloads

Each row used 32 rounds. The times cover the complete request in ms
as median / inclusive p95. The files column excludes the target and
test scripts. Each impact caller has a separate test script.
`indirect` invokes each wrapper through `feval`.

| Trial | Operation | Files | Callers | Control | Both | Wins |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| tiny | Impact | 8 | 1 | 4.314 / 6.951 | 4.135 / 6.312 | 16 |
| single | Impact | 512 | 0 | 7.148 / 9.816 | 4.306 / 5.602 | 31 |
| wide | Impact | 96 | 96 | 54.241 / 65.384 | 46.732 / 67.442 | 24 |
| indirect | Impact | 512 | 32 | 38.433 / 52.679 | 27.219 / 39.219 | 30 |
| untrusted | References | 256 | 256 | 64.830 / 79.038 | 49.481 / 59.301 | 32 |
| sparseFinal | References | 2,048 | 4 | 17.685 / 22.373 | 6.495 / 9.505 | 32 |

The smallest case split the wins evenly. The wide case had a higher
p95 despite a lower median. In the sparse case the server reused
preparation for many unrelated files. That workload had the largest
relative drop in median request time.

## Live MATLAB confirmation

Each session started a fresh Python client, Node server and MATLAB
process. MATLAB parsed the files and resolved paths. The first four
sessions shared one tree with the same workload as `factor`. We reversed
the order on a second tree. The table gives median request time in ms
in execution order. Position in the CSV identifies the session.

| Trial | First | Second | Third | Fourth |
| --- | ---: | ---: | ---: | ---: |
| live | Control 65.411 | Both 48.663 | Both 48.077 | Control 60.306 |
| reverse | Both 38.622 | Control 86.398 | Control 57.715 | Both 50.959 |

Each build had four independent sessions with 24 measured requests
per session. The table pools 96 requests per build. It gives median
and inclusive p95 in ms. Requests within a session share the index.

| Interval | Control | Both |
| --- | ---: | ---: |
| Total | 63.546 / 106.390 | 48.469 / 59.326 |
| RPC | 41.523 / 69.267 | 29.228 / 36.748 |
| Client | 21.843 / 40.819 | 19.053 / 24.323 |

The slowest new session had a lower median than the fastest control
session. Control medians ranged from 57.715 to 86.398 ms. With only
four sessions per build, treat the pooled p95 as a description of
these runs. It can vary with the host load.

## Measurement and reproduction

The Windows 11 Pro host used an Intel Core Ultra 9 285H, Python
3.13.18, Node 26.15.1 and MATLAB R2026b. We timed
`resolve_test_impact` including seed capture or `resolve_references`
with a bound name. The RPC interval includes stdio and JSON
conversion. We subtracted the RPC interval from each request to
measure client time. Each column has its own median. The p95 uses
linear interpolation between ordered samples at 0.95 times the last
zero-based index.

The indexed harness supplies parsed declarations and a fixed MATLAB
path map. Workers share one generated tree per trial. The first
worker moves to the end after each round. The driver discards four
warmups per worker, checks every result against the expected callers
or test chains and compares the entire representation with the first
response. These checks run outside the timer and include warmups.

The measurements exclude process startup, first indexing, formatting,
Git diff collection and MATLAB test execution. All fixtures have short
files on a local drive. Different folder layouts, large classes or a
changing MATLAB path can produce different results.

Run the existing driver from the updated Serena checkout. Use its
Python environment with assertions enabled. Install Node dependencies
in both server checkouts. Set the paths to the two controls and the
updated server.

```powershell
$c = '../serena-control'
$b = '../server-control'
$m = '../MATLAB-language-server'
$f = 'scripts/compare_matlab_references.py'
$pair = @('--pair','base',$c,$b,'--pair','new','.',$m)
$four = @('--pair','base',$c,$b,'--pair','server',$c,$m,'--pair','new','.',$m,'--pair','client','.',$b)
python $f @four --impact --files 1536 --callers 48 --rounds 32 --output factor.csv
python $f @four --files 256 --callers 256 --rounds 32 --output refs.csv
python $f @pair --impact --files 8 --callers 1 --rounds 32 --output tiny.csv
python $f @pair --impact --files 512 --callers 0 --rounds 32 --output single.csv
python $f @pair --impact --files 96 --callers 96 --rounds 32 --output wide.csv
python $f @pair --impact --files 512 --callers 32 --indirect --rounds 32 --output indirect.csv
python $f @pair --files 256 --callers 256 --untrusted --rounds 32 --output untrusted.csv
python $f @pair --files 2048 --callers 4 --rounds 32 --output sparseFinal.csv
npm.cmd --prefix $b run package
npm.cmd --prefix $m run package
$matlab = 'C:\Program Files\MATLAB\R2026b'
$back = @('--pair','new','.',$m,'--pair','base',$c,$b)
python $f @pair @back --impact --files 1536 --callers 48 --rounds 24 --matlab $matlab --output live.csv
python $f @back @pair --impact --files 1536 --callers 48 --rounds 24 --matlab $matlab --output reverse.csv
```

For the pilots, set `$real`, `$prefix` and `$links` to client checkouts
with the cumulative steps above. Each uses the original
`ResolvedWorkspacePath.resolve_folder` implementation.

```powershell
$paths = @('--pair','base',$c,$b,'--pair','real',$real,$b,'--pair','prefix',$prefix,$b)
python $f @paths --impact --files 256 --callers 48 --rounds 30 --output paths48.csv
python $f @paths --files 256 --callers 256 --rounds 30 --output paths256.csv
python $f @paths --files 256 --callers 96 --untrusted --rounds 30 --output paths96.csv
$walk = @('--pair','base',$prefix,$b,'--pair','links',$links,$b)
foreach ($n in 96,256) {
    python $f @walk --files 256 --callers $n --untrusted --rounds 32 --output "links$n.csv"
}
```

## Recalculate the results

Run the following code from the updated Serena checkout. It prints
the sample count, median and inclusive p95 in ms. For live requests
it pools the two runs by build. To compare session medians, group
those rows by trial and position instead.

```python
import csv
from collections import defaultdict
from statistics import median, quantiles

groups = defaultdict(list)
with open("docs/_static/matlab-workspace-admission.csv", newline="") as samples:
    for row in csv.DictReader(samples):
        trial = row["trial"]
        if trial in ("live", "reverse"):
            trial = "pooled"
        for metric in ("total_ms", "rpc_ms", "client_ms"):
            groups[trial, row["variant"], metric].append(float(row[metric]))

for key, values in groups.items():
    p95 = quantiles(values, n=100, method="inclusive")[94]
    print(*key, len(values), f"{median(values):.3f}", f"{p95:.3f}")
```
