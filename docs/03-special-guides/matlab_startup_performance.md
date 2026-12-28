# MATLAB startup and the first workspace query

See [the cold index follow-up](matlab_cold_indexing.md) for the repeated parser comparison and the new source batches.

A local MATLAB session starts before the workspace is ready to query.
The benchmark requests the complete symbol catalog when startup returns.
The main measure is the time until the client has that catalog.

## Results

Each time is a median in milliseconds. The change compares medians.
Wins count pairs where the new build took less time.

| Interval | Baseline | Final | Change | Wins |
| --- | ---: | ---: | ---: | ---: |
| Launch to connection file | 11168 | 8204.5 | -26.5% | 8/8 |
| Connection file to ready | 3096 | 114.5 | -96.3% | 8/8 |
| Start to ready | 14628.5 | 8671 | -40.7% | 8/8 |
| MATLAB file calls, empty | 5017.5 | 5077 | +1.2% | 1/4 |
| Cache lookup, empty | 217.5 | 4 | -98.2% | 4/4 |
| Index, empty | 5273.5 | 5154 | -2.3% | 2/4 |
| Cache lookup, saved | 203 | 12 | -94.1% | 4/4 |
| Index, saved | 221.5 | 28 | -87.4% | 4/4 |
| First complete result, empty | 19575.5 | 14210 | -27.4% | 4/4 |
| First complete result, saved | 15057.5 | 7884.5 | -47.6% | 4/4 |

All eight candidate starts avoided the retry. All eight control starts
retried once. The empty-cache index won only two pairs. MATLAB calls took
1.2% longer at the median. The clear gains came from earlier readiness
and faster reuse of saved results. The isolated parser measurements are
in [the server study](https://github.com/etabrail/MATLAB-language-server/blob/main/docs/matlab-startup-and-indexing.md).

Use the [session timings](matlab_startup_results.csv) to compare individual
runs. Each trial used four rounds. Server 1 was the control. Server 2 was
the candidate. The order reversed each round. Each server started MATLAB
twice per round, first with an empty parse cache, then with the saved cache.
The test used a new data directory for each pair. It left OS caches intact.

The baseline revisions were Serena `d128927a` and MATLAB-language-server
`f77c60d`. Both arms used the same Serena driver. The only adapter change
was a setting that the old server ignores. The control added the same
timing counters around cache lookup and MATLAB calls as the candidate.
The host ran Windows on an Intel Core Ultra 9 285H with MATLAB R2026b,
Node 26.15.1 and CPython 3.13.18.

## What changed the result

1. **Startup.** MATLAB spent 1.32 to 1.35 seconds installing project listeners
   in two probes. Serena does not consume project open and close notifications.
   It now requests `MATLAB.projectNotifications = false`. Other clients keep
   the default. This setting applies on local launch. It does not change the
   folders that Serena indexes.
2. **Attachment.** Delaying the connection file did not fix the first
   attachment timeout. The server now waits for the transport to acknowledge
   a subscription before it starts the MATLAB Virtual Machine (MVM) attach.
   In the first trial each control launch retried once. All eight candidate
   launches attached on the first attempt.
3. **Parsing and cache lookup.** The server skips the size lookup for
   unlimited analysis. It reads source files for saved entries concurrently
   within each batch. The first trial still showed a regression. Median
   index time rose from 5865.5 to 5942.5 ms with an empty cache and from
   252.5 to 334.5 ms with saved results. Median first results improved from
   19949 to 15898 ms and from 14016 to 9758.5 ms, respectively.
4. **Version request.** Cache lookup still waited for a call to MATLAB to
   identify its exact version. The second trial included that version in
   the launch data. Remote sessions still request it through the MVM.
   The table above uses this second trial and its own control.

## Reproduce

Build each checkout with `npm.cmd run package` in its server root.
Keep the corresponding `matlab` directory beside each `out` directory.
Run the following command from Serena with its Python environment active.
Replace the first path with the baseline build.

```powershell
python scripts/benchmark_matlab_startup.py --servers ../baseline/out/index.js ../MATLAB-language-server/out/index.js --matlab 'C:\Program Files\MATLAB\R2026b' --rounds 4 --files 200 --output timings.csv
```

The driver writes one short function per UTF-8 file with CRLF endings.
It starts a new language server and a new MATLAB process for every row.
It checks complete coverage, the file count and all 200 function names.
It excludes file generation and shutdown. It measures from adapter
construction, including Node launch and protocol negotiation.

- `launch_ms` and `connection_ms` mark the launch request and detection of
  the connection file. Their difference includes MATLAB process startup.
- `ready_ms` marks the return from `start()`. `first_ms` marks the return
  from the workspace query. `retries` counts attachment retries.
- `index_ms` is the server's workspace timer. `matlab_ms` includes calls
  and data transfer. `lookup_ms` includes parser identification and cache
  reads. These intervals overlap other measurements. Do not add them.
- `parsed` counts files sent to MATLAB. `batches` counts file parser calls.
  An uninstrumented baseline leaves those two fields and the two component
  times blank. `indexed` includes reused files.

The study covers one machine and small functions in one folder. Launch
times varied between sessions. The timings do not predict the cost of
large classes, user startup scripts or a remote MATLAB session.
