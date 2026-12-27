"""Tests for the installation of the Erlang Language Platform (ELP)."""

from pathlib import Path
from unittest.mock import patch

import pytest

from solidlsp.language_servers.erlang_language_server import ErlangLanguageServer
from solidlsp.ls_utils import PlatformId


@pytest.mark.parametrize(
    ("platform_id", "asset_platform", "executable_name"),
    [
        (PlatformId.LINUX_x64, "linux-x86_64-unknown-linux-gnu", "elp"),
        (PlatformId.LINUX_arm64, "linux-aarch64-unknown-linux-gnu", "elp"),
        (PlatformId.OSX_x64, "macos-x86_64-apple-darwin", "elp"),
        (PlatformId.OSX_arm64, "macos-aarch64-apple-darwin", "elp"),
        (PlatformId.WIN_x64, "windows-x86_64-pc-windows-msvc", "elp.exe"),
    ],
)
def test_installation_directory_is_specific_to_the_platform(
    tmp_path: Path, platform_id: PlatformId, asset_platform: str, executable_name: str
) -> None:
    release = ErlangLanguageServer.RELEASE

    def download(url: str, target_path: str, **_kwargs) -> None:
        assert f"/{release.default_version}/elp-{asset_platform}-otp-" in url
        Path(target_path, executable_name).touch()

    with (
        patch("solidlsp.ls_utils.PlatformUtils.get_platform_id", return_value=platform_id),
        patch("solidlsp.ls_utils.FileUtils.download_and_extract_archive_verified", side_effect=download),
    ):
        executable_path = release.ensure_installed(str(tmp_path), release.default_version)

    assert Path(executable_path) == tmp_path / f"elp-{release.default_version}-{platform_id.value}" / executable_name
