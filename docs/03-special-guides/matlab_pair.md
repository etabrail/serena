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
$name = 'r1-v54'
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
Review the test summary for skips. Inspect `paired.json` and `live.json`.
The release probe uses the tracked files as they exist on disk.
It creates two temporary projects with separate Serena homes.
It checks compiler navigation, answer budgets and the exact edit sets.
It runs 57 tests in each copy and checks the golden fixture.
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
The probe copies tracked MATLAB sources, JSON, project settings, memories and README.
Check the project's vendor exclusions before interpreting workspace counts.

## Roll back

Run `python "$store\launch.py" rollback` to select the previous verified pair.
Restart both clients. Repeat the smoke command with a fresh output directory.
Compare the reported paths with the previous profile. On the first deployment
there is no previous verified pair. Stop using the pilot if its smoke test fails.
The pilot leaves the global Serena configuration unchanged.
