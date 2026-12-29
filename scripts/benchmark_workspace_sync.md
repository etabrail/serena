# Workspace synchronization on Windows

For a source edit after 5,000 unrelated writes, synchronization took 6.81 ms with `auto` and
214.68 ms with the original traversal. The initial scan took longer with `auto`. The gain on a
live tool depends on how much time its language server and result rendering take.

[Driver](benchmark_workspace_sync.py) � [219 review samples](../docs/_static/workspace-sync-review.csv) �
[Configuration](../docs/02-usage/050_configuration.md#notifying-language-servers-of-file-changes)

## Measurements after review

The table gives median milliseconds from one session per variant on Windows. The driver checked
event counts and compared the rendered answers. It ran ten Pyright trials and five trials for each
other repeated operation. It started the servers after the initial scan in the revised versions.
The original version started them first.

| Operation | Original | Revised `full` | Revised `auto` |
| --- | ---: | ---: | ---: |
| Initial scan, 257 Python sources and 3,000 CSV files | 70.20 | 84.58 | 159.55 |
| Synchronization after a two-second pause | 195.41 | 102.95 | 1.20 |
| Log append beside 3,000 CSV files | 184.84 | 95.96 | 0.43 |
| Source edit after 1,000 unrelated writes | 175.60 | 98.37 | 2.00 |
| Source edit after 5,000 unrelated writes | 214.68 | 94.95 | 6.81 |
| Pyright overview, back-to-back | 129.06 | 41.51 | 0.66 |
| Pyright overview, new class | 135.77 | 43.42 | 6.27 |
| Live MATLAB references, back-to-back | 195.12 | 42.57 | 7.42 |
| Live MATLAB references, create a caller | 276.15 | 132.44 | 102.70 |
| Live MATLAB references, remove a call by editing | 220.95 | 80.56 | 51.24 |
| Live MATLAB references, replace the file | 238.18 | 115.26 | 82.04 |
| Live MATLAB references, delete the file | 240.66 | 92.00 | 57.12 |

The first five rows use a stopped Pyright adapter. Each trial excludes the time spent waiting and
writing files. The two-second pauses accumulated 37,096 to 431,352 bytes of journal traffic.
The slowest check after a pause took 24.17 ms in `auto`. Back-to-back queries typically saw zero
bytes. They measure the best case. The live MATLAB creation trials included a 960.52 ms call in
`auto`. Five trials cannot establish a reliable tail latency.

The unrelated writes occurred outside the project on the same volume. The two workloads produced
median journal distances of 244,744 and 1,242,544 bytes. Both exceed the earlier replay limit of
about 130 KiB on a 257-file tree. The revised reader budgets 24 KiB per tracked file or directory,
with a 64 KiB minimum and a 32 MiB maximum. This limits replay work after a long pause. None of
the traffic trials required a directory listing or a recovery scan. A new name still requires a
parent listing when Windows omits the name from a journal record.

## Earlier benchmark series

[4,269 samples](../docs/_static/workspace-sync-samples.csv) �
[333 session summaries](../docs/_static/workspace-sync-sessions.csv)

These measurements predate the review fixes. They cover more workspace sizes and repeated
sessions. The repeat rows measure back-to-back calls. Use the table above for the revised code.

### Tool latency

Times are milliseconds from `apply` through rendering. Each cell shows the median of session medians.
The last column divides the original median by the `auto` median. The session file also gives the paired
differences and ratios, startup times, initial scans and inclusive 95th percentiles. The ratio of the
medians can differ from the median of paired ratios.

| Tool and operation | Original | New `full` | `auto` | Original / `auto` |
| --- | ---: | ---: | ---: | ---: |
| Pyright overview, first call | 226.46 | 133.03 | 106.67 | 2.1× |
| Pyright overview, repeat | 112.08 | 27.65 | 0.47 | 236.6× |
| Pyright overview, new class | 133.60 | 51.65 | 3.86 | 34.6× |
| Live MATLAB, first call | 4,266.74 | 4,401.82 | 4,140.23 | 1.0× |
| Live MATLAB, repeat | 122.69 | 38.26 | 8.38 | 14.6× |
| Live MATLAB, create a caller | 194.47 | 127.67 | 86.24 | 2.3× |
| Live MATLAB, remove a call by editing | 155.68 | 84.26 | 45.95 | 3.4× |
| Live MATLAB, replace the file | 181.64 | 108.69 | 67.37 | 2.7× |
| Live MATLAB, delete the file | 155.82 | 88.23 | 47.46 | 3.3× |
| Indexed MATLAB, 2,049 files and four callers, repeat | 765.25 | 241.04 | 6.09 | 125.6× |
| Indexed MATLAB, 5,120 sites in 81 files, repeat | 165.14 | 148.86 | 191.62 | 0.86× |

- The three live sessions per variant each included 30 quiet queries and 30 cycles of four immediate
  post-save queries. The driver required complete coverage, checked the known callers and compared
  rendered results across all variants. A separate run with five fresh targets measured 331 / 217 /
  144 ms for original / `full` / `auto`. It also checked 20 post-save queries per variant.
- The indexed MATLAB harness uses a prepared index. Its timings cover lookups only. Live servers
  supplied the evidence for edit visibility. The tool total includes any wait inside the request.
  The driver does not time server-side indexing separately from the first request.
- All six dense sessions are included. In the first three, the medians were 153 / 123 / 131 ms.
  The repeat was noisy across all three variants. The host reported 100% CPU load just after the run.
  The slowest `auto` sample spent 0.78 ms synchronizing out of 2,130 ms. A separate `cProfile` run
  over nine calls attributed 2.25 of 3.89 seconds to rendering and 0.008 seconds to synchronization.
  There is no reliable end-to-end improvement for this workload.
- The median session p95 for a repeated live search went from 139.47 to 10.36 ms. The p95 after
  an overwrite went from 182.16 to 51.97 ms. Pyright repeats went from 164.49 to 0.52 ms.

### Where the time goes

The new `full` path avoids resolving paths for an empty reservation table. Both new modes use live
file metadata on Windows and keep alternate paths through trusted links. This corrects stale directory
metadata for hard links and makes the choice of a direct external path independent of enumeration order.
Compare `auto` with the new `full` column to isolate the effect of incremental discovery.

| Cost in ms | Original | New `full` | `auto` |
| --- | ---: | ---: | ---: |
| Live MATLAB server start | 6,377 | 6,696 | 6,365 |
| Initial 257-file MATLAB scan | 34.01 | 48.33 | 59.24 |
| Quiet synchronization during a live search | 115.74 | 31.71 | 0.45 |
| Initial Pyright scan | 24.55 | 26.65 | 40.16 |
| Quiet synchronization during an overview | 111.37 | 27.04 | 0.18 |
| Quiet synchronization with 2,049 files | 758.05 | 233.16 | 0.27 |
| Quiet synchronization with 5,120 sites | 39.59 | 14.63 | 0.59 |

The median session mean of Python CPU time per repeated live search went from 119.79 to 6.25 ms.
Windows CPU accounting is coarse for short calls. During quiet live searches, Python used
121.6 / 119.6 / 122.7 MiB of resident memory and 228 / 228 / 229 handles. These measurements
exclude child processes. The detector keeps a volume cursor and has no idle worker.
The driver did not measure whole-machine idle power.

### File detection and recovery

These measurements use a configured Pyright adapter with its process stopped. Each sample checks
the count of file events. They exclude language server work. The two additional roots overlap.
A trusted junction in the project points to the nested root.

| Operation | Original ms | New `full` ms | `auto` ms |
| --- | ---: | ---: | ---: |
| 257 files, quiet | 118.06 | 33.23 | 0.20 |
| One overwrite | 131.81 | 50.98 | 0.45 |
| 32 overwrites | 119.58 | 58.34 | 4.36 |
| 400 unrelated writes on the same volume | 120.06 | 54.56 | 0.86 |
| Overlapping roots, quiet | 155.08 | 57.76 | 0.85 |
| One overwrite visible through three paths | 156.71 | 57.86 | 1.51 |
| Move a directory with 20 files | 174.81 | 59.01 | 4.75 |

- A quiet poll checked one root, or three roots and one junction, with zero file rechecks.
  The 400 unrelated writes produced a median of 1,203 records and 96,528 journal bytes. They
  caused no workspace listing. The quiet 257-file median lock wait was 0.0002 ms. The lock
  was held for 0.19 ms. These are uncontended measurements.
- In a separate 24-junction trial, quiet synchronization took 3.50 ms. One save required
  26 path observations and took 8.83 ms. It produced one event.
- The ordinary-user journal omitted names on this host. With 1,025 sources, one overwrite
  took 0.53 ms in a single directory and 0.51 ms in groups of 64. A creation listed 1,027
  or 65 names and took 2.63 or 0.93 ms. No unchanged descendant tree needed a traversal.
- Two synthetic 10,000-file trials used no records from before discovery. A controlled gap
  forced a rescan without changing the host journal. Recovery took 2.28 s with all files closed
  and 1.64 s with one reader held open. The second quiet checks took 0.42 and 0.56 ms.
  They rechecked zero and one file respectively. With the reader open, each append produced
  zero new journal records. Both the pre-gap and post-gap queries reported the change.
  These trials simulated lost history. They did not force a real journal rotation.

## Coverage and limits

Serena samples the next journal position before reading an interval. It defers later records to
the next query. A gap or a large backlog triggers a scan of the affected workspace paths.
The reader discards unrelated file references without decoding names. Only a trusted workspace
can follow links outside its root. Directory listings recover missing names.

[NTFS can combine writes while a stream is open](https://learn.microsoft.com/windows/win32/fileio/change-journal-records).
A short-lived [filter oplock](https://learn.microsoft.com/windows-hardware/drivers/ifs/granting-oplocks)
checks for earlier opens during discovery and after changes. Serena checks the main stream and
named streams with read, write and delete sharing. It cancels each request immediately. If a
stream can still be open, Serena checks the file on the next query. It tracks data writes until
the final close. A close summary can supply evidence of a write if Serena saw no earlier record.
A large set of open files can reduce the speedup.

The freshness contract covers completed changes observable by the full scan. The scan compares
modification time, size and file identity. All three can match after a rewrite. When available,
`auto` also uses journal data-write records to refresh clean buffers. Concurrent writers can
produce a mix of versions across files.

Only local Windows NTFS ran on physical storage. The tests used controlled inputs for unavailable
storage, mixed-volume fallback and journal gaps. A second physical volume, an SMB share, Linux
and macOS remain unverified. No speed threshold was used.

## Reproduce

The test machine ran Windows 11 build 26300 on an Intel Core Ultra 9 285H. It used CPython
3.13.18, PyWin32 311, Node 26.15.1, Pyright 1.1.403 and MATLAB R2026b. The reference checkout
was Serena `39ffbab5` with its existing local MATLAB changes. The paired MATLAB language server
was version 1.3.17 at `ccd75d3` with the existing local build. Both variants used the same server
and dependencies. To repeat the comparison, point `$base` at a preserved copy of the original
Serena tree. Use the same sibling MATLAB server build for all workers.

```powershell
$base = 'tmp/sync-study/control/serena'
$driver = 'scripts/benchmark_workspace_sync.py'
$matlab = 'C:\Program Files\MATLAB\R2026b'
# Measurements after review
uv run python -B $driver --baseline $base --workload traffic --files 257 --rounds 5 --sessions 1 --output revised-traffic.csv
uv run python -B $driver --baseline $base --workload pyright --rounds 10 --sessions 1 --output revised-pyright.csv
uv run python -B $driver --baseline $base --workload live --matlab $matlab --rounds 5 --sessions 1 --output revised-live.csv

# Additional workloads and longer runs
uv run python -B $driver --baseline $base --workload pyright --output pyright.csv
uv run python -B $driver --baseline $base --workload live --matlab $matlab --output live.csv
uv run python -B $driver --baseline $base --workload indexed --files 2049 --output indexed.csv
uv run python -B $driver --baseline $base --workload indexed --files 81 --callers 80 --sites 64 --sessions 6 --output dense.csv
uv run python -B $driver --baseline $base --workload sync --output sync.csv
uv run python -B $driver --baseline $base --workload roots --output roots.csv
uv run python -B $driver --baseline $base --workload live --matlab $matlab --distinct --sessions 1 --rounds 5 --output distinct.csv
uv run python -B $driver --baseline $base --workload roots --links 24 --sessions 1 --rounds 5 --output links.csv
uv run python -B $driver --baseline $base --workload sync --files 1025 --sessions 1 --rounds 6 --output flat.csv
uv run python -B $driver --baseline $base --workload sync --files 1025 --partition --sessions 1 --rounds 6 --output group.csv
uv run python -B $driver --baseline $base --workload history --files 10000 --sessions 1 --rounds 3 --output history.csv
uv run python -B $driver --baseline $base --workload history --files 10000 --hold --sessions 1 --rounds 3 --output held.csv
```

Each session rotates the order of the three variants. Each worker starts a separate process with a
fresh fixture and cache. The driver measures the first query and discards three warmups. It keeps
30 routine samples by default. The `sync` workload uses three trials each for creates, deletes, unrelated writes
and bursts. The `roots` workload adds and renames one subtree per session. `history` runs only `auto`.
To split a series across invocations, set `--sessions 1` and use consecutive `--session` offsets from zero.

The sample file records times in milliseconds and RSS in bytes. `entries` counts admitted paths,
`directories` counts admitted directories, `listed_names` includes ignored entries, and `rechecks`
counts roots, links and uncertain files scheduled for another check. Some counters and lock timing
were added after the first tool runs. Blank cells mean no measurement. The session file groups by
workload, session, operation and variant. Savings use the reference median minus the variant median.
