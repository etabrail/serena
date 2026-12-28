# Cold MATLAB startup before indexing

The updated server cut median time from the MATLAB launch message
to MVM attachment from **5,813 ms to 5,398.5 ms**. It won eight
of twelve pairs. The change reduced work in the MATLAB startup
function. The launcher and readiness signal stayed the same.

The [previous study](matlab_large_startup.md) timed the first
workspace catalog. This study disables workspace indexing and
sends no symbol request. The [server study](https://github.com/etabrail/MATLAB-language-server/blob/2520e303a535da6b32535b965aa80632ec94417d/docs/matlab-startup.md)
covers the release checks, path setup and the rejected prototype.

## Main comparison

Both builds used the same Node bundle from server `8d48f7b`.
The updated MATLAB files came from `2520e30`. The benchmark used Serena
`36d282dd` with the new `--ready-only` switch. We used one
Windows 11 Pro host with an Intel Core Ultra 9 285H, MATLAB
R2026b, Node 26.15.1 and Python 3.13.18.

Each round used the same generated project of 2,048 functions in
17 folders. Each build started a new adapter, Node process and
MATLAB process with its own empty data directory. We kept the
Windows file cache. We reversed the launch order after every
round. We excluded fixture creation, CSV output and shutdown.
We removed the MATLAB diagnostic timers for these 24 launches.

The table shows medians in milliseconds. The change compares the
two medians. A win means a shorter time in the same pair.

| Interval | Baseline | Updated | Change | Wins |
| --- | ---: | ---: | ---: | ---: |
| Adapter creation to launch message | 360.5 | 356.5 | −1.1% | 6/12 |
| Launch message to connection file | 5,690 | 5,281 | −7.2% | 8/12 |
| Connection file to MVM attachment | 116.5 | 123 | +5.6% | 4/12 |
| **Launch message to MVM attachment** | **5,813** | **5,398.5** | **−7.1%** | **8/12** |
| Adapter creation to return from `start()` | 6,192.5 | 5,749.5 | −7.2% | 8/12 |

The median saving within a pair was 627 ms for launch to
attachment. The updated build won four of six pairs in each
launch order. The largest saving was 2,252 ms. The largest
slowdown was 1,711 ms. These small samples show substantial
variation. They do not guarantee a faster launch on every run.

## Other trials

| Trial | Baseline, ms | Trial, ms | Wins | Decision |
| --- | ---: | ---: | ---: | --- |
| `jvm` | 4,905 | 5,837 | 1/4 | Keep the default Java setting. |
| `version` | 4,760.5 | 5,654 | 1/4 | No standalone launch gain from changing release checks. |
| `profile` | 6,333 | 4,897 | 4/4 | Reject the prototype. It changed the working directory. |
| `traced` | 6,529 | 5,220.5 | 4/4 | Use only for analysis of the corrected startup function. |

All four rows measure launch to attachment. Each row has its own
baseline sessions. Three additional `phase` sessions timed the
first release check and each path update. We kept the instrumented
and exploratory trials out of the main comparison. The diagnostic
timers showed a reduction of about 337 ms in median initialization
time for the corrected build.

## Read the data

The [session CSV](../_static/matlab-ready.csv) contains 59 launches.
Select `trial=final` for the main comparison. Pair rows by `trial`
and `round`. The `server` column gives the one-based argument number.
The `position` column gives launch order within each round. All
sessions attached without a retry.

The benchmark sets `index_workspace=False` and times the adapter's
log messages with Python's monotonic performance counter.

- `launch_ms` marks the launch message before command construction.
- `connection_ms` marks the first connection file notification.
- `attached_ms` marks the explicit `MVM attach success` message.
- `ready_ms` marks the return from `start()`. The driver requires
  the attachment message by this point. It stops the server and
  rejects sessions that reported workspace parse or index counts.
- `launch_to_attach_ms` subtracts the launch timestamp from the
  attachment timestamp. The combined CSV also splits that interval
  at the connection file into `before_connection_ms` and `attach_ms`.

## Checks

The startup and path-reset test passed in a fresh MATLAB process.
The server suite passed 1,449 tests. The Serena adapter and request
selection had 322 passes and three skips. A separate driver check
accepted an attachment and rejected a folder message alone, a
timeout and an index count during shutdown. These simulated cases
supplied no timings. A live regression check with seven files
returned the expected catalog with empty and saved caches.
We excluded both catalog requests from the study.

## Reproduction

Use the Serena Python environment. Check out the baseline server
at `../base-MATLAB-language-server` and the updated server at
`../MATLAB-language-server`. Install dependencies in the baseline.
Build the bundle there and copy it to the same location in the
updated checkout. Keep each checkout's own MATLAB folder.

```powershell
$base = '../base-MATLAB-language-server'
$new = '../MATLAB-language-server'
$matlab = 'C:\Program Files\MATLAB\R2026b'
npm.cmd --prefix $base run package
New-Item -ItemType Directory -Force -Path "$new/out"
Copy-Item "$base/out/index.js" "$new/out/index.js"
python scripts/benchmark_matlab_startup.py --servers "$base/out/index.js" "$new/out/index.js" --matlab $matlab --ready-only --files 2048 --folders 17 --rounds 12 --output final.csv
```

To repeat the Java trial, put the following launcher in the
baseline `out` directory as `nojvm.js`. Use it as the second
server in place of the updated bundle. Run four rounds.

```js
process.argv.push('--matlabLaunchCommandArgs=-nojvm')
require('./index.js')
```

For the release-only trial, use the new `initmatlabls` and path
exclusion helper. Keep the baseline sequence of individual
`addpath` calls. Pass the year through shadow setup, the reset
callback and the `clc` helper. Use `releaseYear < 2023` for
the `clc` condition. Run four rounds with the baseline first.
