"""
Provides Clojure specific instantiation of the LanguageServer class. Contains various configurations and settings specific to Clojure.
"""
# SPDX-License-Identifier: MIT

import logging
import os
import pathlib
import re
import shutil
import subprocess

from overrides import override

from solidlsp.language_servers.release import LanguageServerDependencyProviderRelease, Release, ReleaseAsset
from solidlsp.ls import LanguageServerDependencyProvider, SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig
from solidlsp.ls_utils import PlatformId
from solidlsp.lsp_protocol_handler.lsp_types import InitializeResult
from solidlsp.settings import SolidLSPSettings
from solidlsp.util.subprocess_util import subprocess_run

log = logging.getLogger(__name__)


def run_command(cmd: list, capture_output: bool = True) -> subprocess.CompletedProcess:
    return subprocess_run(
        cmd,
        capture_output=False,
        stdout=subprocess.PIPE if capture_output else None,
        stderr=subprocess.STDOUT if capture_output else None,
        text=True,
        check=True,
    )


def verify_clojure_cli() -> None:
    install_msg = "Please install the official Clojure CLI from:\n  https://clojure.org/guides/getting_started"
    if shutil.which("clojure") is None:
        raise FileNotFoundError("`clojure` not found.\n" + install_msg)

    help_proc = run_command(["clojure", "--help"])
    if "-Aaliases" not in help_proc.stdout:
        raise RuntimeError("Detected a Clojure executable, but it does not support '-Aaliases'.\n" + install_msg)

    spath_proc = run_command(["clojure", "-Spath"], capture_output=False)
    if spath_proc.returncode != 0:
        raise RuntimeError("`clojure -Spath` failed; please upgrade to Clojure CLI ≥ 1.10.")


class ClojureLSP(SolidLanguageServer):
    """
    Provides a clojure-lsp specific instantiation of the LanguageServer class.

    You can pass the following entries in ``ls_specific_settings["clojure"]``:
        - clojure_lsp_version: Override the pinned clojure-lsp version downloaded
          by Serena (default: the bundled Serena version).
        - source_paths: Explicit list of source paths (repo-root-relative) to
          inject into clojure-lsp's ``initializationOptions``. Skips both the
          ``.lsp/config.edn`` lookup and the project-tree scan.
        - config_edn_path: Path to a ``config.edn`` file whose ``:source-paths``
          entry should be parsed and injected. Skips the project-tree scan but
          is itself skipped if ``source_paths`` is also set.

    Source-path resolution order (first match wins):
        1. ``source_paths`` setting (explicit override)
        2. ``config_edn_path`` setting (explicit config file)
        3. ``<repo>/.lsp/config.edn`` exists → trust it (clojure-lsp reads it
           natively, so we inject nothing)
        4. Walk the repo for ``deps.edn`` / ``project.clj`` / ``shadow-cljs.edn``
           / ``bb.edn`` and synthesise a source-paths list from their declared
           ``:paths`` / ``:extra-paths`` / ``:source-paths``.
    """

    RELEASE = Release(
        program_name="clojure-lsp",
        default_version="2026.02.20-16.08.58",
        base_url="https://github.com/clojure-lsp/clojure-lsp/releases/download/{version}",
        assets={
            PlatformId.LINUX_x64: ReleaseAsset("clojure-lsp-native-linux-amd64.zip", "clojure-lsp"),
            PlatformId.LINUX_arm64: ReleaseAsset("clojure-lsp-native-linux-aarch64.zip", "clojure-lsp"),
            PlatformId.OSX_x64: ReleaseAsset("clojure-lsp-native-macos-amd64.zip", "clojure-lsp"),
            PlatformId.OSX_arm64: ReleaseAsset("clojure-lsp-native-macos-aarch64.zip", "clojure-lsp"),
            PlatformId.WIN_x64: ReleaseAsset("clojure-lsp-native-windows-amd64.zip", "clojure-lsp.exe"),
        },
        install_dir_name="clojure-lsp-{version}",
        legacy_version="2026.02.20-16.08.58",
        installation_hint="See https://clojure-lsp.io/installation/ for more details.",
    )

    _REQUIRED_SERVER_CAPABILITIES = ("completionProvider",)

    # Files that mark a directory as the root of a Clojure (sub-)project. Used both to detect
    # multi-module monorepos when synthesising clojure-lsp's `source-paths` and to walk the
    # tree extracting declared paths.
    _PROJECT_DESCRIPTOR_FILENAMES = ("deps.edn", "project.clj", "shadow-cljs.edn", "bb.edn")

    # Best-effort EDN extraction (full EDN parsing would be overkill for discovery hints):
    # matches `:paths […]`, `:extra-paths […]` and `:source-paths […]` followed by a vector of strings.
    _PATHS_VECTOR_RE = re.compile(r":(?:extra-paths|source-paths|paths)\s*\[([^\]]*)\]")
    _QUOTED_STRING_RE = re.compile(r'"([^"]+)"')

    # Clojure-specific directories worth pruning
    _IGNORED_DIRNAMES = (".clj-kondo", ".lsp", ".cpcache", "node_modules", "target", "out", "dist")

    @staticmethod
    def _parse_project_descriptor_paths(descriptor_path: str) -> list[str]:
        """Extracts source-path string entries from a Clojure project descriptor (best-effort).

        :param descriptor_path: absolute path to a `deps.edn`, `project.clj`, `shadow-cljs.edn` or `bb.edn`
        :return: the path strings declared under `:paths`, `:extra-paths` or `:source-paths` keys,
            in the order they appear; relative to the descriptor's own directory
        """
        try:
            text = pathlib.Path(descriptor_path).read_text(encoding="utf-8")
        except OSError as e:
            log.debug(f"Could not read project descriptor {descriptor_path}: {e}")
            return []

        declared: list[str] = []
        for vector_match in ClojureLSP._PATHS_VECTOR_RE.finditer(text):
            declared.extend(ClojureLSP._QUOTED_STRING_RE.findall(vector_match.group(1)))
        return declared

    def _collect_source_paths(self) -> list[str]:
        """Walks the repo to discover all declared Clojure source paths across modules.

        Workaround for a clojure-lsp limitation: it discovers source paths only from the
        descriptor at the workspace root and does not recurse for sub-module descriptors,
        even when additional ``workspaceFolders`` are advertised. For multi-module monorepos
        this means references in sibling modules are silently missed until the user happens
        to open one of their files. We pass the union of declared paths to clojure-lsp via
        ``initializationOptions["source-paths"]`` — equivalent to what users of such monorepos
        otherwise have to write manually in ``.lsp/config.edn``.

        :return: deduplicated, repo-root-relative, forward-slash-normalised source paths from
            every project descriptor found in the tree (pruning via :py:meth:`is_ignored_dirname`);
            falls back to ``["src"]`` if nothing is discovered, matching the clojure-lsp default
        """
        repository_absolute_path = self.repository_root_path
        discovered: list[str] = []
        for dirpath, dirnames, filenames in os.walk(repository_absolute_path):
            # prune ignored dirs at the parent level so we never descend into node_modules,
            # target, .git etc. — much cheaper than scandir-ing them and filtering after
            dirnames[:] = [d for d in dirnames if not self.is_ignored_dirname(d)]

            # for each descriptor at this level, resolve declared paths back to the repo root
            module_rel = os.path.relpath(dirpath, repository_absolute_path)
            for descriptor in self._PROJECT_DESCRIPTOR_FILENAMES:
                if descriptor in filenames:
                    for declared_path in self._parse_project_descriptor_paths(os.path.join(dirpath, descriptor)):
                        if module_rel == ".":
                            resolved = declared_path
                        else:
                            resolved = os.path.normpath(os.path.join(module_rel, declared_path))
                        discovered.append(resolved.replace(os.sep, "/"))

        return list(set(discovered)) or ["src"]

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings):
        """
        Creates a ClojureLSP instance. This class is not meant to be instantiated directly. Use LanguageServer.create() instead.
        """
        super().__init__(
            config,
            repository_root_path,
            None,
            "clojure",
            solidlsp_settings,
        )

    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return self.DependencyProvider(self._custom_settings, self._ls_resources_dir)

    class DependencyProvider(LanguageServerDependencyProviderRelease):
        def __init__(self, custom_settings: SolidLSPSettings.CustomLSSettings, ls_resources_dir: str) -> None:
            super().__init__(custom_settings, ls_resources_dir, ClojureLSP.RELEASE, version_setting_key="clojure_lsp_version")

        def _get_or_install_core_dependency(self) -> str:
            verify_clojure_cli()
            return super()._get_or_install_core_dependency()

    def _resolve_source_paths(self) -> list[str] | None:
        """Determines whether to inject ``source-paths`` into clojure-lsp's init options.

        :return: the list of repo-root-relative source paths to inject, or ``None`` to inject
            nothing (because clojure-lsp will read the project's own ``.lsp/config.edn`` natively).
            See the class docstring for the precedence order.
        """
        # explicit user override of source paths wins outright
        explicit_paths = self._custom_settings.get("source_paths")
        if explicit_paths:
            log.info(f"clojure-lsp source-paths from user setting 'source_paths': {explicit_paths}")
            return list(explicit_paths)

        # user-supplied config.edn path: parse and extract source paths from it
        explicit_config_edn = self._custom_settings.get("config_edn_path")
        if explicit_config_edn:
            parsed = self._parse_project_descriptor_paths(explicit_config_edn)
            log.info(f"clojure-lsp source-paths from user setting 'config_edn_path' ({explicit_config_edn}): {parsed}")
            return parsed or None

        # repo-local .lsp/config.edn: clojure-lsp will read it natively, so we leave it alone
        # to avoid clobbering hand-tuned configs in projects like penpot
        repo_config_edn = pathlib.Path(self.repository_root_path) / ".lsp" / "config.edn"
        if repo_config_edn.is_file():
            log.info(f"clojure-lsp will read project's own {repo_config_edn} (no source-paths injection)")
            return None

        # fall back to scanning for project descriptors; this is the workaround for clojure-lsp's
        # lack of recursion into sub-module deps.edn files in multi-module monorepos
        scanned = self._collect_source_paths()
        log.info(f"clojure-lsp source-paths scanned from project descriptors: {scanned}")
        return scanned

    def _create_base_initialize_params(self) -> dict:
        """Returns the init params for clojure-lsp."""
        source_paths = self._resolve_source_paths()

        initialization_options: dict = {"dependency-scheme": "jar", "text-document-sync-kind": "incremental"}
        if source_paths is not None:
            initialization_options["source-paths"] = source_paths

        result = {
            "capabilities": {
                "workspace": {
                    "applyEdit": True,
                    "workspaceEdit": {"documentChanges": True},
                    # Serena notifies language servers about files changed outside its own
                    # edit tools (git checkout, another editor, a build step) via
                    # workspace/didChangeWatchedFiles; see LanguageServerManager.poll_and_notify.
                    # Without declaring the capability, clojure-lsp is not told the client
                    # sends those notifications and may keep answering from its stale analysis.
                    "didChangeWatchedFiles": {"dynamicRegistration": True},
                    "symbol": {"symbolKind": {"valueSet": list(range(1, 27))}},
                    "workspaceFolders": True,
                },
                "textDocument": {
                    "synchronization": {"didSave": True},
                    "publishDiagnostics": {"relatedInformation": True, "tagSupport": {"valueSet": [1, 2]}},
                    "definition": {"linkSupport": True},
                    "references": {},
                    "hover": {"contentFormat": ["markdown", "plaintext"]},
                    "documentSymbol": {
                        "hierarchicalDocumentSymbolSupport": True,
                        "symbolKind": {"valueSet": list(range(1, 27))},  #
                    },
                },
                "general": {"positionEncodings": ["utf-16"]},
            },
            "initializationOptions": initialization_options,
            "trace": "off",
        }
        return result

    @override
    def _process_initialize_response(self, init_response: InitializeResult) -> None:
        super()._process_initialize_response(init_response)

        assert init_response["capabilities"]["textDocumentSync"]["change"] == 2  # type: ignore
        # Clojure-lsp completion provider capabilities are more flexible than other servers'
        completion_provider = init_response["capabilities"]["completionProvider"]
        assert completion_provider["resolveProvider"] is True
        assert "triggerCharacters" in completion_provider
