"""
Provides Groovy specific instantiation of the LanguageServer class. Contains various configurations and settings specific to Groovy.
"""
# SPDX-License-Identifier: MIT

import logging
import os
import shlex

from overrides import override

from solidlsp.dependency_provider import LanguageServerDependencyProvider, LanguageServerDependencyProviderSinglePath
from solidlsp.ls import SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.ls_utils import FileUtils, PlatformUtils
from solidlsp.settings import SolidLSPSettings

log = logging.getLogger(__name__)

VSCODE_JAVA_ALLOWED_HOSTS = ("github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com")

# Version pinning convention (see eclipse_jdtls.py for the full spec):
#   INITIAL_* — frozen forever; legacy unversioned install dir is reserved for it.
#   DEFAULT_* — bumped on upgrades; goes into a versioned subdir.
INITIAL_VSCODE_JAVA_VERSION = "1.42.0-561"
INITIAL_VSCODE_JAVA_SHA256_BY_PLATFORM = {
    "win-x64": "ef195b45bd260976ad2e84618f4044b5d7248deed41d647573f0ee22c4233df3",
    "linux-x64": "7660b7b527be6fda46a917966b34d828e7416d5cc84287b29b88e7b99c1737f9",
    "linux-arm64": "e15bc9b2a665d3453203402621b5441062aa41b0ec2d140661f439326fd248c1",
    "osx-x64": "03ae1db1a22c15561a620f1b722d6797d35d4faaa7c4666dbe6ca2715089852f",
    "osx-arm64": "bc00c2699d4b8d478eb9a1621db9d6d3a12ea0dcc247a9cd8040e8ac19c03933",
}
DEFAULT_VSCODE_JAVA_VERSION = "1.42.0-561"
DEFAULT_VSCODE_JAVA_SHA256_BY_PLATFORM = {
    "win-x64": "ef195b45bd260976ad2e84618f4044b5d7248deed41d647573f0ee22c4233df3",
    "linux-x64": "7660b7b527be6fda46a917966b34d828e7416d5cc84287b29b88e7b99c1737f9",
    "linux-arm64": "e15bc9b2a665d3453203402621b5441062aa41b0ec2d140661f439326fd248c1",
    "osx-x64": "03ae1db1a22c15561a620f1b722d6797d35d4faaa7c4666dbe6ca2715089852f",
    "osx-arm64": "bc00c2699d4b8d478eb9a1621db9d6d3a12ea0dcc247a9cd8040e8ac19c03933",
}


def _vscode_java_sha(version: str, platform_key: str) -> str | None:
    if version == INITIAL_VSCODE_JAVA_VERSION:
        return INITIAL_VSCODE_JAVA_SHA256_BY_PLATFORM[platform_key]
    if version == DEFAULT_VSCODE_JAVA_VERSION:
        return DEFAULT_VSCODE_JAVA_SHA256_BY_PLATFORM[platform_key]
    return None


_BUNDLED_JRE_BY_PLATFORM = {
    "win-x64": ("win32-x64", "21.0.7-win32-x86_64"),
    "linux-x64": ("linux-x64", "21.0.7-linux-x86_64"),
    "linux-arm64": ("linux-arm64", "21.0.7-linux-aarch64"),
    "osx-x64": ("darwin-x64", "21.0.7-macosx-x86_64"),
    "osx-arm64": ("darwin-arm64", "21.0.7-macosx-aarch64"),
}
"""maps each supported platform to its name in the vscode-java release and to the directory of the JRE therein"""


class GroovyLanguageServer(SolidLanguageServer):
    """
    Provides Groovy specific instantiation of the LanguageServer class.
    Contains various configurations and settings specific to Groovy.

    You can pass the following entries in ``ls_specific_settings["groovy"]``:
        - ls_jar_path: Path to the Groovy Language Server JAR.
        - ls_java_home_path: Optional Java home to use instead of Serena's managed JRE.
        - ls_jar_options: Additional JVM/JAR options passed to the Groovy LS.
        - vscode_java_version: Override the pinned vscode-java runtime bundle version
          downloaded by Serena when it manages Java itself (default: the bundled Serena version).
    """

    _REQUIRED_SERVER_CAPABILITIES = (
        "textDocumentSync",
        "hoverProvider",
        "completionProvider",
        "signatureHelpProvider",
        "definitionProvider",
        "referencesProvider",
        "documentSymbolProvider",
        "workspaceSymbolProvider",
    )

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings):
        """
        Creates a Groovy Language Server instance. This class is not meant to be instantiated directly. Use LanguageServer.create() instead.
        """
        super().__init__(config, repository_root_path, "groovy", solidlsp_settings)

    @override
    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return self.DependencyProvider(self._custom_settings, self._ls_resources_dir)

    class DependencyProvider(LanguageServerDependencyProviderSinglePath):
        def __init__(self, custom_settings: SolidLSPSettings.CustomLSSettings, ls_resources_dir: str):
            super().__init__(custom_settings, ls_resources_dir)
            self._java_home_path: str | None = None
            """the home directory of the Java installation with which the language server is launched (if already determined)"""

        @override
        def _get_or_install_core_dependency(self) -> str:
            ls_jar_path = self._custom_settings.get("ls_jar_path")
            if not ls_jar_path or not os.path.exists(ls_jar_path):
                raise SolidLSPException(
                    "Groovy Language Server JAR not found. To use Groovy language support:\n"
                    "Set 'ls_jar_path' in groovy settings in serena_config.yml:\n"
                    "   ls_specific_settings:\n"
                    "     groovy:\n"
                    "       ls_jar_path: '/path/to/groovy-language-server.jar'\n"
                    "   Ensure the JAR file is available at the configured path\n"
                )
            log.info(f"Using Groovy LS JAR from configuration: {ls_jar_path}")
            return ls_jar_path

        @override
        def _create_launch_command(self, core_path: str) -> list[str]:
            # determine Java installation
            java_home_path = self._custom_settings.get("ls_java_home_path")
            if java_home_path:
                log.info(f"Using custom Java home path from configuration: {java_home_path}")
            else:
                java_home_path = self._get_or_install_bundled_java()
            java_path = self._get_java_path(java_home_path)
            if not os.path.exists(java_path):
                raise SolidLSPException(f"Java executable not found at {java_path}")
            self._java_home_path = java_home_path

            # construct command
            jar_options = shlex.split(self._custom_settings.get("ls_jar_options", ""))
            log.info(f"Using Groovy Language Server with jar options: {jar_options}")
            return [java_path, "-jar", core_path, *jar_options]

        @override
        def create_launch_command_env(self) -> dict[str, str]:
            return {"JAVA_HOME": self._java_home_path} if self._java_home_path is not None else {}

        @staticmethod
        def _get_java_path(java_home_path: str) -> str:
            is_windows = PlatformUtils.get_platform_id().value.startswith("win-")
            return os.path.join(java_home_path, "bin", "java.exe" if is_windows else "java")

        def _get_or_install_bundled_java(self) -> str:
            """
            :return: the home directory of the JRE which is bundled with vscode-java, which is downloaded if necessary
            """
            # determine asset
            platform_key = PlatformUtils.get_platform_id().value
            if platform_key not in _BUNDLED_JRE_BY_PLATFORM:
                raise SolidLSPException(
                    f"There is no bundled Java for platform {platform_key}. Please set 'ls_java_home_path' in the groovy settings."
                )
            asset_platform, jre_dirname = _BUNDLED_JRE_BY_PLATFORM[platform_key]
            version = self._custom_settings.get("vscode_java_version", DEFAULT_VSCODE_JAVA_VERSION)

            # download and extract if necessary (legacy unversioned "java" dir reserved for INITIAL)
            java_dirname = "java" if version == INITIAL_VSCODE_JAVA_VERSION else f"java-{version}"
            java_dir = os.path.join(self._ls_resources_dir, "groovy_language_server", java_dirname)
            java_home_path = os.path.join(java_dir, "extension", "jre", jre_dirname)
            java_path = self._get_java_path(java_home_path)
            if not os.path.exists(java_path):
                log.info(f"Downloading Java for {platform_key}...")
                os.makedirs(java_dir, exist_ok=True)
                tag = f"v{version.rsplit('-', 1)[0]}"
                FileUtils.download_and_extract_archive_verified(
                    f"https://github.com/redhat-developer/vscode-java/releases/download/{tag}/java-{asset_platform}-{version}.vsix",
                    java_dir,
                    "zip",
                    expected_sha256=_vscode_java_sha(version, platform_key),
                    allowed_hosts=VSCODE_JAVA_ALLOWED_HOSTS,
                )
                if not platform_key.startswith("win-"):
                    os.chmod(java_path, 0o755)

            return java_home_path

    def _create_base_initialize_params(self) -> dict:
        """
        Returns the initialize params for the Groovy Language Server.
        """
        return {
            "initializationOptions": {
                "settings": {
                    "groovy": {
                        "classpath": [],
                        "diagnostics": {"enabled": True},
                        "completion": {"enabled": True},
                    }
                },
            },
        }
