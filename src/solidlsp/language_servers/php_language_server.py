"""
Provides the common basis of the language servers for PHP.
"""
# SPDX-License-Identifier: MIT

from abc import ABC

from overrides import override

from solidlsp.ls import SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig
from solidlsp.settings import SolidLSPSettings


class PhpLanguageServer(SolidLanguageServer, ABC):
    """
    Base class for PHP language servers, which determines the files that Serena considers to be part of the project.

    The following entries can be passed in the LS-specific settings of each PHP language server:
        - ignore_vendor: whether to ignore directories named "vendor" (default: true)
        - file_filter: list of additional file extensions (with leading dot) to treat as PHP
          sources, e.g. [".module", ".inc"]. The extensions are added to the defaults (".php",
          ".phtml") of Serena's PHP source-file matcher.
    """

    _IGNORED_DIRNAMES = (
        "node_modules",  # if the project has JavaScript components
        "cache",  # commonly used for caching
    )

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings):
        super().__init__(config, repository_root_path, None, "php", solidlsp_settings)
        self._ignore_vendor = bool(self._custom_settings.get("ignore_vendor", True))

        # treat the additional extensions as PHP sources
        file_filter = self._custom_settings.get("file_filter")
        if file_filter:
            self.get_source_fn_matcher().add_extensions(*file_filter)

    @override
    def is_ignored_dirname(self, dirname: str) -> bool:
        # vendor contains the third-party dependencies managed by Composer
        return super().is_ignored_dirname(dirname) or (self._ignore_vendor and self._matches_dirname(dirname, ("vendor",)))
