# Run a verified MATLAB pair on Windows

Use a clean client checkout and the matching MATLAB-language-server fork.
Install Git, uv, Python 3.13 and Node.js 26 with npm.
Use MATLAB R2024a or later with Signal Processing Toolbox for jam-da.
The pilot used R2026b.

## Build and test

Start PowerShell in the Serena checkout. Set the paths for this machine.
Choose a new name for each candidate. Stop on each command failure.

```powershell
$server = (Resolve-Path ..\MATLAB-language-server).Path
$project = 'C:\wrk\github\jam-da'
$env:MATLAB_PATH = 'C:\Program Files\MATLAB\R2026b'
$store = "$env:LOCALAPPDATA\SerenaMatlab"
$name = 'r1-v55'
$pair = "$store\releases\$name"
python scripts\stage_matlab_pair.py stage $name --server $server --matlab $env:MATLAB_PATH
$env:SERENA_TEST_MATLAB_SERVER_SCRIPT = "$pair\MATLAB-language-server\out\index.js"
Set-Location "$pair\MATLAB-language-server"
npm run lint
node build/checkBundle.cjs --live
npm test
node build/checkBundle.cjs --live
npm run package
node build/checkBundle.cjs --live
Set-Location "$pair\serena"
$python = "$pair\serena\.venv\Scripts\python.exe"
& $python scripts\verify_matlab_contract.py --server-repo "$pair\MATLAB-language-server" --receipt "$pair\paired.json"
& $python -m pytest -o addopts= -q -rs test/solidlsp/matlab/test_matlab_basic.py
& $python scripts\probe_matlab_pair.py --candidate $name --repository $project --release
```

Keep the two checkouts and their dependencies in this directory.
The executable refers to its local Python environment.
The server needs its MATLAB handlers and installed Node dependencies.
Use `--compare-bytes` on the contract check to compare the full bundle
and lockfiles in memory. The receipt records whether each file stayed unchanged,
along with runner settings and per-phase timings. By default the gate builds
the three focused stdio test harnesses once into a disposable directory under
Serena's ignored `tmp/` and runs pytest with `min(6, CPU count)` workstealing
workers; pass `--workers 1`, `--harness-mode source`, or `--scratch-parent` to
override. Review the test summary for skips. Inspect `paired.json` and `live.json`.
Use a clean checkout of the qualified commit for the release probe.
The release probe clones the recorded revision for each interface.
Each clone has its own Serena home. The integration tests read the Git
revision and working tree state from that clone.
It checks compiler navigation, answer budgets and the exact edit sets.
It uses the same compiler and test inventory as the qualification runner.
The original Phase 5 suite requires 84 references and 111 passing MATLAB tests.
The release integration suite requires 86 references and 116 tests.
The CFO compatibility changes raise the test count to 118. They also raise
the public rename count to 21 sites, including the declaration.
The v4 scenario model uses a single identity function. Its compiler has
90 references and five workspace callees. It retains the 118 tests and 21 rename sites.
Both golden fixtures must stay unchanged.
Review the listed documentation references before a real public rename.
A failed trial retains its working directory. See the failure entry and logs.

## Select and restart

```powershell
& $python scripts\stage_matlab_pair.py select $name
& $python scripts\probe_matlab_pair.py --repository $project --output "$pair\post"
```

Selection requires passing paired and release receipts for the candidate.
The second command starts new sessions through the shared selector.
Inspect `post\smoke.json`. Check the loaded module, server path, MATLAB root,
project, protocol and diagnostics for both interfaces.

For an IDE MCP entry use the system Python executable as the command.
Pass the expanded absolute path to `launch.py` as the first argument.
Use each remaining token in the first example as a separate argument.
Use the second example for the CLI REPL client. Both commands use stdio.

```powershell
python "$store\launch.py" launch -- --project $project --context ide --agent-interface tools
python "$store\launch.py" launch -- --project $project --agent-interface REPL
```

Restart existing clients after a switch. Call `initial_instructions` first.
Use separate sessions for repositories that share package names.
For another project use `--repository`, `--symbol` and `--file` with the probe.
Omit `--release`. Use `--interface tools` or `--interface REPL` for one route.
A workspace timeout fails the trial with partial coverage.
Use `--scope file` for a separate file lookup with the same symbol and file.
A file result establishes coverage for that file only.
Use `--output` to keep each trial's logs separate.
The smoke probe copies tracked MATLAB sources, JSON, project settings, memories and README.
Check the project's vendor exclusions before interpreting workspace counts.

## Qualify MATLAB development tasks

Run `scripts/qualify_matlab_pair.py` for development. Routine qualification runs only
`jam-ba-toy`. Select `--project jam-da`, `--project resell-mattress` or
`--project jam-ba` explicitly for integration work. Keep
`scripts/probe_matlab_pair.py` for the release check.

The qualification runner uses Windows, a verified profile, Git, uv,
`matlab-mcp-server` and the MATLAB products that each project needs.
Use the development checkout's Python environment for the driver.
Keep the toy checkout under the specified root. Preserve the toy's history
so the runner can replay the parent of `reuse unified-tail bin scores`.
To restore a missing checkout, run `git clone .\jam-ba-toy.bundle C:\wrk\github\jam-ba-toy`
from the bundle directory.

The toy uses empirical ranks and small arrays. It reproduces the selected
calibration callers, private functions, dynamic startup paths and edits.
It also exercises nested metadata, ranked struct arrays and generated call graphs.
It measures synthetic graph growth. Real application compatibility needs a separate release check.
The runner builds an independent reference tree from `reference/**/*.m.in`
in each bound trial. It passes both roots to the server through
`MATLAB_LSP_BATCH_INPUTS`. The server reads the startup files as text.
The historical baseline runs the reference worker. A separate MATLAB process
runs the production worker after the edit. Both processes check the loaded file.

The following example uses sibling development checkouts. Package the server
once. Use a new output directory each time. The first run checks only the toy.
The second run checks navigation in the toy. The last run repeats the
routine cases on the active pair.

```powershell
$server = (Resolve-Path ..\MATLAB-language-server).Path
$py = (Resolve-Path .venv\Scripts\python.exe).Path
$root = 'C:\wrk\github'
npm.cmd --prefix $server run package
& $py scripts\qualify_matlab_pair.py --root $root --server $server --output tmp\toy-01 --project jam-ba-toy --repeats 1 --jobs 4
& $py scripts\qualify_matlab_pair.py --root $root --server $server --output tmp\trace-01 --case trace --repeats 1
& $py scripts\qualify_matlab_pair.py --root $root --output tmp\matrix-01 --repeats 3
```

To compare a staged release, omit `--server`.
Pass its `profile.json` with `--profile`. Omit both options to verify the
active installation through the shared selector. Each active trial uses a
private copy of the selected configuration and requires strict coverage.
The runner checks the selected release before and after the matrix.
Use `--jobs 1` for timing. The runner launches each session with an isolated
Serena home. It leaves the active selector unchanged.
Repeat `--project`, `--case` or `--interface` to choose a subset.
Both `tools` and `REPL` run by default.

| Case | Required evidence |
| --- | --- |
| `trace` | Resolve the qualified name twice. Collect diagnostics, callers and outgoing calls. Check the private helper in each calibration project. For the toy, distinguish the two private files and resolve both replay routes. |
| `unbound` | Omit the toy worker inputs. Require strict public and private reference queries to refuse both startup sites. Verify that the checkout stays unchanged. |
| `fields` | Check the CFO default and each override in `jam-da`. Verify the source positions. Compare the returned scenario at depths two and eight. Check the nested paths against each golden compile case. |
| `local` | Check the original sites. Rename the helper. Verify its new sites and the exact file contents. |
| `refuse` | Request deletion of the in-use helper. Require all blocking lines and an unchanged checkout. |
| `public` | Check the file move, README and two memories in `jam-da`. In `resell-mattress` check the semantic callers, cache filename, help example and README. Require the cache to find the moved file. |
| `historical` | Start at the parent of the selected change. Replay the integer conversion in `jam-da`, the MATLAB IRR fix in `resell-mattress` and prepared bin handling in each calibration project. |

The calibration replay verifies the public callers, local helper, private helper
and outgoing calls before and after editing `finalize.m`. It reproduces the
conversion failure first. It compares the raw and prepared results for thick,
thin and empty bins. The historical toy replay runs its original 20 tests.
The current toy suite runs 28 tests per supported edit.

### Routine toy cases

- `fields`, `scenario`, `waveform`, `seed`, `json` and `items` check the CFO default, nested values, cache, seed, recursive recipe and ranking contract.
- `batch` and `handle` check route references and indirect dispatch. `mitigation` adds an optional improvement count.
- `public` checks a MATLAB file rename with two callers and a filename dependency.
- `scale-small`, `scale-medium` and `scale-large` use depths 3, 6 and 8 with three call sites per level.
- `chain` feeds each call into the next. `wide` selects a result with 540 paths. The full shape must fit for a pass.
- `heap-pressure` and `map-pressure` are separate experiments. Choose one with `--jobs 1 --repeats 1`.
  Each creates a depth-14 graph in an isolated copy. The first caps Node old space at 512 MiB.
  The second permits 12,288 MiB. Both use a 720-second tool timeout and can terminate the child server.

The runner checks the full index before an edit. A partial semantic response always blocks its case.
Read-only diagnostics after a refusal have no authority to permit an edit. A controlled refusal passes only
the specific safety check. A server failure fails qualification. Graph samples give lower bounds.

### Full jam-ba integration

Use the real project when you need the production data, workspace size or
integration suite. Set `JAM_BA_REFERENCE_ROOT` to a clean, independent
`jam-oleg-iq` checkout at the commit in `third_party/jam-oleg-iq-hybrid.lock.json`.
The development runner verifies the commit and working tree before it supplies
the inputs. Set `JAM_BA_FROZEN_STAGE5` for `TestFollowupStudy/memoryLoadOrder`.
The toy requires neither variable.

```powershell
$env:JAM_BA_FROZEN_STAGE5 = 'C:\wrk\jam-ba-artifacts\stage5'
$env:JAM_BA_REFERENCE_ROOT = 'C:\wrk\github\jam-oleg-iq'
& $py scripts\qualify_matlab_pair.py --root $root --server $server --output tmp\integration-01 --project jam-ba --repeats 1
```

The historical jam-ba suite includes three Unix symlink tests.
MATLAB skips those tests on Windows. The runner requires every test to pass.
Inspect `matlab_results.incomplete` before interpreting a failed trial.

### Check jam-da fields

The `jam-da` check compares the role, file, zero-based position and match type
of each field site. The CFO compatibility suite checks 51 sites across 14
field versions. It queries each of the four assignments in the timing bounds
test separately. It also checks the assignment that converts the legacy field.
At depth eight, it checks every path in the golden compile outputs. It also checks that each unconditional path exists in every output.
This check can expose a missed producer. It cannot establish complete coverage
of dynamic fields or their consumers. Both queries must pass the strict check.

The depth-eight query requests up to three producers, three readers and two
existence checks per field. The runner checks six paths with small site sets.
It compares each total and each source position with the expected values.
Inspect `consumer-paths.json` for the links from configuration and compiler
values to the generator and compiler tests. A partial status still blocks
the operation even when these links match. A name from an unknown input or
deserialized value can still refer to other fields.

Check the JSON encoder and `verifyScenarioParity` for each path. The parity
loop uses the expected names only after the sorted field sets match. The
server links each read to the enumeration of the corresponding input. It
requires both sites for every produced path before it closes a recursive
traversal. Six optional parameter paths have readers only. The golden
cases supply no values for them.

The shape sample shows at most three readers of `blockSinrDb`. The runner
checks the full list in `block-sinr-sites.txt`. The initial scenario has four
readers. The multipath scenario has 13. See `codec-links.json` for 44 more
paths in the channel and waveform metadata. The runner checks both recursive
readers and their enumerations. It checks both channel constructors when
either one can supply the value.

The runner queries the value inside the cache-hit branch in `iqRrcChain`
and `iqWaveform`. It checks
the eight chain members and the ten waveform members against the assignments
on a miss. See `cache-origins.json` for the producer positions. A matching
namespace identifies possible values. When the server recognizes the exact
tuple comparison, it excludes incompatible classes, dimensions, real or
complex storage and values. Unknown components retain all possible matches.
The server can trace an early return on a hit to the sole indexed writer
for that namespace. It requires the same key variable on the miss path and
paired key and value operations in the store. This proof applies to the
guarded result in the indexed workspace. Before the guard, the raw lookup
can include misses and values retained from an earlier session. The server
regression tests require the raw lookup to stay partial.

The server also follows static `get` and `put` methods that use the same
private persistent handle. It verifies the empty store, tuple lookup,
payload slot and success branch. It tracks the published values by
namespace and tuple. Each guarded cache query must pass its own strict
check for both producers and consumers.

The runner selects the Phase 2 inventory when the checkout contains
`matlab/tests/fixtures/multipathGoldenBaseline.json`. The previous inventory
checks 16 sites for `cfoMaxCyclesPerSample`. Phase 2 checks 30 sites for
`cfoMaxCyclesPerSymbol`, 285 scenario paths and 42 jammer metadata origins.
If the multipath checkout also has `matlab/tests/TestChannelIndoorWlan.m`,
the runner uses the Phase 5 inventory. It requires 40 CFO sites, 333 paths,
255 paths with producers, 42 jammer metadata origins and 111 current tests.
It compares both golden fixture sets with the producer tree.

The strict depth-two probe must refuse the truncated view. Its diagnostic
must have no unresolved candidates, coverage causes or field limit. The
server can inspect up to eight levels to prove recursive reads before it
limits the display. The separate depth-eight query allows 500,000 characters
on each interface. It must return a complete tree without truncation.
Every required usage and shape query must pass the strict check.

The server shares the graph for requested outputs at each call site. It
stores one consumer edge directly until a second edge is needed. Shape
analysis stops at 100,000 consumer visits or 40,000 producer visits. A
recursive visitor must account for each reachable field and its check.
The server excludes a conditional field only if it can prove that no
argument from this output supplies the field to the visitor.

The IRR replay checks the failure on the historical inputs before editing.
It runs the historical tests on the edited copy. It compares four results
with the Python implementation in a separate checkout of the current revision.
That checkout stays outside the language server workspace.

Private function lookup uses the caller directory. A reference result can
identify private helpers even when rename and deletion remain unsupported.
Inspect `diagnostic_references` for confirmed sites and unresolved candidates.
The candidate list can be a sample. Use the total for the coverage decision.

The driver checks committed source files in temporary clones.
It ignores pending edits in the project under test.
It creates MATLAB project settings only in clones that lack them.
For eligible edits, it calls `check_matlab_code`, checks MATLAB bindings,
runs focused tests and runs the full suite.
The mixed-language check also runs pytest and compares four IRR values.
After successful tests the runner compares the files again, including golden fixtures.

Read `summary.json` and `comparison.json` first.
Check each `result.json`, `changes.diff` and the corresponding logs.
The runner exits with a nonzero code for blocked work, a preflight alone,
failed checks or divergent results. A successful refusal has `outcome=refused`.
Keep that result separate from a completed edit.
The driver checks scripted actions. It does not certify autonomous tool selection.

### Require complete coverage

Set `require_complete=True` on `find_symbol`, `find_referencing_symbols`,
`find_implementations`, `find_outgoing_calls`, `find_field_path_usages`,
`get_struct_shape`, and `find_impacted_tests` for required queries. MCP tools and `s.lsp` use the
same check. For example, the following query requests the callers of the
local cache helper.

```python
refs = s.lsp.find_referencing_symbols(
    name_path="findKeyIndex",
    relative_path="matlab/src/+aa/+internal/cache.m",
    require_complete=True,
)
```

The check uses the typed analysis result before formatting it.
It rejects partial and unsupported analysis.
For structure queries it also rejects depth and field limits.
The check applies to the requested scope. A successful file search cannot
establish workspace coverage. A shorter display can omit sites from a complete
analysis. Retrieve the necessary sites before editing.

On `IncompleteCoverageError`, stop the dependent operation.
Repeat the original query without the flag only to diagnose the limitation.
Keep its scope intact. Resume only after a complete result on the current
source. Respect rename and deletion refusals. Do not substitute a text edit.
After a write, inspect the diff and repeat the required queries on the new state.
If synchronization fails after a commit, reopen the session and inspect the
changed files before taking any further action.

The flag defaults to false for existing clients. It provides a query check.
It does not lock independent editing tools or shell access.

### Phase 2 & Phase 3 capabilities and public qualification

Beyond core navigation and refactoring, the verified MATLAB pair (Protocol v55) supports:

- **Class & Type Hierarchy (`find_type_hierarchy`, optional tool / optional `lsp.find_type_hierarchy` REPL API):** direct supertypes and legal direct subtypes respecting `Sealed` and `AllowedSubclasses`.
- **Modern `arguments` block analysis:** `arguments (Output)` return-type inference for outgoing calls and receiver resolution, plus `arguments` Name-Value struct parameters (`Name=Value`, omitted optional positional arguments, `arguments (Repeating)`, and `struct(a=1)`).
- **Snapshot-keyed field-graph caching:** repeat and cross-file `find_field_path_usages` / `get_struct_shape` queries on an unchanged workspace snapshot reuse the frozen field solve.
- **Opt-in struct contract auditing (`get_struct_shape(..., audit_contract=True)`):** closed-world reporting of `missing_required_field`, `unchecked_conditional_read`, and opt-in `dead_write` (`include_dead_writes=True`) while abstaining soundly on partial or depth-truncated subtrees.
- **Canonical formatting and transactional code actions (`format_file`, `get_code_actions`, `apply_code_action`, optional tools / optional `lsp.*` REPL APIs):** MATLAB `formatCode.m` formatting with CRLF and single UTF-8 BOM preservation, plus live MLINT `(CAN FIX)` quick-fixes with dry-run previews and TOCTOU verification.
- **Process-isolated static test-impact selection (`find_impacted_tests`, optional tool / optional `lsp.find_impacted_tests` REPL API):** server-owned MATLAB test classification and bounded reverse caller/subtype traversal (`matlab/resolveTestImpact`) across `matlab.unittest.TestCase`/`matlab.perftest.TestCase`/`matlab.uitest.TestCase` classes/methods/parameters and confirmed `functiontests` suites (plus generic traversal for Python/JS/TS/Go/Rust), emitting a process-isolated `matlab -batch "assertSuccess(runtests(...))"` command without executing user tests inside the LSP MVM. On authoritative MATLAB workspaces, clean traversals return `status="complete"`; on non-authoritative LSP backends or when dynamic/config/fixture/script/untracked gaps exist, `status="partial"` is returned so `require_complete=True` fails closed.
- **Cross-language LSP 3.17 Call Hierarchy:** `find_outgoing_calls` also works on non-MATLAB LSP 3.17 servers that implement `textDocument/prepareCallHierarchy` (e.g. TypeScript, Rust, Go, Java, C++, C#, Swift, Kotlin, Haskell; note that Serena's default Python server `pyright` does not implement Call Hierarchy and reports `unsupported`) as best-effort (`status="partial"`, failing closed when `require_complete=True`).

To qualify all Phase 2 & Phase 3 capabilities on any machine without private repositories, run:

```powershell
& $python scripts\qualify_matlab_capabilities.py --candidate $name --output "$pair\capabilities"
```

Or against sibling development checkouts:

```powershell
& $py scripts\qualify_matlab_capabilities.py --server $server --matlab $env:MATLAB_PATH --output tmp\cap-qual
```

## Roll back

Run `python "$store\launch.py" rollback` to select the previous verified pair.
Restart both clients. Repeat the smoke command with a fresh output directory.
Compare the reported paths with the previous profile. On the first deployment
there is no previous verified pair. Stop using the pilot if its smoke test fails.
The pilot leaves the global Serena configuration unchanged.

## List and prune releases

Each staged candidate owns its own Python environment and Node bundle (~650 MB).
Inspect staged releases and reclaim superseded ones without affecting `active` or `previous`:

```powershell
python "$store\launch.py" list --sizes
python "$store\launch.py" prune --keep 0 --dry-run --sizes
python "$store\launch.py" prune --keep 0 --sizes
```

- `list` shows each release's selector role (`active`, `previous`, or `-`), verification state (`verified`, `paired-only`, `staged`, or `incomplete`), protocol version, MATLAB release, and staging timestamp (`--sizes` adds disk usage; `--json` emits machine-readable output).
- `prune` unconditionally protects the `active` and `previous` releases recorded in `active.json`, plus the `--keep N` newest releases (default `2`) and any release pinned via `--keep-release NAME`.
- Pass `--dry-run` first to preview the kept and removable releases without deleting files.
- `prune` fails closed if `active.json` is malformed or if a `--keep-release` name does not exist, and ignores symlinks, junctions, and non-directory entries under `releases/`.
