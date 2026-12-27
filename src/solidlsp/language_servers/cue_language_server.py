"""
Provides CUE-specific instantiation of the LanguageServer class, using the LSP mode of the
``cue`` CLI (``cue lsp``) from the official CUE distribution.
"""
# SPDX-License-Identifier: MIT

from __future__ import annotations

import logging
import os

from overrides import override

from solidlsp.language_servers.release import LanguageServerDependencyProviderRelease, Release, ReleaseAsset
from solidlsp.ls import LanguageServerDependencyProvider, SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig
from solidlsp.ls_utils import PlatformId
from solidlsp.settings import SolidLSPSettings

log = logging.getLogger(__name__)


class CueLanguageServer(SolidLanguageServer):
    """
    Provides a CUE-specific instantiation of the language server, driven by ``cue lsp`` from the
    official CUE CLI distribution.

    Recognised entries in ``ls_specific_settings["cue"]``:
        - ``ls_path``: Absolute path to a pre-installed ``cue`` binary. Bypasses Serena's
          auto-download mechanism; useful when the user already has ``cue`` on ``$PATH``
          (e.g. via ``brew install cue`` or ``go install``).
        - ``cue_version``: Override the pinned cue version downloaded by Serena
          (default: the bundled Serena version). The downloads of other versions are not
          verified, because their checksums are unknown.
    """

    RELEASE = Release(
        program_name="cue",
        default_version="v0.16.1",
        base_url="https://github.com/cue-lang/cue/releases/download/{version}",
        assets={
            PlatformId.LINUX_x64: ReleaseAsset("cue_{version}_linux_amd64.tar.gz", "cue"),
            PlatformId.LINUX_arm64: ReleaseAsset("cue_{version}_linux_arm64.tar.gz", "cue"),
            PlatformId.OSX_x64: ReleaseAsset("cue_{version}_darwin_amd64.tar.gz", "cue"),
            PlatformId.OSX_arm64: ReleaseAsset("cue_{version}_darwin_arm64.tar.gz", "cue"),
            PlatformId.WIN_x64: ReleaseAsset("cue_{version}_windows_amd64.zip", "cue.exe"),
            PlatformId.WIN_arm64: ReleaseAsset("cue_{version}_windows_arm64.zip", "cue.exe"),
        },
        install_dir_name="cue-{version}",
        installation_hint="See https://cuelang.org/docs/introduction/installation/ for more details.",
    )

    _REQUIRED_SERVER_CAPABILITIES = ("textDocumentSync", "definitionProvider", "documentSymbolProvider", "referencesProvider")

    # Directories worth pruning for CUE projects. cue.mod/gen/ contains generated Go->CUE
    # bindings that shouldn't be traversed for symbolic operations; cue.mod/pkg/ holds
    # fetched module dependencies (analogous to node_modules / vendor).
    _IGNORED_SUBPATHS = frozenset({"cue.mod/gen", "cue.mod/pkg"})

    @override
    def is_ignored_path(
        self,
        relative_path: str,
        ignore_unsupported_files: bool = True,
        dir_entry: os.DirEntry | None = None,
        check_path_for_ignored_dirnames: bool = True,
        root_path: str | None = None,
    ) -> bool:
        norm_rel = relative_path.replace("\\", "/").lstrip("./")
        norm_cmp = norm_rel.lower() if os.name == "nt" else norm_rel
        for subpath in self._IGNORED_SUBPATHS:
            if norm_cmp == subpath or norm_cmp.startswith(f"{subpath}/") or f"/{subpath}/" in norm_cmp or norm_cmp.endswith(f"/{subpath}"):
                return True
        return super().is_ignored_path(
            relative_path,
            ignore_unsupported_files=ignore_unsupported_files,
            dir_entry=dir_entry,
            check_path_for_ignored_dirnames=check_path_for_ignored_dirnames,
            root_path=root_path,
        )

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings):
        """Creates a CueLanguageServer instance.

        Not meant to be instantiated directly — use :meth:`SolidLanguageServer.create` instead.
        """
        super().__init__(
            config,
            repository_root_path,
            None,
            "cue",
            solidlsp_settings,
        )

    @override
    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return LanguageServerDependencyProviderRelease(
            self._custom_settings, self._ls_resources_dir, self.RELEASE, version_setting_key="cue_version", launch_args=("lsp",)
        )

    def _create_base_initialize_params(self) -> dict:
        """Returns the init params for ``cue lsp``."""
        result = {
            "capabilities": {
                "workspace": {
                    "applyEdit": True,
                    "workspaceEdit": {"documentChanges": True},
                    "symbol": {"symbolKind": {"valueSet": list(range(1, 27))}},
                    "workspaceFolders": True,
                    "configuration": True,
                },
                "textDocument": {
                    "synchronization": {"didSave": True, "dynamicRegistration": True},
                    "publishDiagnostics": {"relatedInformation": True, "tagSupport": {"valueSet": [1, 2]}},
                    "definition": {"linkSupport": True, "dynamicRegistration": True},
                    "references": {"dynamicRegistration": True},
                    "hover": {"contentFormat": ["markdown", "plaintext"], "dynamicRegistration": True},
                    "documentSymbol": {
                        "dynamicRegistration": True,
                        "hierarchicalDocumentSymbolSupport": True,
                        "symbolKind": {"valueSet": list(range(1, 27))},
                    },
                    "completion": {
                        "dynamicRegistration": True,
                        "completionItem": {"snippetSupport": False, "documentationFormat": ["markdown", "plaintext"]},
                    },
                },
                "general": {"positionEncodings": ["utf-16"]},
            },
            "initializationOptions": {},
            "trace": "off",
        }
        return result

    @override
    def _prepare_launch(self) -> None:
        def workspace_configuration_handler(params: dict) -> list[dict]:
            # cue lsp asks the client for its configuration shortly after initialization
            # and will not start servicing requests until it gets a reply. We return an
            # empty object per requested item — cue's defaults are fine for our use.
            items = params.get("items", []) if isinstance(params, dict) else []
            return [{} for _ in items]

        self.server.on_request("workspace/configuration", workspace_configuration_handler)
