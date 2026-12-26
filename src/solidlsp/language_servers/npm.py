# SPDX-License-Identifier: MIT

"""
Provides the installation of language servers which are distributed as npm packages.
"""

import logging
import os
import shutil
from collections.abc import Sequence
from dataclasses import dataclass

from overrides import override
from sensai.util.logging import LogTime

from solidlsp.dependency_provider import LanguageServerDependencyProviderSinglePath
from solidlsp.language_servers.common import RuntimeDependency, RuntimeDependencyCollection, build_npm_install_command
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.settings import SolidLSPSettings

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class NpmPackage:
    """A version of an npm package."""

    name: str
    version: str

    def __str__(self) -> str:
        return f"{self.name}@{self.version}"


class NpmInstallation:
    """
    A set of npm packages which are installed together in a directory managed by SolidLSP.
    """

    _VERSION_MARKER_FILENAME = ".installed_version"

    def __init__(
        self,
        install_dir: str,
        packages: Sequence[NpmPackage],
        *,
        registry: str | None = None,
        version_marker: str | None = None,
    ) -> None:
        """
        :param install_dir: the directory in which to install the packages
        :param packages: the packages, in the order in which to install them
        :param registry: the URL of the npm registry to use; if None, npm's own configuration applies
        :param version_marker: a string which identifies the versions of all packages. It is needed only if the name of
            `install_dir` does not identify them: The marker is stored along with the packages, and they are installed
            again if the stored marker differs or is missing.
        """
        self._install_dir = install_dir
        self._packages = tuple(packages)
        self._registry = registry
        self._version_marker = version_marker

    @property
    def install_dir(self) -> str:
        return self._install_dir

    @property
    def node_modules_dir(self) -> str:
        return os.path.join(self._install_dir, "node_modules")

    @property
    def bin_dir(self) -> str:
        """The directory which contains the commands provided by the packages."""
        return os.path.join(self.node_modules_dir, ".bin")

    def get_executable_path(self, command_name: str) -> str:
        """
        :param command_name: the name of a command which is provided by one of the packages
        :return: the path of the command's executable
        """
        filename = f"{command_name}.cmd" if os.name == "nt" else command_name
        return os.path.join(self.bin_dir, filename)

    def get_package_dir(self, package_name: str) -> str:
        """
        :param package_name: the name of an installed package, which may be a dependency of the requested packages
        :return: the path of the package's directory
        """
        return os.path.join(self.node_modules_dir, *package_name.split("/"))

    def ensure_installed(self, *required_paths: str) -> None:
        """
        Installs the packages unless they are installed already.

        :param required_paths: the paths which the installation must provide
        :raises SolidLSPException: if Node.js, which runs the packages, is missing, or if npm is missing and needed
        :raises FileNotFoundError: if the installation does not provide one of the paths
        """
        self._check_command_available("node", "Node.js")
        if self._has_required_versions() and not self._find_missing(required_paths):
            return

        self.install()

        missing_paths = self._find_missing(required_paths)
        if missing_paths:
            raise FileNotFoundError(f"The installation of {self._describe_packages()} did not provide {', '.join(missing_paths)}")

    def install(self) -> None:
        """
        Installs the packages.

        :raises SolidLSPException: if Node.js or npm is missing
        """
        self._check_command_available("node", "Node.js")
        self._check_command_available("npm", "npm")

        # install the packages
        dependencies = RuntimeDependencyCollection(
            [
                RuntimeDependency(
                    id=package.name,
                    command=build_npm_install_command(package.name, package.version, self._registry),
                    platform_id="any",
                )
                for package in self._packages
            ]
        )
        with LogTime(f"Installation of {self._describe_packages()} in {self._install_dir}", logger=log):
            dependencies.install(self._install_dir)

        # store the version marker
        if self._version_marker is not None:
            with open(self._get_version_marker_path(), "w", encoding="utf-8") as f:
                f.write(self._version_marker)

    @staticmethod
    def _check_command_available(command: str, product_name: str) -> None:
        if shutil.which(command) is None:
            raise SolidLSPException(f"{command} is not in PATH. Please install {product_name} and try again.")

    @staticmethod
    def _find_missing(paths: Sequence[str]) -> list[str]:
        return [path for path in paths if not os.path.exists(path)]

    def _get_version_marker_path(self) -> str:
        return os.path.join(self._install_dir, self._VERSION_MARKER_FILENAME)

    def _has_required_versions(self) -> bool:
        """
        :return: whether the packages, if installed, have the required versions
        """
        if self._version_marker is None:
            return True
        try:
            with open(self._get_version_marker_path(), encoding="utf-8") as f:
                return f.read().strip() == self._version_marker
        except FileNotFoundError:
            return False

    def _describe_packages(self) -> str:
        return ", ".join(str(package) for package in self._packages)


class LanguageServerDependencyProviderNpm(LanguageServerDependencyProviderSinglePath):
    """
    Dependency provider for language servers which are started through a command of an npm package.
    """

    def __init__(
        self,
        custom_settings: SolidLSPSettings.CustomLSSettings,
        ls_resources_dir: str,
        installation: NpmInstallation,
        command_name: str,
        *,
        launch_args: Sequence[str] = ("--stdio",),
        further_command_names: Sequence[str] = (),
    ) -> None:
        """
        :param custom_settings: the (user-provided) language server-specific settings
        :param ls_resources_dir: the directory in which data for the language server shall be stored
        :param installation: the installation which contains the language server
        :param command_name: the name of the command which starts the language server
        :param launch_args: the arguments to pass to the command
        :param further_command_names: the names of further commands which the installation must provide
        """
        super().__init__(custom_settings, ls_resources_dir)
        self._installation = installation
        self._command_name = command_name
        self._launch_args = tuple(launch_args)
        self._further_command_names = tuple(further_command_names)

    @override
    def _get_or_install_core_dependency(self) -> str:
        executable_path = self._installation.get_executable_path(self._command_name)
        further_paths = [self._installation.get_executable_path(name) for name in self._further_command_names]
        self._installation.ensure_installed(executable_path, *further_paths)
        return executable_path

    @override
    def _create_launch_command(self, core_path: str) -> list[str]:
        return [core_path, *self._launch_args]
