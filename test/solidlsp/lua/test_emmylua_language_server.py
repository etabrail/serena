"""Tests for the registration of the experimental EmmyLua Analyzer backend."""

import pytest

from solidlsp.language_servers.emmylua_ls import EmmyLuaLanguageServer
from solidlsp.ls_config import LanguageServerId


@pytest.mark.lua
def test_language_server_id_registers_emmylua_as_experimental() -> None:
    language_server_id = LanguageServerId.LUA_EMMYLUA
    assert language_server_id.is_experimental()
    assert language_server_id.get_source_fn_matcher().is_relevant_filename("module.lua")
    assert language_server_id.get_ls_class() is EmmyLuaLanguageServer
