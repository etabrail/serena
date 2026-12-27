"""Tests for the installation of verible-verilog-ls."""

from pathlib import Path
from unittest.mock import patch

import pytest

from solidlsp.language_servers.systemverilog_server import SystemVerilogLanguageServer
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.ls_utils import PlatformId


@pytest.mark.systemverilog
def test_installation_methods_are_reported_for_unsupported_platform(tmp_path: Path) -> None:
    """Users of platforms without a release need to know how to install verible themselves."""
    release = SystemVerilogLanguageServer.RELEASE

    with patch("solidlsp.ls_utils.PlatformUtils.get_platform_id", return_value=PlatformId.WIN_arm64):
        with pytest.raises(SolidLSPException) as exc_info:
            release.ensure_installed(str(tmp_path), release.default_version)

    for installation_method in ("conda install", "brew install", "github.com", "ls_path"):
        assert installation_method in str(exc_info.value)
