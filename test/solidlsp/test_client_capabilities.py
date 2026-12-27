import copy
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from solidlsp.initialize_params import DefaultInitializeParamsBuilder


class _FakeLS:
    custom_settings: dict = {}

    class config:
        @staticmethod
        def get_absolute_workspace_folders(root: str) -> list[str]:
            return [root]

        @staticmethod
        def get_absolute_additional_workspace_folders(root: str) -> list[str]:
            return []

    def __init__(self, root: Path) -> None:
        self.repository_root_path = str(root)


@pytest.fixture
def ls(tmp_path: Path) -> Any:
    return _FakeLS(tmp_path)


def _build_capabilities(ls: Any, base_options: dict, **builder_args: bool) -> dict[str, Any]:
    params = DefaultInitializeParamsBuilder(ls, **builder_args).with_base_options(base_options).build()
    return dict(params["capabilities"])


def _iter_entries(capabilities: dict[str, Any], path: tuple[str, ...] = ()) -> Iterator[tuple[tuple[str, ...], Any]]:
    for key, value in capabilities.items():
        if isinstance(value, dict):
            yield from _iter_entries(value, (*path, key))
        else:
            yield (*path, key), value


def test_default_capabilities_are_sent_without_server_specific_ones(ls: Any) -> None:
    capabilities = _build_capabilities(ls, {})

    assert capabilities["workspace"]["workspaceFolders"] is True
    document_symbol = capabilities["textDocument"]["documentSymbol"]
    assert document_symbol["hierarchicalDocumentSymbolSupport"] is True
    assert document_symbol["symbolKind"]["valueSet"] == list(range(1, 27))


def test_server_specific_capabilities_change_only_the_given_entries(ls: Any) -> None:
    default_entries = dict(_iter_entries(_build_capabilities(ls, {})))
    base_options = {
        "capabilities": {
            "textDocument": {"completion": {"completionItem": {"snippetSupport": False}}, "definition": {"linkSupport": True}},
            "window": {"workDoneProgress": True},
        }
    }
    original_base_options = copy.deepcopy(base_options)

    entries = dict(_iter_entries(_build_capabilities(ls, base_options)))

    assert entries == default_entries | {
        ("textDocument", "completion", "completionItem", "snippetSupport"): False,
        ("textDocument", "definition", "linkSupport"): True,
        ("window", "workDoneProgress"): True,
    }
    assert base_options == original_base_options


def test_static_registration_affects_only_the_default_capabilities(ls: Any) -> None:
    base_options = {"capabilities": {"workspace": {"didChangeWatchedFiles": {"dynamicRegistration": True}}}}

    capabilities = _build_capabilities(ls, base_options, prefer_static_registration=True)

    dynamic_features = [path for path, _ in _iter_entries(capabilities) if path[-1] == "dynamicRegistration"]
    assert dynamic_features == [("workspace", "didChangeWatchedFiles", "dynamicRegistration")]
    assert "completion" in capabilities["textDocument"]
