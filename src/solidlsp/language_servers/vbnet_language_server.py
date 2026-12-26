"""
VB.NET Language Server using Roslyn Language Server (GitHub: LaunchCG/roslyn-vbnet-languageserver)
"""

import logging
import platform
from pathlib import Path
from typing import Any, cast

from overrides import override

from solidlsp.dependency_provider import DownloadedDependency, DownloadedDependencyHashDatabase
from solidlsp.ls import LanguageServerDependencyProvider
from solidlsp.ls_config import LanguageServerConfig
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.settings import SolidLSPSettings

from .common import RuntimeDependency, RuntimeDependencyCollection
from .roslyn_language_server import RoslynLanguageServer

log = logging.getLogger(__name__)

_VBNET_VERSION = "v1.1.0"
_VBNET_BASE_URL = f"https://github.com/LaunchCG/roslyn-vbnet-languageserver/releases/download/{_VBNET_VERSION}"
# NOTE: after bumping _VBNET_VERSION, re-run scripts/update_downloaded_dependency_hashes.py
_VBNET_ALLOWED_HOSTS = ("github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com")

_RUNTIME_DEPENDENCIES = [
    RuntimeDependency(
        id="VBNetLanguageServer",
        description="Roslyn VB.NET Language Server for Windows (x64)",
        package_name="roslyn-vbnet-win-x64",
        package_version="1.1.0",
        url=f"{_VBNET_BASE_URL}/roslyn-vbnet-win-x64.zip",
        platform_id="win-x64",
        archive_type="zip",
        binary_name="Microsoft.CodeAnalysis.LanguageServer.dll",
        extract_path="LanguageServer",
    ),
    RuntimeDependency(
        id="VBNetLanguageServer",
        description="Roslyn VB.NET Language Server for Windows (ARM64)",
        package_name="roslyn-vbnet-win-arm64",
        package_version="1.1.0",
        url=f"{_VBNET_BASE_URL}/roslyn-vbnet-win-arm64.zip",
        platform_id="win-arm64",
        archive_type="zip",
        binary_name="Microsoft.CodeAnalysis.LanguageServer.dll",
        extract_path="LanguageServer",
    ),
    RuntimeDependency(
        id="VBNetLanguageServer",
        description="Roslyn VB.NET Language Server for macOS (x64)",
        package_name="roslyn-vbnet-osx-x64",
        package_version="1.1.0",
        url=f"{_VBNET_BASE_URL}/roslyn-vbnet-osx-x64.tar.gz",
        platform_id="osx-x64",
        archive_type="gztar",
        binary_name="Microsoft.CodeAnalysis.LanguageServer.dll",
        extract_path="LanguageServer",
    ),
    RuntimeDependency(
        id="VBNetLanguageServer",
        description="Roslyn VB.NET Language Server for macOS (ARM64)",
        package_name="roslyn-vbnet-osx-arm64",
        package_version="1.1.0",
        url=f"{_VBNET_BASE_URL}/roslyn-vbnet-osx-arm64.tar.gz",
        platform_id="osx-arm64",
        archive_type="gztar",
        binary_name="Microsoft.CodeAnalysis.LanguageServer.dll",
        extract_path="LanguageServer",
    ),
    RuntimeDependency(
        id="VBNetLanguageServer",
        description="Roslyn VB.NET Language Server for Linux (x64)",
        package_name="roslyn-vbnet-linux-x64",
        package_version="1.1.0",
        url=f"{_VBNET_BASE_URL}/roslyn-vbnet-linux-x64.tar.gz",
        platform_id="linux-x64",
        archive_type="gztar",
        binary_name="Microsoft.CodeAnalysis.LanguageServer.dll",
        extract_path="LanguageServer",
    ),
    RuntimeDependency(
        id="VBNetLanguageServer",
        description="Roslyn VB.NET Language Server for Linux (ARM64)",
        package_name="roslyn-vbnet-linux-arm64",
        package_version="1.1.0",
        url=f"{_VBNET_BASE_URL}/roslyn-vbnet-linux-arm64.tar.gz",
        platform_id="linux-arm64",
        archive_type="gztar",
        binary_name="Microsoft.CodeAnalysis.LanguageServer.dll",
        extract_path="LanguageServer",
    ),
]


class VBNetLanguageServer(RoslynLanguageServer):
    """
    Provides VB.NET specific instantiation of the LanguageServer class using a Roslyn-based
    language server downloaded from GitHub (LaunchCG/roslyn-vbnet-languageserver).

    You can pass a list of runtime dependency overrides in ls_specific_settings["vbnet"]["runtime_dependencies"].
    This is a list of dicts, each containing at least the "id" key, and optionally "platform_id" to uniquely
    identify the dependency to override.

    Example - Override VB.NET Language Server URL:
    ```
        {
            "id": "VBNetLanguageServer",
            "platform_id": "win-x64",
            "url": "https://example.com/custom-vbnet-server.zip"
        }
    ```

    See the `_RUNTIME_DEPENDENCIES` variable above for the available dependency ids and platform_ids.

    Note: .NET runtime (version 10+) is required and installed automatically via Microsoft's official install
    scripts. If you have a custom .NET installation, ensure 'dotnet' is available in PATH with version 10 or higher.
    """

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings):
        super().__init__(
            config,
            repository_root_path,
            solidlsp_settings,
            language_id="vbnet",
            language_name="VB.NET",
            project_file_suffixes=(".vbproj", ".csproj"),
        )

    @override
    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return self.DependencyProvider(self._custom_settings, self._ls_resources_dir)

    class DependencyProvider(RoslynLanguageServer.DependencyProvider):
        @classmethod
        def _create_dep_language_server(cls, runtime_dep: RuntimeDependency) -> DownloadedDependency:
            """
            :param runtime_dep: the language server runtime dependency (one of `_RUNTIME_DEPENDENCIES`, possibly overridden
                by the user). Only the stock release URLs have pinned hashes; user-overridden URLs cannot be verified by design.
            """
            if runtime_dep.url is None:
                raise SolidLSPException(f"No URL specified for package {runtime_dep.package_name} version {runtime_dep.package_version}")
            is_stock_url = runtime_dep.url.startswith(f"{_VBNET_BASE_URL}/")
            return DownloadedDependency(
                url=runtime_dep.url,
                archive_type=runtime_dep.archive_type or "zip",
                allowed_hosts=_VBNET_ALLOWED_HOSTS if is_stock_url else runtime_dep.allowed_hosts,
                verified=is_stock_url,
            )

        @classmethod
        def update_dep_hashes(cls) -> None:
            with DownloadedDependencyHashDatabase.get_instance().update_context() as db:
                for runtime_dep in _RUNTIME_DEPENDENCIES:
                    db.update(cls._create_dep_language_server(runtime_dep))

        @override
        def _get_or_install_language_server(self) -> Path:
            runtime_dependency_overrides = cast(list[dict[str, Any]], self._custom_settings.get("runtime_dependencies", []))

            runtime_dependencies = RuntimeDependencyCollection(
                _RUNTIME_DEPENDENCIES,
                overrides=runtime_dependency_overrides,
            )

            lang_server_dep = runtime_dependencies.get_single_dep_for_current_platform("VBNetLanguageServer")
            package_name = lang_server_dep.package_name
            package_version = lang_server_dep.package_version

            server_dir = Path(self._ls_resources_dir) / f"{package_name}.{package_version}"
            if lang_server_dep.binary_name is None:
                raise SolidLSPException(f"No binary name specified for package {package_name} version {package_version}")
            dll_dir = server_dir / lang_server_dep.extract_path if lang_server_dep.extract_path else server_dir
            server_dll = dll_dir / lang_server_dep.binary_name

            if server_dll.exists():
                log.info(f"Using cached VB.NET Language Server from {server_dll}")
                return server_dll

            log.info(f"Downloading {package_name} version {package_version} from GitHub...")
            self._create_dep_language_server(lang_server_dep).download_to(server_dir)

            if not server_dll.exists():
                raise SolidLSPException("VB.NET Language Server DLL not found after extraction")

            if platform.system().lower() != "windows":
                server_dll.chmod(0o755)

            log.info(f"Successfully installed VB.NET Language Server to {server_dll}")
            return server_dll
