"""
Settings which language servers obtain from the client at runtime.
"""
# SPDX-License-Identifier: MIT

from collections.abc import Mapping
from typing import Any

from solidlsp.lsp_protocol_handler.lsp_types import ConfigurationParams


class WorkspaceConfiguration:
    """
    The settings which SolidLSP, as the client, provides to a language server.

    Settings are organised in sections, which are represented by nested dictionaries and addressed by dot-separated paths,
    e.g. `julia.lint.run` in `{"julia": {"lint": {"run": True}}}`.
    """

    def __init__(self, settings: Mapping[str, Any] | None = None) -> None:
        """
        :param settings: the settings; None if there are none
        """
        self._settings = dict(settings or {})

    def get_all(self) -> dict[str, Any]:
        """
        :return: all settings
        """
        return dict(self._settings)

    def get(self, path: str) -> Any:
        """
        :param path: the path of a section or of an individual setting
        :return: the value; None if it is not defined
        """
        value: Any = self._settings
        for key in path.split("."):
            if not isinstance(value, Mapping) or key not in value:
                return None
            value = value[key]
        return value

    def get_requested(self, params: ConfigurationParams) -> list[Any]:
        """
        :param params: the parameters of a `workspace/configuration` request
        :return: the response, i.e. one value for each of the requested items in the same order,
            where an item which does not specify a section requests all settings
        """
        return [self.get(path) if (path := item.get("section")) else self.get_all() for item in params["items"]]
