# Adding New Language Support to Serena

This guide explains how to add support for a new programming language to Serena.

## Overview

Adding a new language involves:

1. **Language Server Implementation** - Creating a language-specific server class
2. **Language Registration** - Adding the language to enums and configurations  
3. **Test Repository** - Creating a minimal test project
4. **Test Suite** - Writing comprehensive tests
5. **Documentation** - Updating the user-facing language lists and the changelog

## Step 1: Language Server Implementation

### 1.1 Create Language Server Class

Create a new file in `src/solidlsp/language_servers/` (e.g., `new_language_server.py`).

#### Providing the Launch Command via a DependencyProvider

All language servers use the `DependencyProvider` pattern to handle 
  * runtime dependency installation/discovery
  * launch command creation (and, optionally, environment setup)

To implement a new language server using the DependencyProvider pattern:
  * Implement `_create_dependency_provider()` to return an inner `DependencyProvider` class instance.
    In simple cases, it can be instantiated with only two parameters: 
    ```python
    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
         return self.DependencyProvider(self._custom_settings, self._ls_resources_dir)
    ```
    The resource dir that is passed is the directory in which installed dependencies should be stored!

**Base Classes** (choose the most specific one that fits):

- **`LanguageServerDependencyProviderUvx`** - For language servers distributed as a PyPI package, run on demand
  via `uvx` / `uv x` (no installation step to implement)
  - Simply instantiate it with the package name, pinned default version, entrypoint (console script) and optional `extra_args`;
    the version can be overridden by the user via the configured `version_setting_key` custom setting
  - Reference implementation: `PyrightServer`

- **`LanguageServerDependencyProviderNpm`** - For language servers distributed as an npm package
  - Instantiate it with an `NpmInstallation` (directory, pinned packages, registry) and the name of the command which starts the server.
    Checking for Node.js and npm, installing and verifying the installation are handled by `NpmInstallation`.
  - Use `NpmInstallation` directly if the server is not started through a command in `node_modules/.bin`
  - Reference implementations: `JsonLanguageServer` (simple), `BashLanguageServer` (additional dependency and environment),
    `TsgoLanguageServer` (native executable)

- **`LanguageServerDependencyProviderRelease`** - For language servers which are published as prebuilt files,
  e.g. as the assets of a GitHub release
  - Declare the release as the class attribute `RELEASE` of the language server class: a `Release` defines the pinned version,
    the base URL, the installation directory and, for each supported platform, the `ReleaseAsset` with the path of the program.
  - Instantiate the provider with the release and, as applicable, the custom setting for the version, the launch arguments and
    the command which is preferred if it is in PATH.
  - Run `scripts/update_downloaded_dependency_hashes.py`, which finds the release by itself, and commit the resulting JSON changes.
    Repeat this after changing the pinned version.
  - When adding a release, omit `legacy_version`: it is reserved for versions which were once installed in a directory without version.
  - Reference implementations: `CueLanguageServer` (simple), `TaploServer` (system command), `ClangdLanguageServer` (own provider subclass),
    `PowerShellLanguageServer` (additional dependency)

- **`LanguageServerDependencyProviderSystemCommand`** - For language servers which Serena cannot install, i.e. which users install themselves
  - Declare the command as a class attribute of the language server class: a `SystemCommand` defines the names of the command,
    the installation hint and, as applicable, further places in which to look for it and the arguments for checking that it is usable.
  - Instantiate the provider with the command and, as applicable, the launch arguments and the prerequisites (further `SystemCommand`s).
  - Use `SystemCommand` directly if a tool is required by a language server which Serena installs (e.g. `PowerShellLanguageServer.PWSH`)
  - Reference implementations: `CrystalLanguageServer` (simple), `Gopls` (prerequisite), `JuliaLanguageServer` (own provider subclass)

- **`LanguageServerDependencyProviderBaseCommand`** - For the common case where the
  launch command is constructed from a *base command* (which the user can override via custom settings; handled generically)
  - Implement `_create_default_base_command()` to return the default base command (executable + args), downloading/installing
    dependencies beforehand if necessary
  - Implement `_create_launch_command_from_base_command(base_command)` to add any further arguments, producing the
    final launch command

- **`LanguageServerDependencyProviderSinglePath`** - Alternative to inheriting from `...BaseCommand` directly for the case
  of a single core dependency (e.g., an executable or JAR file); use when the single path is not used directly as a base command
  otherwise inherit from `...BaseCommand` directly
  - Implement `_get_or_install_core_dependency()` to return the path to the core dependency, downloading/installing it automatically if necessary
  - Implement `_create_launch_command(core_path)` to build the full command from the core path
  - Reference implementations: `BSLLanguageServer`, `NextflowLanguageServer`

- **`LanguageServerDependencyProvider`** - The root base class, for complex cases with multiple dependencies or custom setup
  - Implement `create_launch_command()` directly (note: no automatic support for user-level launch command overrides in this case)
  - Reference implementations: `EclipseJDTLS`, `CSharpLanguageServer`, `MatlabLanguageServer`

**Implementation Pointers:**
  - Override `create_launch_command_env` if the launch command needs environment variables to be set (defaults to `{}` in the base implementation)
  - When calling subprocesses, e.g. to install dependencies, do not use `subprocess.run` directly; instead, use the `subprocess_run` helper function from `solidlsp.util.subprocess_util`
  - **Do not use `assert` for runtime validations:** Python strips `assert` statements when run with `-O` (`python -O`). Environment checks (e.g. `node` or `npm` presence in `PATH`), directory/file verifications (e.g. SDK paths), and LSP capability handshake validations must use explicit `raise` statements (e.g., `SolidLSPException`, `FileNotFoundError`, or `RuntimeError`) rather than `assert` to avoid leaving the server half-initialized or failing silently.

You should look at at least one existing implementation of each base class to understand how they work.

#### Downloading Runtime Dependencies

If a dependency is published as one file per platform, declare a `Release` (see above), which can also be used for additional
dependencies such as ShellCheck in `BashLanguageServer`.

Otherwise, use `DownloadedDependency` (in `solidlsp.dependency_provider`), which bundles the URL, 
archive type, allowed hosts and checksum verification behind a single `download_to()` call:

```python
dep = DownloadedDependency(
    url=f"https://example.org/foo-{version}-{platform}.zip",
    archive_type="zip",              # optional FileUtils.ArchiveType for extraction
    allowed_hosts=FOO_ALLOWED_HOSTS, # optional list of allowed hosts 
)
dep.download_to(target_dir)
```

Checksums for downloads live in a URL-keyed database, `src/solidlsp/resources/downloaded_dependency_hashes.json`,
managed by `DownloadedDependencyHashDatabase`. 

Consequences for your implementation:

  * Build each dependency in a factory classmethod (`_create_dep_*`) that takes an
    optional version and falls back to the pinned `DEFAULT_*` constant. 
  * Add an `update_dep_hashes()` classmethod that constructs every dependency
    and updates the hashes:
    ```python
    @classmethod
    def update_dep_hashes(cls) -> None:
        deps = [cls._create_dep_foo(), cls_._create_dep_bar(), ...]
        with DownloadedDependencyHashDatabase.get_instance().update_context() as db:
            for dep in deps:
                db.update(dep)
    ```
    Hook a call to this method into `scripts/update_downloaded_dependency_hashes.py`, run that script,
    and commit the resulting JSON changes.
  * After bumping any pinned version, re-run the script. Add a NOTE comment next to
    the version constants saying so; a stale database means unverified downloads
    locally and a CI failure.
  * Pass `verified=False` only for dependencies whose hash cannot be pinned by design
    (e.g. a user-supplied version override).

Reference implementation: `EclipseJDTLS.DependencyProvider` 

Note that some older language servers still define hashes locally in constants and 
call `FileUtils.download_and_extract_archive_verified`directly. Do not apply this legacy approach.

### 1.2 LSP Initialization

The initialization parameters are created centrally by the `InitializeParamsBuilder` (see
`src/solidlsp/initialize_params.py`). This includes the common keys — `processId`, `rootPath`,
`rootUri`, `clientInfo`, `locale` and `workspaceFolders` — and the client capabilities, which
describe SolidLSP and are therefore the same for all servers by default.

Override `_create_base_initialize_params` only if the server requires more than this, and return
nothing but the deviations. `capabilities` are merged into the defaults at every level, with
your values taking precedence:

```python
@override
def _create_base_initialize_params(self) -> dict:
    return {
        # the server reports the progress of its indexing only to clients with this capability
        "capabilities": {"window": {"workDoneProgress": True}},
        "initializationOptions": {"index": True},
    }
```

* Do not repeat default capabilities, and do not copy the capabilities of an editor: claiming a feature
  which SolidLSP does not support (e.g. `snippetTextEdit`) causes the server to send unusable results.
* Declare `workspace.configuration` only if the server is to request its settings at runtime. Some servers ignore
  their initialization options in this case, so provide the settings as described below.
* If the server leaves features which it can register dynamically out of its initialize response, override
  `_create_initialize_params_builder` and construct `DefaultInitializeParamsBuilder` with
  `prefer_static_registration=True`.

`SolidLanguageServer._start_server` launches the server and performs the initialization handshake.
Do not override it unless the sequence itself is unsuitable; adapt the following instead (all optional):

* `_REQUIRED_SERVER_CAPABILITIES`: capabilities without which the server cannot be used (start-up fails if one is missing).
  `_EXPECTED_SERVER_CAPABILITIES`: capabilities whose absence is merely logged as a warning.
* `_prepare_launch`: register handlers for server-specific messages and reset readiness state.
  Log messages, progress, published diagnostics, capability registrations, requests to refresh or to apply edits
  and queries of the workspace folders and settings are already handled by default;
  register a handler for them only if the server requires special treatment.
* `_process_initialize_response`: further checks of the server's response (call `super()` first).
* `_complete_startup`: send settings and wait until the server is ready to answer requests, always with a timeout.

How to wait depends on the way in which the server indicates its readiness:

* The server reports its work, e.g. indexing, via `$/progress`: use `self._progress`, which tracks the work of every server.
  Call `expect_work()` before the event which causes the server to begin and `wait_until_idle(...)` thereafter;
  specify `start_grace` if the server may have nothing to do and `quiet_period` if it pauses between pieces of work.
  Most servers report progress only to clients which declare `window.workDoneProgress` (see above).
* The server sends a message of its own: set a `threading.Event` in the message's handler and wait with
  `_wait_for_signal`, which also returns if the server stops running.

```python
_REQUIRED_SERVER_CAPABILITIES = ("definitionProvider", "referencesProvider", "documentSymbolProvider")

# if the server reports its indexing via $/progress
@override
def _prepare_launch(self) -> None:
    self._progress.expect_work()

@override
def _complete_startup(self) -> None:
    self._progress.wait_until_idle(timeout=30, start_grace=5)

# if the server sends a message of its own
@override
def _prepare_launch(self) -> None:
    def handle_status(params: dict) -> None:
        if params.get("indexed"):
            self._indexing_complete.set()

    self._indexing_complete.clear()
    self.server.on_notification("new_language/status", handle_status)

@override
def _complete_startup(self) -> None:
    if not self._wait_for_signal(self._indexing_complete, timeout=30):
        log.warning("The server did not report that it has indexed the project; proceeding anyway")
```

If the server obtains settings other than via the initialization options, define them in `_create_workspace_configuration`:

```python
@override
def _create_workspace_configuration(self) -> WorkspaceConfiguration:
    return WorkspaceConfiguration({"newLanguage": {"lint": {"enabled": False}}})
```

* Requests for settings (`workspace/configuration`) are answered on this basis. A setting which is not defined is
  reported as such (`null`), whereupon servers apply their defaults; define a section as empty (`{}`) if the server
  cannot cope with this.
* If the server must be notified of its settings (`workspace/didChangeConfiguration`), call
  `self._send_workspace_configuration()` in `_complete_startup`.
* If the settings are the same as the initialization options, use `self._get_effective_initialization_options()`, which
  includes the options configured by the user.

Notes:
- The builder resolves `workspaceFolders` from the language server config (indexed
  folders + `ls_additional_workspace_folders`); don't build the folder list yourself.
- To send a folder list nested inside `initializationOptions` (some servers, e.g.
  `EclipseJDTLS`/`KotlinLanguageServer`, need this), set it explicitly there — only the
  *top-level* `workspaceFolders` is builder-managed.
- To suppress the top-level `workspaceFolders` entirely, override
  `_create_initialize_params_builder` and construct `DefaultInitializeParamsBuilder`
  with `set_workspace_folders=False`.

After the start-up, the language server must be fully operational.
For an example, see `EclipseJDTLS`.

### 1.3 Ignored Directories

Declare the names of directories which contain dependencies or build artifacts in `_IGNORED_DIRNAMES`.
Override `is_ignored_dirname` only if the names cannot be enumerated or depend on the project.

```python
_IGNORED_DIRNAMES = (
    "node_modules",
    "out",  # compiler output
)
```

## Step 2: Language Registration

### 2.1 Add to LanguageServerId Enum

In `src/solidlsp/ls_config.py`, add your language to the enum. Its definition comprises everything SolidLSP needs to know about it:

```python
class LanguageServerId(Enum):
    # Existing languages...
    NEW_LANGUAGE = _Definition(
        "new_language",  # key in configuration files
        "new_language_server:NewLanguageServer",  # <module>:<class>, relative to solidlsp.language_servers
        FilenameMatcher(".newlang", ".nl"),  # file extensions
    )
```

Set the flags `is_secondary`, `is_experimental`, `is_superset` and `is_programming_language` if they apply (see `_Definition`).
They determine whether the language server is enabled automatically and which one is preferred if several match.

## Step 3: Test Repository

### 3.1 Create Test Project

Create a minimal project in `test/resources/repos/new_language/test_repo/`:

```
test/resources/repos/new_language/test_repo/
├── main.newlang              # Main source file
├── lib/
│   └── helper.newlang       # Additional source for testing
├── project.toml             # Project configuration (if applicable)
└── .gitignore              # Ignore build artifacts
```

### 3.2 Example Source Files

Create meaningful source files that demonstrate:

- **Classes/Types** - For symbol testing
- **Functions/Methods** - For reference finding
- **Imports/Dependencies** - For cross-file operations
- **Nested Structures** - For hierarchical symbol testing

Example `main.newlang`:
```
import lib.helper

class Calculator {
    func add(a: Int, b: Int) -> Int {
        return a + b
    }
    
    func subtract(a: Int, b: Int) -> Int {
        return helper.subtract(a, b)  // Reference to imported function
    }
}

class Program {
    func main() {
        let calc = Calculator()
        let result = calc.add(5, 3)  // Reference to add method
        print(result)
    }
}
```

## Step 4: Test Suite

Testing the language server implementation is of crucial importance, and the tests will
form the main part of the review process. Make sure that the tests are up to the standard
of Serena to make the review go smoother.

General rules for tests:

1. Tests for symbols and references should always check that the expected symbol names and references were actually found.
   Just testing that a list came back or that the result is not None is insufficient.
2. Tests should never be skipped, the only exception is skipping based on some package being available or on an unsupported OS.
3. Tests should run in CI, check if there is a suitable GitHub action for installing the dependencies.

### 4.1 Basic Tests

Create `test/solidlsp/new_language/test_new_language_basic.py`.
Have a look at the structure of existing tests, for example, in `test/solidlsp/php/test_php_basic.py`
You should at least test:

1. Finding symbols
2. Finding within-file references
3. Finding cross-file references

Have a look at `test/solidlsp/php/test_php_basic.py` as an example for what should be tested.
Declare the new language marker under `[tool.pytest.ini_options].markers` in `pyproject.toml`.


## Step 5: Documentation

Update:

- **README.md** - Add language to the list of languages
- **docs/01-about/020_programming-languages.md** - Add language to the list and mention any special notes, compatibility or requirements (e.g. installations the user is required to do)
- **src/serena/resources/project.template.yml** - Refresh the commented language-server list: run `uv run python scripts/print_language_list.py` and paste its output over the existing list, stripping the trailing spaces the script pads each line with
- **CHANGELOG.md** - Document the new language support
