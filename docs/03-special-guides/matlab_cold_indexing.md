# Cold MATLAB workspace indexing

See the [large workspace follow-up](matlab_large_startup.md) for 1,024 to 2,048 files.

The initial index of 200 small functions took **34.2% less time**.
Serena requests up to 100 source texts per MATLAB call. The language
server prepares the source, retains it for the index and sends only
files that need parsing. MATLAB still produces the declarations.

## Paired results

The test ran six rounds with an empty parse cache and a fresh MATLAB
process for every row. Each pair used the same files. The order reversed
after each round. Each timing is a median in milliseconds. Wins count
pairs where the new build took less time.

| Interval | Previous | New | Change | Wins |
| --- | ---: | ---: | ---: | ---: |
| MATLAB calls | 5229.5 | 3420 | -34.6% | 6/6 |
| Workspace index | 5265.5 | 3465.5 | -34.2% | 6/6 |
| Ready to complete catalog | 5335 | 3529.5 | -33.8% | 6/6 |
| Start to ready | 9623 | 9845 | +2.3% | 3/6 |
| Start to complete catalog | 15321 | 13694.5 | -10.6% | 4/6 |

The median paired index saving was 1835 ms. The smallest was 1442 ms.
Every result had complete coverage and the expected function in each
of the 200 files. The two slower end-to-end runs spent an extra 2635
and 4222 ms reaching readiness. The change targets indexing after
attachment.

In the new build the median time inside the MATLAB batch handler was
2885 ms. The median difference between the complete calls and the handler
was 542 ms. Node took 5 ms to read and prepare source and 3 ms to decode
responses. The first batch took 2231.5 ms including transport. Its
handler took 1901 ms. These are separate medians. Several timers overlap.

## Investigation of the previous regression

The [previous comparison](matlab_startup_performance.md) showed a 1.2%
increase in total MATLAB call time. That timer included transport,
scheduling and first-use costs. It did not isolate the document parser.

We rebuilt `f77c60d` with the original timing counters and compared it
with `916d6f0` again. The median call time rose 1.8%, from 4945 to 5036 ms.
Changes by pair were +315, -221, -51 and +395 ms. Median lookup fell from
216 to 4.5 ms. The complete index fell 2.0%, from 5177.5 to 5076.5 ms,
with two wins in four pairs.

In a separate trial, putting the version request back before parsing
made both indexes slower. Returning JSON gave inconsistent results.
Increasing the batch size from 25 to 100 reduced the number of calls
from eight to two. Moving source preparation to the server removed most
of MATLAB's file handling cost. See the [server trials](https://github.com/etabrail/MATLAB-language-server/blob/main/docs/matlab-cold-workspace-indexing.md)
for individual attempts and measurements.

## Second workload

A second workload used 101 functions with six conditional blocks each,
Unicode comments, mixed LF, CRLF and CR line endings and an optional
UTF-8 BOM. The last batch contained one file. The new index won both pairs.
Median call time fell from 4690 to 3472.5 ms. Median index time fell
25.4%, from 4739.5 to 3537 ms.

**The complete result took longer in both runs.** Median startup rose
from 9494 to 11502.5 ms. That increase outweighed the index savings.
Median start-to-result time rose 5.6%, from 14267 to 15066.5 ms.
Two pairs give limited evidence about startup.

In a separate cache check, the first launch indexed the same 101 files
in 3237 ms. A new session reused all 101 results in 26 ms with zero
file parser calls.

## Reproduction

The host ran Windows on an Intel Core Ultra 9 285H with MATLAB R2026b,
Node 26.15.1 and Python 3.13.18. Cold means a new process and empty parse
cache. The test did not flush OS caches. It excluded file creation and
shutdown. Both workloads are generated functions in a single folder.

Build each server with `npm.cmd run package` in its checkout. Keep the
corresponding MATLAB directory beside each output directory. Use the
Serena environment from this checkout. Substitute the local build paths
in these PowerShell commands.

```powershell
$baseline = '../baseline/out/index.js'
$candidate = '../MATLAB-language-server/out/index.js'
$matlab = 'C:\Program Files\MATLAB\R2026b'
python scripts/benchmark_matlab_startup.py --servers $baseline $candidate --matlab $matlab --cold-only --files 200 --rounds 6 --output pairs.csv
python scripts/benchmark_matlab_startup.py --servers $baseline $candidate --matlab $matlab --cold-only --workload branches --files 101 --rounds 2 --output mixed.csv
python scripts/benchmark_matlab_startup.py --servers $candidate --matlab $matlab --workload branches --files 101 --rounds 1 --output reuse.csv
```

The [session CSV](matlab_cold_sessions.csv) identifies builds by trial
and server number. All tests used the adapter from this change. Earlier
servers ignore the source batch setting. The previous Serena revision
was `753b60a6`.

| Trial | Server 1 | Server 2 |
| --- | --- | --- |
| repeat | `f77c60d` with the previous timing counters | `916d6f0` |
| pairs | `916d6f0` | New build |
| mixed | `916d6f0` | New build |
| reuse | New build | Single build |

To repeat the original comparison, use the first command with the
two older server paths and four rounds. The original `f77c60d` needs the
`Workspace parse counts` timers from `916d6f0` for component measurements.
Blank fields indicate a timer that the build did not report.
`matlab_ms` sums the complete MVM calls. `handler_ms` sums time inside
the MATLAB handler. `source_ms` and `decode_ms` measure server work
outside the calls. `index_ms` includes all of these plus discovery,
cache lookup, committing results and saving the cache.
