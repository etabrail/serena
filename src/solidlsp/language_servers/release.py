"""
Installation of language servers which are published as prebuilt files, e.g. as the assets of a GitHub release
"""
# SPDX-License-Identifier: MIT

import logging
import os
import shutil
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from solidlsp.dependency_provider import (
    DownloadedDependency,
    DownloadedDependencyHashDatabase,
    LanguageServerDependencyProviderSinglePath,
)
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.ls_utils import FileUtils, PlatformId, PlatformUtils
from solidlsp.settings import SolidLSPSettings

log = logging.getLogger(__name__)

GITHUB_RELEASE_HOSTS = ("github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com")
"""the hosts from which GitHub serves the assets of releases"""


@dataclass(frozen=True)
class ReleaseAsset:
    """
    The file of a release which provides the program for a platform.

    The attributes may contain the placeholders `{version}` and `{platform}`.
    """

    name: str
    """the name of the file. Its extension determines whether it is an archive or the program itself."""

    program_path: str
    """the path of the program (e.g. the executable) relative to the installation directory"""

    @property
    def archive_type(self) -> FileUtils.ArchiveType:
        if self.name.endswith(".tar.gz"):
            return "gztar"
        elif self.name.endswith(".tar.xz"):
            return "xztar"
        elif self.name.endswith(".zip"):
            return "zip"
        elif self.name.endswith(".gz"):
            return "gz"
        else:
            return "binary"


@dataclass(frozen=True, kw_only=True)
class Release:
    """
    Defines from where the releases of a program are downloaded and where they are installed.

    The pinned versions, i.e. `default_version` and `legacy_version`, are verified against the hashes in the
    :class:`DownloadedDependencyHashDatabase`.
    Other versions, which users can choose, cannot be verified.

    NOTE: After changing the default version, run `scripts/update_downloaded_dependency_hashes.py` and commit the
    resulting changes.
    """

    program_name: str
    default_version: str
    base_url: str
    """the URL of the directory which contains the assets, which may contain the placeholder `{version}`"""

    assets: Mapping[PlatformId, ReleaseAsset]
    """the assets for the supported platforms"""

    install_dir_name: str
    """
    the name of the installation directory, which may contain the placeholders `{version}` and `{platform}`.
    It must depend on the version unless the assets' program paths do.
    """

    legacy_version: str | None = None
    """the version (if any) which is installed in `legacy_install_dir_name`. It must never be changed."""

    legacy_install_dir_name: str = ""
    """the name of the directory for the legacy version, where the empty string is the language server's directory itself"""

    allowed_hosts: tuple[str, ...] = GITHUB_RELEASE_HOSTS
    installation_hint: str
    """tells users how to install the program themselves"""

    @staticmethod
    def get_declared_releases(ls_class: type) -> list["Release"]:
        """
        :param ls_class: the class of a language server
        :return: the releases which are attributes of the class
        """
        return [value for value in vars(ls_class).values() if isinstance(value, Release)]

    def _create_dependency(self, version: str, platform_id: PlatformId) -> DownloadedDependency:
        asset = self.assets[platform_id]
        url = f"{self.base_url}/{asset.name}".format(version=version, platform=platform_id.value)
        is_pinned = version in (self.default_version, self.legacy_version)
        return DownloadedDependency(url, archive_type=asset.archive_type, allowed_hosts=self.allowed_hosts, verified=is_pinned)

    def get_pinned_dependencies(self) -> list[DownloadedDependency]:
        """
        :return: the assets of the pinned versions for all platforms
        """
        pinned_versions = {self.default_version, self.legacy_version or self.default_version}
        return [self._create_dependency(version, platform_id) for version in sorted(pinned_versions) for platform_id in self.assets]

    def update_dep_hashes(self) -> None:
        """
        Adds the hashes of the pinned versions' assets to the hash database.
        """
        with DownloadedDependencyHashDatabase.get_instance().update_context() as db:
            for dependency in self.get_pinned_dependencies():
                db.update(dependency)

    def get_install_dir(self, ls_resources_dir: str, version: str) -> str:
        """
        :param ls_resources_dir: the directory for the language server's data
        :param version: the program's version
        :return: the directory in which the version is installed for the current platform
        """
        if version == self.legacy_version:
            return os.path.join(ls_resources_dir, self.legacy_install_dir_name) if self.legacy_install_dir_name else ls_resources_dir
        else:
            platform_id = PlatformUtils.get_platform_id()
            return os.path.join(ls_resources_dir, self.install_dir_name.format(version=version, platform=platform_id.value))

    def ensure_installed(self, ls_resources_dir: str, version: str) -> str:
        """
        Installs the given version for the current platform unless it is already installed.

        :param ls_resources_dir: the directory for the language server's data
        :param version: the program's version
        :return: the path of the program
        """
        # determine asset
        platform_id = PlatformUtils.get_platform_id()
        asset = self.assets.get(platform_id)
        if asset is None:
            raise SolidLSPException(
                f"{self.program_name} is not available for platform {platform_id.value}. "
                f"Please install it yourself and, if necessary, set `ls_path` in the language server's settings. {self.installation_hint}"
            )

        # download and extract if necessary
        install_dir = self.get_install_dir(ls_resources_dir, version)
        program_path = os.path.join(install_dir, *asset.program_path.format(version=version, platform=platform_id.value).split("/"))
        if not os.path.exists(program_path):
            dependency = self._create_dependency(version, platform_id)
            log.info("Installing %s %s from %s in %s", self.program_name, version, dependency.get_url(), install_dir)
            os.makedirs(install_dir, exist_ok=True)
            dependency.download_to(program_path if asset.archive_type in ("binary", "gz") else install_dir)
            if not os.path.exists(program_path):
                raise FileNotFoundError(f"{self.program_name} not found at {program_path} after installation. {self.installation_hint}")

        # make executable if necessary (not all archives retain the permissions)
        if not os.access(program_path, os.X_OK):
            os.chmod(program_path, 0o755)

        return program_path


class LanguageServerDependencyProviderRelease(LanguageServerDependencyProviderSinglePath):
    """
    Dependency provider for language servers which are published as prebuilt files, e.g. as the assets of a GitHub release.
    """

    def __init__(
        self,
        custom_settings: SolidLSPSettings.CustomLSSettings,
        ls_resources_dir: str,
        release: Release,
        *,
        version_setting_key: str | None = None,
        launch_args: Sequence[str] = (),
        system_command: str | None = None,
    ):
        """
        :param custom_settings: the (user-provided) language server-specific settings
        :param ls_resources_dir: the directory in which data for the language server shall be stored
        :param release: the release which provides the language server
        :param version_setting_key: the LS-specific setting through which the user can choose the version (if any)
        :param launch_args: the arguments with which the language server is launched
        :param system_command: the command whose executable is preferred over the managed installation if it is in PATH
        """
        super().__init__(custom_settings, ls_resources_dir)
        self._release = release
        self._version_setting_key = version_setting_key
        self._launch_args = tuple(launch_args)
        self._system_command = system_command

    def _find_system_executable(self) -> str | None:
        """
        :return: the path of the existing executable which shall be used instead of the managed installation (if any)
        """
        return shutil.which(self._system_command) if self._system_command is not None else None

    def _get_version(self) -> str:
        """
        :return: the version of the managed installation
        """
        version = self._custom_settings.get(self._version_setting_key) if self._version_setting_key is not None else None
        return version or self._release.default_version

    def _get_or_install_managed(self) -> str:
        """
        :return: the path of the program in the managed installation, which is created if necessary
        """
        return self._release.ensure_installed(self._ls_resources_dir, self._get_version())

    def _get_or_install_core_dependency(self) -> str:
        system_executable = self._find_system_executable()
        if system_executable is not None:
            log.info("Using existing installation of %s: %s", self._release.program_name, system_executable)
            return system_executable
        return self._get_or_install_managed()

    def _create_launch_command(self, core_path: str) -> list[str]:
        return [core_path, *self._launch_args]
