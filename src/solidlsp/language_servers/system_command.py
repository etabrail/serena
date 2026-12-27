"""
Commands which users install themselves, i.e. language servers which Serena cannot install and the tools on which language servers rely
"""
# SPDX-License-Identifier: MIT

import glob
import logging
import os
import shutil
from collections.abc import Sequence
from dataclasses import dataclass

from overrides import override

from solidlsp.dependency_provider import LanguageServerDependencyProviderSinglePath
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.settings import SolidLSPSettings
from solidlsp.util.subprocess_util import subprocess_run

log = logging.getLogger(__name__)


@dataclass(frozen=True, kw_only=True)
class SystemCommand:
    """
    Defines a command which users must have installed on their system.
    """

    product_name: str
    """the name of the product which provides the command"""

    names: tuple[str, ...]
    """the names under which the command may be in PATH, the preferred name first"""

    installation_hint: str
    """tells users how to install the product"""

    fallback_paths: tuple[str, ...] = ()
    """
    the places in which to look for the executable if it is not in PATH.
    They may contain `~`, environment variables (as in `${HOME}`) and wildcards.
    """

    check_args: tuple[str, ...] | None = None
    """
    the arguments with which the command succeeds only if the product is usable.
    They are necessary if the existence of the executable is not sufficient, e.g. because it can be the shim of a version manager or
    because the product is a package for the command.
    """

    def find(self) -> str | None:
        """
        :return: the path of the executable or None if there is none
        """
        for name in self.names:
            path = shutil.which(name)
            if path is not None:
                return path
        for pattern in self.fallback_paths:
            for path in sorted(glob.glob(os.path.expanduser(os.path.expandvars(pattern)))):
                if os.path.isfile(path) and os.access(path, os.X_OK):
                    return path
        return None

    def get_path(self) -> str:
        """
        :return: the path of the executable, which was checked to be usable
        :raises SolidLSPException: if the product is not installed or not usable
        """
        path = self.find()
        if path is None:
            raise SolidLSPException(f"{self.product_name} is not installed or not in PATH. {self.installation_hint}")
        if self.check_args is not None:
            self._check(path, self.check_args)
        log.info("Using %s: %s", self.product_name, path)
        return path

    def _check(self, path: str, check_args: Sequence[str]) -> None:
        cmd = [path, *check_args]
        try:
            result = subprocess_run(cmd, capture_output=True, text=True)
            problem = f"exit code {result.returncode}, {result.stderr.strip()}" if result.returncode != 0 else None
        except OSError as e:
            problem = str(e)
        if problem is not None:
            raise SolidLSPException(f"{self.product_name} is not installed correctly: {cmd} failed ({problem}). {self.installation_hint}")


class LanguageServerDependencyProviderSystemCommand(LanguageServerDependencyProviderSinglePath):
    """
    Dependency provider for language servers which users install themselves.
    """

    def __init__(
        self,
        custom_settings: SolidLSPSettings.CustomLSSettings,
        ls_resources_dir: str,
        command: SystemCommand,
        *,
        launch_args: Sequence[str] = (),
        prerequisites: Sequence[SystemCommand] = (),
    ):
        """
        :param custom_settings: the (user-provided) language server-specific settings
        :param ls_resources_dir: the directory in which data for the language server shall be stored
        :param command: the command which starts the language server
        :param launch_args: the arguments to pass to the command
        :param prerequisites: further commands which must be installed for the language server to work
        """
        super().__init__(custom_settings, ls_resources_dir)
        self._command = command
        self._launch_args = tuple(launch_args)
        self._prerequisites = tuple(prerequisites)

    @override
    def _get_or_install_core_dependency(self) -> str:
        for prerequisite in self._prerequisites:
            prerequisite.get_path()
        return self._command.get_path()

    @override
    def _create_launch_command(self, core_path: str) -> list[str]:
        return [core_path, *self._launch_args]
