"""
Tests of the settings which are provided to language servers.
"""

from typing import Any

import pytest

from solidlsp.workspace_configuration import WorkspaceConfiguration

_SETTINGS: dict[str, Any] = {"julia": {"lint": {"run": False, "disabledDirs": []}}, "js/ts": {}, "limit": None}


@pytest.mark.parametrize(
    ("path", "expected_value"),
    [
        ("julia.lint.run", False),
        ("julia.lint", {"run": False, "disabledDirs": []}),
        ("js/ts", {}),
        ("limit", None),
        ("julia.lint.call", None),
        ("julia.lint.run.always", None),
        ("typescript", None),
    ],
)
def test_sections_and_individual_settings_are_addressed_by_path(path: str, expected_value: Any) -> None:
    assert WorkspaceConfiguration(_SETTINGS).get(path) == expected_value


def test_each_requested_item_is_answered_in_order() -> None:
    configuration = WorkspaceConfiguration(_SETTINGS)

    values = configuration.get_requested(
        {
            "items": [
                {"section": "typescript"},
                {"section": "js/ts", "scopeUri": "file:///a.ts"},
                {"section": ""},
                {"scopeUri": "file:///a.ts"},
            ]
        }
    )

    assert values == [None, {}, _SETTINGS, _SETTINGS]


def test_configuration_without_settings_leaves_everything_undefined() -> None:
    assert WorkspaceConfiguration().get_requested({"items": [{"section": "julia.lint.run"}, {}]}) == [None, {}]
