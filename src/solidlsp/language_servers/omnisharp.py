"""
Provides C# specific instantiation of the LanguageServer class. Contains various configurations and settings specific to C#.
"""
# SPDX-License-Identifier: MIT

import json
import logging
import os
import threading
from collections.abc import Callable
from typing import Any

from overrides import override

from solidlsp.dependency_provider import LanguageServerDependencyProvider, LanguageServerDependencyProviderSinglePath
from solidlsp.ls import SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.ls_utils import DotnetVersion, FileUtils, PlatformId, PlatformUtils
from solidlsp.lsp_protocol_handler.lsp_types import InitializeResult
from solidlsp.settings import SolidLSPSettings
from solidlsp.util.file_scan import breadth_first_file_scan
from solidlsp.workspace_configuration import WorkspaceConfiguration

log = logging.getLogger(__name__)

OMNISHARP_ALLOWED_HOSTS = ("roslynomnisharp.blob.core.windows.net", "download.visualstudio.microsoft.com")
# Version pinning convention (see eclipse_jdtls.py for the full spec):
#   INITIAL_* — frozen forever; legacy unversioned install dir is reserved for it.
#   DEFAULT_* — bumped on upgrades; goes into a versioned subdir.
INITIAL_OMNISHARP_VERSION = "1.39.10"
INITIAL_RAZOR_OMNISHARP_VERSION = "7.0.0-preview.23363.1"
DEFAULT_OMNISHARP_VERSION = "1.39.10"
DEFAULT_RAZOR_OMNISHARP_VERSION = "7.0.0-preview.23363.1"


def find_least_depth_sln_file(root_dir: str, is_ignored_path: Callable[[str], bool] = lambda _: False) -> str | None:
    for filename in breadth_first_file_scan(root_dir, is_ignored_path=is_ignored_path):
        if filename.endswith(".sln"):
            return filename
    return None


class OmniSharp(SolidLanguageServer):
    """
    Provides C# specific instantiation of the LanguageServer class. Contains various configurations and settings specific to C#.

    You can pass the following entries in ``ls_specific_settings["csharp_omnisharp"]``:
        - omnisharp_version: Override the pinned OmniSharp version downloaded by Serena.
        - razor_omnisharp_version: Override the pinned Razor plugin version downloaded by Serena.
    """

    _IGNORED_DIRNAMES = ("bin", "obj")

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings):
        """
        Creates an OmniSharp instance. This class is not meant to be instantiated directly. Use LanguageServer.create() instead.
        """
        super().__init__(config, repository_root_path, "csharp", solidlsp_settings)

        self.definition_available = threading.Event()
        self.references_available = threading.Event()

    @override
    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return self.DependencyProvider(self._custom_settings, self._ls_resources_dir, self.repository_root_path)

    class DependencyProvider(LanguageServerDependencyProviderSinglePath):
        def __init__(self, custom_settings: SolidLSPSettings.CustomLSSettings, ls_resources_dir: str, repository_root_path: str):
            super().__init__(custom_settings, ls_resources_dir)
            self._repository_root_path = repository_root_path

        def _get_omnisharp_version(self) -> str:
            return self._custom_settings.get("omnisharp_version", DEFAULT_OMNISHARP_VERSION)

        def _get_razor_version(self) -> str:
            return self._custom_settings.get("razor_omnisharp_version", DEFAULT_RAZOR_OMNISHARP_VERSION)

        def _load_runtime_dependencies(self) -> dict[str, dict[str, Any]]:
            """
            :return: the downloads for the current platform, i.e. `OmniSharp` and `RazorOmnisharp`
            """
            platform_id = PlatformUtils.get_platform_id()
            dotnet_version = PlatformUtils.get_dotnet_version()

            with open(os.path.join(os.path.dirname(__file__), "omnisharp", "runtime_dependencies.json"), encoding="utf-8") as f:
                d = json.load(f)
                del d["_description"]
            omnisharp_version = self._get_omnisharp_version()
            razor_omnisharp_version = self._get_razor_version()
            for dependency in d["runtimeDependencies"]:
                if dependency["id"] == "OmniSharp":
                    dependency["url"] = dependency["url"].replace(DEFAULT_OMNISHARP_VERSION, omnisharp_version)
                    if "installPath" in dependency:
                        dependency["installPath"] = dependency["installPath"].replace(DEFAULT_OMNISHARP_VERSION, omnisharp_version)
                    if "installTestPath" in dependency:
                        dependency["installTestPath"] = dependency["installTestPath"].replace(DEFAULT_OMNISHARP_VERSION, omnisharp_version)
                    if omnisharp_version not in (INITIAL_OMNISHARP_VERSION, DEFAULT_OMNISHARP_VERSION):
                        dependency["integrity"] = None
                elif dependency["id"] == "RazorOmnisharp":
                    dependency["url"] = dependency["url"].replace(DEFAULT_RAZOR_OMNISHARP_VERSION, razor_omnisharp_version)
                    if razor_omnisharp_version not in (INITIAL_RAZOR_OMNISHARP_VERSION, DEFAULT_RAZOR_OMNISHARP_VERSION):
                        dependency["integrity"] = None

            assert platform_id in [
                PlatformId.LINUX_x64,
                PlatformId.WIN_x64,
            ], f"Only linux-x64 and win-x64 platform is supported at the moment but got {platform_id=}"
            assert dotnet_version in [
                DotnetVersion.V6,
                DotnetVersion.V7,
                DotnetVersion.V8,
                DotnetVersion.V9,
            ], f"Only dotnet version 6-9 are supported at the moment but got {dotnet_version=}"

            # TODO: Do away with this assumption
            # Currently, runtime binaries are not available for .Net 7 and .Net 8. Hence, we assume .Net 6 runtime binaries to be compatible with .Net 7, .Net 8
            if dotnet_version in [DotnetVersion.V7, DotnetVersion.V8, DotnetVersion.V9]:
                dotnet_version = DotnetVersion.V6

            runtime_dependencies = d["runtimeDependencies"]
            runtime_dependencies = [dependency for dependency in runtime_dependencies if dependency["platformId"] == platform_id.value]
            runtime_dependencies = [
                dependency
                for dependency in runtime_dependencies
                if "dotnet_version" not in dependency or dependency["dotnet_version"] == dotnet_version.value
            ]
            assert len(runtime_dependencies) == 2
            runtime_dependencies = {
                runtime_dependencies[0]["id"]: runtime_dependencies[0],
                runtime_dependencies[1]["id"]: runtime_dependencies[1],
            }

            assert "OmniSharp" in runtime_dependencies
            assert "RazorOmnisharp" in runtime_dependencies
            return runtime_dependencies

        def _get_or_install(self, dependency: dict[str, Any], dirname: str, relative_file_path: str) -> str:
            """
            :param dependency: the download, which is applied if the file does not exist yet
            :param dirname: the name of the directory for the downloaded files
            :param relative_file_path: the path of the required file within the directory
            :return: the full path of the required file
            """
            install_dir = os.path.join(self._ls_resources_dir, dirname)
            file_path = os.path.join(install_dir, relative_file_path)
            if not os.path.exists(file_path):
                os.makedirs(install_dir, exist_ok=True)
                FileUtils.download_and_extract_archive_verified(
                    dependency["url"],
                    install_dir,
                    "zip",
                    expected_sha256=dependency.get("integrity"),
                    allowed_hosts=OMNISHARP_ALLOWED_HOSTS,
                )
            assert os.path.exists(file_path)
            return file_path

        @override
        def _get_or_install_core_dependency(self) -> str:
            # legacy unversioned dir reserved for INITIAL; every other version goes into a versioned subdir
            version = self._get_omnisharp_version()
            dirname = "OmniSharp" if version == INITIAL_OMNISHARP_VERSION else f"OmniSharp-{version}"
            dependency = self._load_runtime_dependencies()["OmniSharp"]
            executable_path = self._get_or_install(dependency, dirname, dependency["binaryName"])
            os.chmod(executable_path, 0o755)
            return executable_path

        def _get_or_install_razor_plugin(self) -> str:
            """
            :return: the path of the plugin's DLL
            """
            version = self._get_razor_version()
            dirname = "RazorOmnisharp" if version == INITIAL_RAZOR_OMNISHARP_VERSION else f"RazorOmnisharp-{version}"
            dependency = self._load_runtime_dependencies()["RazorOmnisharp"]
            return self._get_or_install(dependency, dirname, dependency["dll_path"])

        @override
        def _create_launch_command(self, core_path: str) -> list[str]:
            sln_filename = find_least_depth_sln_file(self._repository_root_path)
            if sln_filename is None:
                log.error("No *.sln file found in repository")
                raise SolidLSPException("No SLN file found in repository")
            return [
                core_path,
                "-lsp",
                "--encoding",
                "ascii",
                "-z",
                "-s",
                sln_filename,
                "--hostPID",
                str(os.getpid()),
                "DotNet:enablePackageRestore=false",
                "--loglevel",
                "trace",
                "--plugin",
                self._get_or_install_razor_plugin(),
                "FileOptions:SystemExcludeSearchPatterns:0=**/.git",
                "FileOptions:SystemExcludeSearchPatterns:1=**/.svn",
                "FileOptions:SystemExcludeSearchPatterns:2=**/.hg",
                "FileOptions:SystemExcludeSearchPatterns:3=**/CVS",
                "FileOptions:SystemExcludeSearchPatterns:4=**/.DS_Store",
                "FileOptions:SystemExcludeSearchPatterns:5=**/Thumbs.db",
                "RoslynExtensionsOptions:EnableAnalyzersSupport=true",
                "FormattingOptions:EnableEditorConfigSupport=true",
                "RoslynExtensionsOptions:EnableImportCompletion=true",
                "Sdk:IncludePrereleases=true",
                "RoslynExtensionsOptions:AnalyzeOpenDocumentsOnly=true",
                "formattingOptions:useTabs=false",
                "formattingOptions:tabSize=4",
                "formattingOptions:indentationSize=4",
            ]

    def _create_base_initialize_params(self) -> dict:
        """
        Returns the initialize params for the Omnisharp Language Server.
        """
        with open(os.path.join(os.path.dirname(__file__), "omnisharp", "initialize_params.json"), encoding="utf-8") as f:
            return json.load(f)

    @staticmethod
    def _load_options() -> dict[str, Any]:
        """
        :return: the options of OmniSharp, structured as in `omnisharp.json`
        """
        with open(os.path.join(os.path.dirname(__file__), "omnisharp", "workspace_did_change_configuration.json"), encoding="utf-8") as f:
            return json.load(f)

    @override
    def _create_workspace_configuration(self) -> WorkspaceConfiguration:
        # the server requests the sections `csharp` and `omnisharp`, which it treats alike
        return WorkspaceConfiguration({"csharp": self._load_options()})

    @override
    def _prepare_launch(self) -> None:
        def register_capability_handler(params: dict) -> None:
            assert "registrations" in params
            for registration in params["registrations"]:
                if registration["method"] == "textDocument/definition":
                    self.definition_available.set()
                if registration["method"] == "textDocument/references":
                    self.references_available.set()

        self.server.on_request("client/registerCapability", register_capability_handler)

    @override
    def _process_initialize_response(self, init_response: InitializeResult) -> None:
        super()._process_initialize_response(init_response)

        capabilities = init_response["capabilities"]
        if capabilities.get("definitionProvider"):
            self.definition_available.set()
        if capabilities.get("referencesProvider"):
            self.references_available.set()

    @override
    def _complete_startup(self) -> None:
        self.server.notify.workspace_did_change_configuration({"settings": self._load_options()})

        missing_capabilities = [
            name
            for event, name in ((self.definition_available, "definition"), (self.references_available, "references"))
            if not event.is_set()
        ]
        if missing_capabilities:
            log.warning("OmniSharp did not advertise capabilities during initialization: %s", ", ".join(missing_capabilities))
