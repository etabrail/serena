"""
Unit tests for the settings which determine how long to wait for the work Metals reports.
"""

import pytest

from solidlsp.language_servers.scala_language_server import (
    DEFAULT_INDEXING_QUIET_PERIOD,
    DEFAULT_INDEXING_START_GRACE,
    DEFAULT_INDEXING_TIMEOUT,
    _get_scala_settings,
)
from solidlsp.ls_config import LanguageServerId
from solidlsp.settings import SolidLSPSettings


def test_indexing_settings_defaults() -> None:
    settings = _get_scala_settings(SolidLSPSettings())
    assert settings["indexing_timeout"] == DEFAULT_INDEXING_TIMEOUT
    assert settings["indexing_start_grace"] == DEFAULT_INDEXING_START_GRACE


@pytest.mark.parametrize("value", [45, 45.0])
def test_indexing_settings_are_read(value: object) -> None:
    settings = _get_scala_settings(SolidLSPSettings(ls_specific_settings={LanguageServerId.SCALA: {"indexing_timeout": value}}))
    assert settings["indexing_timeout"] == 45.0


@pytest.mark.parametrize("value", [0, -1, "soon", True, None])
def test_invalid_indexing_settings_fall_back_to_the_default(value: object) -> None:
    settings = _get_scala_settings(SolidLSPSettings(ls_specific_settings={LanguageServerId.SCALA: {"indexing_start_grace": value}}))
    assert settings["indexing_start_grace"] == DEFAULT_INDEXING_START_GRACE


def test_quiet_period_default_is_read() -> None:
    assert _get_scala_settings(SolidLSPSettings())["indexing_quiet_period"] == DEFAULT_INDEXING_QUIET_PERIOD
