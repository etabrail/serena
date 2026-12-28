# MATLAB workspace scans and path projection

See [workspace admission and repeat queries](matlab_workspace_admission.md) for the next set of trials.

A test-impact request on an indexed workspace of 1,089 files took
**62.576 ms** in the median, down from **86.813 ms**. The new pair
won all 32 rounds. The [server trials](https://github.com/etabrail/MATLAB-language-server/blob/main/docs/impact-workspace.md)
explain how the server reused file analysis. Serena also spent less
time converting admitted paths to repository-relative names. Neither
change requires a protocol update.

## Separate the two effects

We started at Serena `6159d33b` and MATLAB-language-server `057a5c8`.
One named seed had 64 callers, 64 test scripts and 960 unrelated
functions. All four combinations returned the same complete report.
The table shows medians in ms for the `factor` trial. Wins compare
complete requests with the control in the same round.

| Pair | Total | RPC | Client | Total p95 | Wins |
| --- | ---: | ---: | ---: | ---: | ---: |
| Control | 86.813 | 56.128 | 27.974 | 108.266 | — |
| Server only | 64.566 | 37.533 | 26.492 | 75.017 | 32/32 |
| Client only | 83.644 | 58.868 | 23.411 | 96.662 | 22/32 |
| Both | 62.576 | 38.098 | 24.884 | 75.488 | 32/32 |

The server change accounted for most of the gain on this tree.
The client-only median outside the RPC fell by 4.563 ms. Worker
variation also affected the unchanged components. Each column uses
its own median.

## Test other workloads

Files count functions besides the seed. Impact trials add one test
script per caller. The `indirect` scripts invoke each caller through
`feval`. The last two rows measure ordinary references with one call
per file. Each interval gives the median / inclusive p95 in ms.

| Trial | Files | Callers | Control | Both | Wins |
| --- | ---: | ---: | ---: | ---: | ---: |
| tiny | 8 | 1 | 3.532 / 6.357 | 3.542 / 5.526 | 18/32 |
| single | 512 | 0 | 7.825 / 10.495 | 7.242 / 10.027 | 18/32 |
| indirect | 512 | 32 | 54.174 / 70.794 | 39.462 / 50.529 | 30/32 |
| wide | 64 | 64 | 50.441 / 65.279 | 38.131 / 65.028 | 28/32 |
| broad | 2,048 | 32 | 91.503 / 115.607 | 58.915 / 76.639 | 23/24 |
| refs | 256 | 256 | 73.182 / 86.949 | 62.689 / 75.363 | 30/32 |
| refsUntrusted | 256 | 256 | 80.403 / 94.145 | 67.635 / 85.564 | 30/32 |

The small tree and single search showed little consistent change.
The wide tree had nearly equal p95 times. In `refs` the median RPC
rose from 15.769 to 16.380 ms while median client time fell from
58.019 to 47.099 ms.

## Client experiments

A separate cProfile run covered 16 impact requests with 48 callers
and 97 returned files per request. Workspace path resolution took
0.232 s. Path projection took 0.223 s. The profile recorded 3,136
calls to Windows `relpath`. Both ignore matching and display needed
a relative name for each admitted file. We excluded profiling from
the timed trials.

1. **Share one relative path.** Call `os.path.relpath` once when the
   matched folder equals the repository root. Pass that result to
   ignore matching and return it for display. The 24-round `relative`
   pilot cut median client time from 23.931 to 13.054 ms with 48
   callers. The total p95 rose from 57.443 to 58.865 ms. On 256
   reference callers (`relativeWide`) client time fell from 53.654
   to 38.157 ms.
2. **Take the exact suffix.** The admitted path is already normalized.
   For an exact repository prefix ending in a separator, take the
   remaining characters. Use the repository root for the ignore
   decision even if a nested workspace matched first. Keep the general
   projection for alternate spellings and other roots. Authority,
   trust, physical containment and existence checks precede this step.
3. **Start workers earlier.** Try four Windows workers from 32 sources
   instead of 128. Compare both thresholds again in separate processes
   with fewer unrelated files.

The first series held the control server fixed. These reference
requests used 256 other functions and one fewer caller than the
source count. The columns show median client time in ms over 20 rounds.

| Sources | Control | Relative | Suffix | Suffix and earlier workers |
| ---: | ---: | ---: | ---: | ---: |
| 32 | 10.188 | 10.237 | 9.637 | 8.892 |
| 80 | 21.036 | 19.086 | 18.005 | 15.977 |
| 120 | 29.557 | 27.368 | 25.850 | 21.858 |
| 256 | 51.120 | 41.059 | 42.825 | 41.969 |

Keep the suffix. It beat the relative-path variant in 13, 12, 16
and 11 rounds respectively. At 256 sources the relative-path
median was lower. Both variants used workers at that size.

For confirmation we held the server with the restricted dispatch
passes fixed. Both clients used the suffix. Each tree had 128 other
functions. The table shows median client times in ms. Wins count
rounds where starting workers earlier reduced client time.

| Sources | Trusted, 128 | Trusted, 32 | Wins | Untrusted, 128 | Untrusted, 32 | Wins |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 32 | 4.506 | 6.073 | 4/32 | 6.177 | 10.436 | 0/24 |
| 64 | 10.222 | 11.952 | 10/32 | 10.278 | 12.059 | 7/24 |
| 96 | 13.324 | 14.201 | 10/32 | 22.817 | 18.190 | 13/24 |

Reject the lower threshold. The initial gain did not repeat for
trusted projects. The untrusted 96-source case was mixed. Timings
varied across process groups. Compare variants within each trial.

## Live MATLAB confirmation

Eight production sessions used MATLAB R2026b and the same workload as
`factor`. Each group of four shared one generated tree. We reversed
the build order for the second tree. Each session started a new
client, Node server and MATLAB process. After four warmups, each
session made 24 requests against its own index. All results matched
within each tree. Position identifies the session in the CSV.

| Trial | First median, ms | Second | Third | Fourth |
| --- | ---: | ---: | ---: | ---: |
| live | Control 88.765 | Both 59.878 | Both 62.923 | Control 85.449 |
| reverse | Both 59.610 | Control 104.744 | Control 80.317 | Both 54.652 |

Pooling 96 requests per pair gives a **33.6% reduction** in median
request time. The table gives median / inclusive p95 in ms.

| Interval | Control | Both |
| --- | ---: | ---: |
| Complete request | 89.775 / 117.062 | 59.567 / 77.508 |
| RPC | 58.314 / 79.464 | 36.118 / 48.336 |
| Client | 30.209 / 39.906 | 23.206 / 30.896 |

Only four sessions per pair were independent. The functions share
one directory on a local Windows volume. Different folder layouts,
network drives, class-heavy projects and code that changes the MATLAB
path can change the result. These timings measure test selection.
They give no estimate of MATLAB test execution time.

## Method and reproduction

The [individual samples](../_static/matlab-workspace-paths.csv) record
the operation, tree size, trust setting, round, execution position and
times. The Windows host used an Intel Core Ultra 9 285H, Node 26.15.1
and Python 3.13.18. The timer covers `resolve_test_impact` or
`resolve_references` on a bound name. RPC time includes stdio and JSON
conversion. Client time subtracts that interval from each request.
Impact includes seed capture. Both exclude startup, the initial index,
display, Git diff collection and MATLAB test execution.

Each indexed variant runs in its own Python process with its own Node
server. All variants in a trial share a generated tree of short files.
The harness supplies parsed declarations and a fixed MATLAB path map.
The first worker moves to the end after each round. The driver discards
four warmups per worker and checks every result outside the timer.
It verifies expected owners and line numbers for references, or every
seed, chain, suite and coverage count for impact. It compares the entire
result representation with the first response, including warmups.

Use the current Serena script and Python environment. Keep assertions
enabled. Install Node dependencies in both server checkouts. Set
`$c` and `$b` to the control checkouts. Run from the new Serena checkout.

```powershell
$c = '../serena-control'
$b = '../server-control'
$m = '../MATLAB-language-server'
$f = 'scripts/compare_matlab_references.py'
$pair = @('--pair','base',$c,$b,'--pair','new','.',$m)
$four = @('--pair','base',$c,$b,'--pair','server',$c,$m,'--pair','new','.',$m,'--pair','client','.',$b)
python $f @four --impact --files 1024 --callers 64 --rounds 32 --output factor.csv
python $f @pair --impact --files 8 --callers 1 --rounds 32 --output tiny.csv
python $f @pair --impact --files 512 --callers 0 --rounds 32 --output single.csv
python $f @pair --impact --files 512 --callers 32 --indirect --rounds 32 --output indirect.csv
python $f @pair --impact --files 64 --callers 64 --rounds 32 --output wide.csv
python $f @pair --impact --files 2048 --callers 32 --rounds 24 --output broad.csv
python $f @pair --files 256 --callers 256 --rounds 32 --output refs.csv
python $f @pair --files 256 --callers 256 --untrusted --rounds 32 --output refsUntrusted.csv
npm.cmd --prefix $b run package
npm.cmd --prefix $m run package
$matlab = 'C:\Program Files\MATLAB\R2026b'
$back = @('--pair','new','.',$m,'--pair','base',$c,$b)
python $f @pair @back --impact --files 1024 --callers 64 --rounds 24 --matlab $matlab --output live.csv
python $f @back @pair --impact --files 1024 --callers 64 --rounds 24 --matlab $matlab --output reverse.csv
```

To repeat the client experiments, set `$relative` to a checkout with
the first projection described above. Use the final client for
`prefix` and a copy with `parallel_threshold=32` in
`MatlabNavigationAdmission` for `$pool`. The pilot used the matched
folder for ignore matching on these single-root projects. The shipped
code uses the repository root for nested projects too. The CSV uses
`prefix` for the suffix variant in both series.

```powershell
$first = @('--pair','base',$c,$b,'--pair','relative',$relative,$b)
python $f @first --impact --files 256 --callers 48 --rounds 24 --output relative.csv
python $f @first --files 256 --callers 256 --rounds 24 --output relativeWide.csv
$more = @('--pair','prefix','.',$b,'--pair','pool',$pool,$b)
foreach ($n in 32,80,120,256) {
    python $f @first @more --files 256 --callers ($n-1) --rounds 20 --output "projection$n.csv"
}
$cut = @('--pair','prefix','.',$m,'--pair','pool',$pool,$m)
foreach ($n in 32,64,96) {
    python $f @cut --files 128 --callers ($n-1) --rounds 32 --output "cut$n.csv"
    python $f @cut --files 128 --callers ($n-1) --untrusted --rounds 24 --output "untrusted$n.csv"
}
```
