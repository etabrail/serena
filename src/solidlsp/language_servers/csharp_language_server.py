"""
CSharp Language Server using Roslyn Language Server (Official Roslyn-based LSP server from NuGet.org)
"""
# SPDX-License-Identifier: MIT

import logging
import platform
import shutil
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

from overrides import override

from solidlsp.ls import LanguageServerDependencyProvider
from solidlsp.ls_config import LanguageServerConfig
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.ls_utils import FileUtils
from solidlsp.settings import SolidLSPSettings

from .common import RuntimeDependency, RuntimeDependencyCollection
from .roslyn_language_server import RoslynLanguageServer

log = logging.getLogger(__name__)

NUGET_ALLOWED_HOSTS = ("www.nuget.org", "nuget.org", "globalcdn.nuget.org")
DEFAULT_CSHARP_LANGUAGE_SERVER_VERSION = "5.5.0-2.26078.4"
WINDOWS_MAX_PATH = 260
ROSLYN_LONGEST_KNOWN_PACKAGE_MEMBER = "Microsoft.CodeAnalysis.ExternalAccess.CompilerDeveloperSDK.dll"

_RUNTIME_DEPENDENCIES = [
    RuntimeDependency(
        id="CSharpLanguageServer",
        description="Roslyn Language Server for Windows (x64)",
        package_name="roslyn-language-server.win-x64",
        package_version=DEFAULT_CSHARP_LANGUAGE_SERVER_VERSION,
        url=f"https://www.nuget.org/api/v2/package/roslyn-language-server.win-x64/{DEFAULT_CSHARP_LANGUAGE_SERVER_VERSION}",
        platform_id="win-x64",
        archive_type="nupkg",
        binary_name="Microsoft.CodeAnalysis.LanguageServer.dll",
        extract_path="tools/net10.0/win-x64",
        sha256="7f3d4119e75305399e6faa81a68240b33c48b94ad523a904594abd00db95572a",
        allowed_hosts=NUGET_ALLOWED_HOSTS,
    ),
    RuntimeDependency(
        id="CSharpLanguageServer",
        description="Roslyn Language Server for Windows (ARM64)",
        package_name="roslyn-language-server.win-arm64",
        package_version=DEFAULT_CSHARP_LANGUAGE_SERVER_VERSION,
        url=f"https://www.nuget.org/api/v2/package/roslyn-language-server.win-arm64/{DEFAULT_CSHARP_LANGUAGE_SERVER_VERSION}",
        platform_id="win-arm64",
        archive_type="nupkg",
        binary_name="Microsoft.CodeAnalysis.LanguageServer.dll",
        extract_path="tools/net10.0/win-arm64",
        sha256="0fe3381c4340a7494a5242c3d0c8be1af6ef0802de8b458f947cebca76fd26bc",
        allowed_hosts=NUGET_ALLOWED_HOSTS,
    ),
    RuntimeDependency(
        id="CSharpLanguageServer",
        description="Roslyn Language Server for macOS (x64)",
        package_name="roslyn-language-server.osx-x64",
        package_version=DEFAULT_CSHARP_LANGUAGE_SERVER_VERSION,
        url=f"https://www.nuget.org/api/v2/package/roslyn-language-server.osx-x64/{DEFAULT_CSHARP_LANGUAGE_SERVER_VERSION}",
        platform_id="osx-x64",
        archive_type="nupkg",
        binary_name="Microsoft.CodeAnalysis.LanguageServer.dll",
        extract_path="tools/net10.0/osx-x64",
        sha256="c8de61a88c65150e12f561a2659f70b59d27a7465865136a1de950d2ef826c6d",
        allowed_hosts=NUGET_ALLOWED_HOSTS,
    ),
    RuntimeDependency(
        id="CSharpLanguageServer",
        description="Roslyn Language Server for macOS (ARM64)",
        package_name="roslyn-language-server.osx-arm64",
        package_version=DEFAULT_CSHARP_LANGUAGE_SERVER_VERSION,
        url=f"https://www.nuget.org/api/v2/package/roslyn-language-server.osx-arm64/{DEFAULT_CSHARP_LANGUAGE_SERVER_VERSION}",
        platform_id="osx-arm64",
        archive_type="nupkg",
        binary_name="Microsoft.CodeAnalysis.LanguageServer.dll",
        extract_path="tools/net10.0/osx-arm64",
        sha256="995207c14e01dafa71e84080a7eb1f045a697b0c3bb468077bb3809b69bdf456",
        allowed_hosts=NUGET_ALLOWED_HOSTS,
    ),
    RuntimeDependency(
        id="CSharpLanguageServer",
        description="Roslyn Language Server for Linux (x64)",
        package_name="roslyn-language-server.linux-x64",
        package_version=DEFAULT_CSHARP_LANGUAGE_SERVER_VERSION,
        url=f"https://www.nuget.org/api/v2/package/roslyn-language-server.linux-x64/{DEFAULT_CSHARP_LANGUAGE_SERVER_VERSION}",
        platform_id="linux-x64",
        archive_type="nupkg",
        binary_name="Microsoft.CodeAnalysis.LanguageServer.dll",
        extract_path="tools/net10.0/linux-x64",
        sha256="1aad25de456d637a1eee993ca0d569a1b78d711744ccb36410a3a20250a48aa6",
        allowed_hosts=NUGET_ALLOWED_HOSTS,
    ),
    RuntimeDependency(
        id="CSharpLanguageServer",
        description="Roslyn Language Server for Linux (ARM64)",
        package_name="roslyn-language-server.linux-arm64",
        package_version=DEFAULT_CSHARP_LANGUAGE_SERVER_VERSION,
        url=f"https://www.nuget.org/api/v2/package/roslyn-language-server.linux-arm64/{DEFAULT_CSHARP_LANGUAGE_SERVER_VERSION}",
        platform_id="linux-arm64",
        archive_type="nupkg",
        binary_name="Microsoft.CodeAnalysis.LanguageServer.dll",
        extract_path="tools/net10.0/linux-arm64",
        sha256="a7dd49bbc0e25d0e2968ae31ec5f3c774373866db51f3500fcea0ac320e2bbc1",
        allowed_hosts=NUGET_ALLOWED_HOSTS,
    ),
]


def _runtime_dependencies_for_version(version: str) -> list[RuntimeDependency]:
    """Return the Roslyn LS runtime dependencies for the configured version."""
    default_version = version == DEFAULT_CSHARP_LANGUAGE_SERVER_VERSION
    result: list[RuntimeDependency] = []
    for dependency in _RUNTIME_DEPENDENCIES:
        assert dependency.package_version is not None
        assert dependency.url is not None
        result.append(
            replace(
                dependency,
                package_version=version,
                url=dependency.url.replace(dependency.package_version, version),
                sha256=dependency.sha256 if default_version else None,
            )
        )
    return result


class CSharpLanguageServer(RoslynLanguageServer):
    """
    Provides C# specific instantiation of the LanguageServer class using the official Roslyn-based
    language server from NuGet.org.

    You can pass a list of runtime dependency overrides in ls_specific_settings["csharp"]["runtime_dependencies"].
    This is a list of dicts, each containing at least the "id" key, and optionally "platform_id" to uniquely
    identify the dependency to override.

    You can also set `csharp_language_server_version` in ``ls_specific_settings["csharp"]`` to override
    the pinned Roslyn Language Server package version Serena downloads by default.

    Example - Override Roslyn Language Server URL:
    ```
        {
            "id": "CSharpLanguageServer",
            "platform_id": "win-x64",
            "url": "https://example.com/custom-roslyn-server.nupkg"
        }
    ```

    See the `_RUNTIME_DEPENDENCIES` variable above for the available dependency ids and platform_ids.

    Note: .NET runtime (version 10+) is required and installed automatically via Microsoft's official install
    scripts. If you have a custom .NET installation, ensure 'dotnet' is available in PATH with version 10 or higher.
    """

    @classmethod
    def supports_implementation_request(cls) -> bool:
        return True

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings):
        """
        Creates a CSharpLanguageServer instance. This class is not meant to be instantiated directly.
        Use LanguageServer.create() instead.
        """
        super().__init__(
            config,
            repository_root_path,
            solidlsp_settings,
            language_id="csharp",
            language_name="C#",
            project_file_suffixes=(".csproj",),
        )

    @override
    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return self.DependencyProvider(self._custom_settings, self._ls_resources_dir)

    class DependencyProvider(RoslynLanguageServer.DependencyProvider):
        @override
        def _get_or_install_language_server(self) -> Path:
            runtime_dependency_overrides = cast(list[dict[str, Any]], self._custom_settings.get("runtime_dependencies", []))

            # Filter out deprecated DotNetRuntime overrides and warn users
            filtered_overrides = []
            for dep_override in runtime_dependency_overrides:
                if dep_override.get("id") == "DotNetRuntime":
                    log.warning(
                        "The 'DotNetRuntime' runtime_dependencies override is no longer supported. "
                        ".NET is now installed automatically via Microsoft's official install scripts. "
                        "Please remove this override from your configuration."
                    )
                else:
                    filtered_overrides.append(dep_override)

            log.debug("Resolving runtime dependencies")
            csharp_language_server_version = self._custom_settings.get(
                "csharp_language_server_version", DEFAULT_CSHARP_LANGUAGE_SERVER_VERSION
            )

            runtime_dependencies = RuntimeDependencyCollection(
                _runtime_dependencies_for_version(csharp_language_server_version),
                overrides=filtered_overrides,
            )

            log.debug(
                f"Available runtime dependencies: {runtime_dependencies.get_dependencies_for_current_platform}",
            )

            # Find the dependencies for our platform
            lang_server_dep = runtime_dependencies.get_single_dep_for_current_platform("CSharpLanguageServer")
            package_name = lang_server_dep.package_name
            package_version = lang_server_dep.package_version

            server_dir = Path(self._ls_resources_dir) / f"{package_name}.{package_version}"
            assert lang_server_dep.binary_name is not None
            server_dll = server_dir / lang_server_dep.binary_name

            if server_dll.exists():
                log.info(f"Using cached Roslyn Language Server from {server_dll}")
                return server_dll

            # Download and install the language server
            log.info(f"Downloading {package_name} version {package_version} from NuGet.org...")
            package_path, temp_extract_root = self._download_nuget_package(lang_server_dep)
            try:
                # Extract and install
                self._extract_language_server(lang_server_dep, package_path, server_dir)
            finally:
                if temp_extract_root is not None:
                    shutil.rmtree(temp_extract_root, ignore_errors=True)

            if not server_dll.exists():
                raise SolidLSPException("Roslyn Language Server DLL not found after extraction")

            # Make executable on Unix systems
            if platform.system().lower() != "windows":
                server_dll.chmod(0o755)

            log.info(f"Successfully installed Roslyn Language Server to {server_dll}")
            return server_dll

        @staticmethod
        def _extract_language_server(lang_server_dep: RuntimeDependency, package_path: Path, server_dir: Path) -> None:
            """Extract language server files from downloaded package."""
            extract_path = lang_server_dep.extract_path or "lib/net9.0"
            source_dir = package_path / extract_path

            if not source_dir.exists():
                # Try alternative locations
                for possible_dir in [
                    package_path / "tools" / "net9.0" / "any",
                    package_path / "lib" / "net9.0",
                    package_path / "contentFiles" / "any" / "net9.0",
                ]:
                    if possible_dir.exists():
                        source_dir = possible_dir
                        break
                else:
                    raise SolidLSPException(f"Could not find language server files in package. Searched in {package_path}")

            # Copy files to cache directory
            server_dir.mkdir(parents=True, exist_ok=True)
            shutil.copytree(source_dir, server_dir, dirs_exist_ok=True)

        def _download_nuget_package(self, dependency: RuntimeDependency) -> tuple[Path, Path | None]:
            """
            Download a NuGet package from NuGet.org and extract it.
            Returns ``(package_extract_dir, temp_root_to_cleanup)``.
            """
            package_name = dependency.package_name
            package_version = dependency.package_version
            url = dependency.url

            if url is None:
                raise SolidLSPException(f"No URL specified for package {package_name} version {package_version}")

            package_extract_dir = Path(self._ls_resources_dir) / "temp_downloads" / f"{package_name}.{package_version}"
            projected_path = package_extract_dir / (dependency.extract_path or "") / ROSLYN_LONGEST_KNOWN_PACKAGE_MEMBER
            temp_extract_root: Path | None = None
            if platform.system() == "Windows" and len(str(projected_path)) >= WINDOWS_MAX_PATH:
                log.warning("Using a short temporary directory for Roslyn package extraction because the configured cache path is too deep")
                temp_extract_root = Path(tempfile.mkdtemp(prefix="serena-roslyn-"))
                package_extract_dir = temp_extract_root / package_extract_dir.name
            package_extract_dir.parent.mkdir(parents=True, exist_ok=True)

            try:
                log.debug(f"Downloading package from: {url}")
                FileUtils.download_and_extract_archive_verified(
                    url,
                    str(package_extract_dir),
                    "zip",
                    expected_sha256=dependency.sha256,
                    allowed_hosts=dependency.allowed_hosts,
                )

                log.info(f"Successfully downloaded and extracted {package_name} version {package_version} from NuGet.org")
                return package_extract_dir, temp_extract_root

            except Exception as e:
                if temp_extract_root is not None:
                    shutil.rmtree(temp_extract_root, ignore_errors=True)
                raise SolidLSPException(f"Failed to download package {package_name} version {package_version} from NuGet.org: {e}") from e
