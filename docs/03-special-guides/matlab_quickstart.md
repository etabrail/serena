# MATLAB Quickstart Guide

Serena integrates with MATLAB through a matched [MATLAB Language Server](https://github.com/etabrail/MATLAB-language-server) implementing **MATLAB Analysis Protocol v56** (`experimental.matlabAnalysisProtocol: { "version": 56 }`).

For detailed protocol settings and refusal/coverage semantics, see [MATLAB configuration](../02-usage/050_configuration.md#matlab). For internal Windows release staging and private benchmark qualification, see [MATLAB Pair Staging & Internal Qualification](matlab_pair.md).

## Prerequisites

- **MATLAB R2026a or later** installed and licensed locally on Windows or Linux. macOS may work but is not tested.
- **Node.js `>=26.0.0`** on `PATH` (both Serena and the server reject Node.js 25 and earlier).
- **Python 3.11–3.14** (or `uv`) with Serena installed.
- **Matching MATLAB Language Server checkout** built for Analysis Protocol v56.

## 1. Obtain or build the MATLAB Language Server

### Option A: Zero-config managed download (default)

Serena pins the official `protocol-v56.3` release archive (`matlab-language-server-v56-1.3.17.tar.gz`) and its SHA-256 checksum by default. If you omit both `server_script` and `server_archive`, Serena downloads, SHA-256-verifies, and caches the self-contained archive automatically on first MATLAB use (or upfront via `serena download-ls-dependencies matlab`).

### Option B: Build from a source checkout

Clone and package the matching server checkout:

```bash
git clone https://github.com/etabrail/MATLAB-language-server.git
cd MATLAB-language-server
npm ci
npm run package
```

This produces `out/index.js`, which runs alongside the checkout's `matlab/` helper directory and `node_modules/` (`chokidar`).

To build a portable, self-contained v56 release archive (~1 MB `.tar.gz` bundling `out/index.js`, `matlab/`, and `chokidar`'s pure-JS runtime closure plus `.sha256` and `.manifest.json`) that can be copied to other machines without cloning the repository or running `npm ci`:

```bash
npm run package-release
```

To verify the production bundle against your local MATLAB installation before wiring up Serena:

```bash
# Set MATLAB_PATH if `matlab` is not already on PATH
node build/checkBundle.cjs --live
# Or verify an extracted standalone archive:
node build/checkBundle.cjs --entry /path/to/extracted/out/index.js --live
```

A healthy build prints `Bundle OK, protocol v56, ...`.

## 2. Configure Serena

Add `ls_specific_settings.matlab` to your global `~/.serena/serena_config.yml` so it applies across all MATLAB repositories and git worktrees.

**From a local source build (`server_script`):**

```yaml
ls_specific_settings:
  matlab:
    server_script: /absolute/path/to/MATLAB-language-server/out/index.js
    # matlab_path: /path/to/MATLAB   # optional; overrides MATLAB_PATH and PATH discovery
    index_workspace: true
```

**From a SHA-256-verified self-contained release archive (`server_archive`):**

```yaml
ls_specific_settings:
  matlab:
    server_archive: /absolute/path/to/matlab-language-server-v56-1.3.17.tar.gz # or https:// URL
    server_archive_sha256: <64-char-hex-sha256-from-.sha256-file>
    # server_archive_allowed_hosts: [artifacts.example.com] # optional for private HTTPS mirrors
    index_workspace: true
```

On Windows, use forward slashes or escaped backslashes (for example `C:/path/to/MATLAB-language-server/out/index.js`).

> **Note:** Setting `ls_specific_settings.matlab` inside a repository's `.serena/project.yml` replaces the global `matlab` block wholesale rather than merging keys, so any project-level override must repeat `server_script` (or `server_archive` + `server_archive_sha256`).

## 3. Validate setup and run a health check

Install/verify a configured `server_archive` and validate prerequisites without starting a full MCP session:

```bash
serena download-ls-dependencies matlab
```

This extracts and verifies `server_archive` (checking SHA-256 and `release-manifest.json` protocol `v56`) if configured, and validates `server_script`, Node.js `>=26.0.0`, and MATLAB installation discovery (Serena does not download or discover VS Code MATLAB extensions).

Then register your MATLAB repository and run the end-to-end health check:

```bash
cd /path/to/your-matlab-project
serena project create --language matlab
serena project health-check
```

## Choosing an MCP interface (`tools` vs `REPL`)

- **`tools` interface (default):** Exposes individual MCP tools and enforces strict read-only / mode-level tool filtering.
- **`REPL` interface (`--agent-interface REPL`):** Exposes `initial_instructions` and `serena_repl` (`s.lsp.*`), reducing upfront tool-schema overhead by ~10x and allowing Python-side batching/filtering of large reference or struct-shape results. Per [Security](../02-usage/070_security.md), REPL restrictions are steering-only and do not sandbox Python privileges; use `tools` or OS/container isolation when strict read-only confinement is required.

### Operational expectations

- **Cold startup:** `initial_instructions` returns immediately while the local MATLAB engine (MVM) boots asynchronously in the background (~10–15 seconds on first semantic query). If your MCP client enforces a short per-tool timeout on the first semantic call, raise it (for example `MCP_TIMEOUT`).
- **Workspace index:** The first query or rename which needs the whole workspace parses every MATLAB file, which takes about 70 ms per file. The parsed code is kept in `.serena/cache/matlab/parse_results.cache`, so later sessions parse only files whose content or path changed. All files are parsed again after an update of MATLAB or of the language server. The file contains the source code of the project; it can be deleted at any time. The default server download does not support this yet, so it requires a newer server configured via `server_script` or `server_archive`.
- **Memory footprint & idle reclamation:** Each live Serena MATLAB session spawns an isolated local MATLAB backend (~2+ GiB RSS) so concurrent workspaces never share a MATLAB search path or class cache. To automatically reclaim RAM across multiple worktrees or repositories, set `ls_idle_shutdown_minutes` in global `~/.serena/serena_config.yml` (or per-project `.serena/project.yml`):

```yaml
ls_idle_shutdown_minutes: 10
```

Idle MATLAB sessions shut down cleanly after the configured timeout and restart transparently on the next semantic call. Keep concurrent active sessions bounded on developer laptops and use separate sessions for repositories that share `+package` names.

## Capabilities

All Phase 2 and Phase 3 semantic tools are enabled by default in both `tools` and `REPL` (`s.lsp.*`):

- **Authoritative symbol catalog (`find_symbol`, `get_symbols_overview`):** Supports `+package` and `@Class` dotted selectors (for example `pkg.Class.method` or `pkg.fn/localHelper`), source-revision SHA-256 verification, and explicit coverage diagnostics.
- **Navigation & type hierarchy (`find_declaration`, `find_referencing_symbols`, `find_implementations`, `find_type_hierarchy`, `find_outgoing_calls`):** Classifies reference roles (`declaration`, `identifier`, `import`, `metaclass`, `string_dispatch`, `run_script`), enforces MATLAB `Sealed` and `AllowedSubclasses`, infers `arguments (Output)` return types, and resolves verified external files, class metadata, and MATLAB built-ins (with `include_info=True` help enrichment).
- **Cross-file struct dataflow (`find_field_path_usages`, `get_struct_shape`):** Traces producers, readers, and `isfield` guards across functions, `arguments` Name-Value blocks, and persistent caches with snapshot-keyed caching and opt-in closed-world contract auditing (`audit_contract=True`, `include_dead_writes=True`).
- **Transactional refactoring (`rename_symbol`, `safe_delete_symbol`):** Plans edits against server-owned file-hash and directory-tree inventories, supports primary-function file moves and `@Class` folder renames, catches MATLAB shadowing conflicts before modifying disk, and fails closed if files change between planning and apply. Refuses to rename or delete a function, class or static method that an App Designer app (`.mlapp`) or a live script (`.mlx`) uses.
- **Diagnostics, formatting, and quick-fixes (`get_diagnostics_for_file`, `get_diagnostics_for_symbol`, `format_file`, `get_code_actions`, `apply_code_action`):** Authoritative pull diagnostics, canonical `formatCode.m` formatting preserving CRLF and UTF-8 BOM, and TOCTOU-checked MLINT `(CAN FIX)` quick-fixes with dry-run previews.
- **Process-isolated static test-impact selection (`find_impacted_tests`):** Classifies `matlab.unittest.TestCase` / `perftest` / `uitest` classes and `functiontests` suites and traces reverse callers/subtypes (including `from_git_diff=True`), returning a `matlab -batch "assertSuccess(runtests(...))"` command without executing user tests inside the LSP MVM.

For a MATLAB `functiontests` suite, the selected target is the file. The call chain identifies the function that led to it, including setup and teardown hooks. The result omits `test_symbol` for these file selections.

In a mixed-language project, Serena suggests a command only when it can run every selected runnable target.

## Fail-closed completeness

Pass `require_complete=True` on safety-critical queries across all seven coverage-aware tools:
`find_symbol`, `find_referencing_symbols`, `find_implementations`, `find_outgoing_calls`, `find_field_path_usages`, `get_struct_shape`, and `find_impacted_tests`.

```python
refs = s.lsp.find_referencing_symbols(
    name_path="computeGain",
    relative_path="src/+signal/computeGain.m",
    require_complete=True,
)
```

- `require_complete=True` validates the typed analysis result before formatting and raises `IncompleteCoverageError` on `partial` or `unsupported` coverage (and on depth or field truncation for struct queries).
- On `IncompleteCoverageError`, stop the dependent edit and re-run without `require_complete=True` only to inspect the limitation (`failed_files`, `skipped_files`, `unresolved_candidates`, or truncation diagnostics).
- Respect `rename_symbol` and `safe_delete_symbol` refusals rather than falling back to blind text replacements.
- `require_complete` defaults to `False` for backward compatibility and applies only to the requested scope (a file-scoped query cannot prove workspace completeness).

## Self-check capability qualification

To verify all Phase 2 and Phase 3 capabilities end-to-end against a self-contained synthetic workspace on your machine (no private repositories required), run from a Serena checkout using `uv run python` (or the Python executable inside the virtual environment where `serena` is installed):

```bash
uv run python scripts/qualify_matlab_capabilities.py \
  --server /path/to/MATLAB-language-server \
  --matlab "$MATLAB_PATH" \
  --output tmp/cap-qual
```

This exercises both `tools` and `REPL` interfaces against live MATLAB and writes a structured summary under `tmp/cap-qual`.
