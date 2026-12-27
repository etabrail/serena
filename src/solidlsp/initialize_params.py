# SPDX-License-Identifier: MIT

import logging
import os
import pathlib
from abc import ABC, abstractmethod
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Self, cast

from solidlsp.lsp_protocol_handler.lsp_types import InitializeParams, WorkspaceFolder

if TYPE_CHECKING:
    from solidlsp import SolidLanguageServer


log = logging.getLogger(__name__)


def _create_default_client_capabilities() -> dict[str, Any]:
    """
    :return: the capabilities of SolidLSP as a client, which are the same for all language servers.
        They comprise only the features which SolidLSP uses.
    """
    all_symbol_kinds = list(range(1, 27))
    code_action_kinds = [
        "",
        "quickfix",
        "refactor",
        "refactor.extract",
        "refactor.inline",
        "refactor.rewrite",
        "source",
        "source.organizeImports",
        "source.fixAll",
    ]
    return {
        "general": {"positionEncodings": ["utf-16"]},
        "workspace": {
            "workspaceFolders": True,
            "didChangeConfiguration": {"dynamicRegistration": True},
            "symbol": {"dynamicRegistration": True, "symbolKind": {"valueSet": all_symbol_kinds}},
        },
        "textDocument": {
            "synchronization": {"dynamicRegistration": True, "didSave": True},
            "documentSymbol": {
                "dynamicRegistration": True,
                "hierarchicalDocumentSymbolSupport": True,
                "symbolKind": {"valueSet": all_symbol_kinds},
            },
            "definition": {"dynamicRegistration": True},
            "implementation": {"dynamicRegistration": True},
            "references": {"dynamicRegistration": True},
            "callHierarchy": {"dynamicRegistration": True},
            "typeHierarchy": {"dynamicRegistration": True},
            "hover": {"dynamicRegistration": True, "contentFormat": ["markdown", "plaintext"]},
            "completion": {
                "dynamicRegistration": True,
                # some servers offer completions only to clients which support snippets
                "completionItem": {"snippetSupport": True},
            },
            "signatureHelp": {"dynamicRegistration": True},
            "codeAction": {
                "dynamicRegistration": True,
                "codeActionLiteralSupport": {"codeActionKind": {"valueSet": code_action_kinds}},
                "isPreferredSupport": True,
                "disabledSupport": True,
                "dataSupport": True,
                "resolveSupport": {"properties": ["edit"]},
                "honorsChangeAnnotations": True,
            },
            "formatting": {"dynamicRegistration": True},
            "rangeFormatting": {"dynamicRegistration": True},
            "rename": {"dynamicRegistration": True},
        },
    }


def _merge_dicts(base: dict[str, Any], overrides: Mapping[str, Any]) -> dict[str, Any]:
    """
    :param base: a dictionary
    :param overrides: the values which take precedence over the ones in `base`, where nested dictionaries are merged
    :return: a new dictionary with the merged content
    """
    result = dict(base)
    for key, value in overrides.items():
        base_value = result.get(key)
        result[key] = _merge_dicts(base_value, value) if isinstance(base_value, dict) and isinstance(value, dict) else value
    return result


def _remove_key(data: dict[str, Any], key: str) -> dict[str, Any]:
    """
    :param data: a dictionary
    :param key: the key to remove at all levels of nested dictionaries
    :return: a new dictionary without the key
    """
    return {k: _remove_key(v, key) if isinstance(v, dict) else v for k, v in data.items() if k != key}


class InitializeParamsBuilder(ABC):
    def __init__(self):
        self._params = {}

    def with_base_options(self, options: dict | InitializeParams) -> Self:
        self._params.update(options)
        return self

    def _set(self, key: str, value: Any) -> None:
        if key in self._params:
            log.debug("Overriding existing option '%s' with new value: %s (old value: %s)", key, value, self._params[key])
        self._params[key] = value

    @abstractmethod
    def _apply_updates(self) -> None:
        """
        Applies implementation-specific updates to the options.
        """

    def build(self) -> InitializeParams:
        self._apply_updates()
        return cast(InitializeParams, self._params)


class DefaultInitializeParamsBuilder(InitializeParamsBuilder):
    """
    Adds the parameters which are determined by SolidLSP and the project, including the client capabilities.
    Capabilities in the base options take precedence over the default capabilities.
    """

    def __init__(
        self,
        ls: "SolidLanguageServer",
        set_workspace_folders: bool = True,
        set_root_uri: bool = True,
        prefer_static_registration: bool = False,
    ):
        """
        :param ls: the language server
        :param set_workspace_folders: whether to pass the workspace folders
        :param set_root_uri: whether to pass the root directory
        :param prefer_static_registration: whether to omit the support for dynamic registration from the default capabilities,
            such that the server advertises all of its features in the initialize response
        """
        super().__init__()
        self._ls = ls
        self._set_workspace_folders = set_workspace_folders
        self._set_root_uri = set_root_uri
        self._prefer_static_registration = prefer_static_registration

    @staticmethod
    def _create_workspace_folder_entry(path: str) -> WorkspaceFolder:
        abs_path = os.path.abspath(path)
        return {"uri": pathlib.Path(abs_path).as_uri(), "name": os.path.basename(abs_path)}

    def _apply_updates(self):
        root_abs_path = self._ls.repository_root_path

        self._set("processId", os.getpid())
        self._set("clientInfo", {"name": "Serena"})
        self._params.setdefault("locale", "en")

        # Some language servers treat rootUri as an additional analysis root on top of
        # workspaceFolders, with no de-duplication, which can cause unbounded indexing.
        # When set_root_uri is False, rootUri/rootPath are omitted so that workspaceFolders
        # alone determine the analysis roots.
        if self._set_root_uri:
            self._set("rootPath", root_abs_path)
            self._set("rootUri", pathlib.Path(root_abs_path).as_uri())
        else:
            # Some servers reject initialize when the key is absent
            # ("params.rootUri must not be undefined"). Send explicit null so the
            # field is present but not used as an analysis root (#2045).
            self._set("rootPath", None)
            self._set("rootUri", None)

        if self._set_workspace_folders:
            abs_workspace_paths = self._ls.config.get_absolute_workspace_folders(root_abs_path)
            log.info("Workspace folders: %s", abs_workspace_paths)
            workspace_folders = [self._create_workspace_folder_entry(abs_path) for abs_path in abs_workspace_paths]
            additional_abs_workspace_paths = [
                p for p in self._ls.config.get_absolute_additional_workspace_folders(root_abs_path) if p not in abs_workspace_paths
            ]
            if additional_abs_workspace_paths:
                log.info("Additional workspace folders (not indexed by SolidLSP): %s", additional_abs_workspace_paths)
                workspace_folders.extend([self._create_workspace_folder_entry(abs_path) for abs_path in additional_abs_workspace_paths])
            self._set("workspaceFolders", workspace_folders)

        init_options_key = "initializationOptions"
        custom_init_options = self._ls.custom_settings.get(init_options_key, None)
        if custom_init_options:
            if not isinstance(custom_init_options, dict):
                log.error("Custom initialization options should be a dictionary, but got %s. Ignoring.", type(custom_init_options).__name__)
            else:
                log.info("Applying custom initialization options: %s", custom_init_options)
                if init_options_key in self._params:
                    self._params[init_options_key].update(custom_init_options)
                else:
                    self._params[init_options_key] = custom_init_options
                log.info("Final initialization options: %s", self._params[init_options_key])

        # add client capabilities
        default_capabilities = _create_default_client_capabilities()
        if self._prefer_static_registration:
            default_capabilities = _remove_key(default_capabilities, "dynamicRegistration")
        self._params["capabilities"] = _merge_dicts(default_capabilities, self._params.get("capabilities", {}))
