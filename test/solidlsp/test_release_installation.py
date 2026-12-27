import os
import shutil
from pathlib import Path

import pytest

from solidlsp.dependency_provider import DownloadedDependencyHashDatabase
from solidlsp.language_servers.release import LanguageServerDependencyProviderRelease, Release, ReleaseAsset
from solidlsp.ls_config import LanguageServerId
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.ls_utils import FileUtils, PlatformId, PlatformUtils
from solidlsp.settings import SolidLSPSettings

RELEASE = Release(
    program_name="server",
    default_version="2.0",
    base_url="https://example.org/v{version}",
    assets={
        PlatformId.LINUX_x64: ReleaseAsset("server-{version}.tar.gz", "bin/server"),
        PlatformId.OSX_arm64: ReleaseAsset("server.gz", "server"),
        PlatformId.WIN_x64: ReleaseAsset("server.exe", "server.exe"),
    },
    install_dir_name="server-{version}-{platform}",
    legacy_version="1.0",
    legacy_install_dir_name="server",
    allowed_hosts=("example.org",),
    installation_hint="Use the package manager.",
)

DECLARED_RELEASES = [release for ls_id in LanguageServerId for release in Release.get_declared_releases(ls_id.get_ls_class())]


class TestReleaseInstallation:
    @pytest.fixture(autouse=True)
    def _fake_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Replaces the downloads, the hash database, the platform detection and the check for commands in PATH."""
        self.downloads: list[tuple[str, str, bool]] = []
        """the URL, the archive type and whether the download was verified"""
        self.provided_files = ["bin/server"]
        self.platform_id = PlatformId.LINUX_x64
        self.commands_in_path: set[str] = set()

        def download(url: str, target: str, archive_type: str, expected_sha256: str | None, allowed_hosts: tuple[str, ...]) -> None:
            assert allowed_hosts == ("example.org",)
            self.downloads.append((url, archive_type, expected_sha256 is not None))
            if archive_type in ("binary", "gz"):
                Path(target).touch()
            else:
                for path in self.provided_files:
                    Path(target, path).parent.mkdir(parents=True, exist_ok=True)
                    Path(target, path).touch()

        monkeypatch.setattr(FileUtils, "download_and_extract_archive_verified", staticmethod(download))
        monkeypatch.setattr(DownloadedDependencyHashDatabase, "get_sha256", lambda _self, dep: f"hash of {dep.get_url()}")
        monkeypatch.setattr(PlatformUtils, "get_platform_id", staticmethod(lambda: self.platform_id))
        monkeypatch.setattr(shutil, "which", lambda command: f"/usr/bin/{command}" if command in self.commands_in_path else None)

    @pytest.mark.parametrize(
        ("platform_id", "url", "archive_type", "program_path"),
        [
            (PlatformId.LINUX_x64, "https://example.org/v2.0/server-2.0.tar.gz", "gztar", "server-2.0-linux-x64/bin/server"),
            (PlatformId.OSX_arm64, "https://example.org/v2.0/server.gz", "gz", "server-2.0-osx-arm64/server"),
            (PlatformId.WIN_x64, "https://example.org/v2.0/server.exe", "binary", "server-2.0-win-x64/server.exe"),
        ],
    )
    def test_asset_for_the_platform_is_installed_once(
        self, tmp_path: Path, platform_id: PlatformId, url: str, archive_type: str, program_path: str
    ) -> None:
        self.platform_id = platform_id

        for _ in range(2):
            assert Path(RELEASE.ensure_installed(str(tmp_path), "2.0")) == tmp_path / program_path

        assert self.downloads == [(url, archive_type, True)]
        assert os.access(tmp_path / program_path, os.X_OK)

    @pytest.mark.parametrize(
        ("version", "install_dir_name", "is_verified"), [("1.0", "server", True), ("3.0", "server-3.0-linux-x64", False)]
    )
    def test_version_determines_directory_and_verification(
        self, tmp_path: Path, version: str, install_dir_name: str, is_verified: bool
    ) -> None:
        assert Path(RELEASE.ensure_installed(str(tmp_path), version)) == tmp_path / install_dir_name / "bin" / "server"
        assert self.downloads == [(f"https://example.org/v{version}/server-{version}.tar.gz", "gztar", is_verified)]

    def test_missing_program_is_reported(self, tmp_path: Path) -> None:
        self.provided_files = ["other"]

        with pytest.raises(FileNotFoundError, match=r"server not found at .*Use the package manager"):
            RELEASE.ensure_installed(str(tmp_path), "2.0")

    def test_unsupported_platform_is_reported(self, tmp_path: Path) -> None:
        self.platform_id = PlatformId.LINUX_arm64

        with pytest.raises(SolidLSPException, match=r"server is not available for platform linux-arm64.*Use the package manager"):
            RELEASE.ensure_installed(str(tmp_path), "2.0")

    def _create_launch_command(self, tmp_path: Path, **settings: str) -> list[str]:
        provider = LanguageServerDependencyProviderRelease(
            SolidLSPSettings.CustomLSSettings(settings),
            str(tmp_path),
            RELEASE,
            version_setting_key="server_version",
            launch_args=("--stdio",),
            system_command="server",
        )
        return provider.create_launch_command()

    def test_existing_installation_is_preferred(self, tmp_path: Path) -> None:
        self.commands_in_path = {"server"}
        assert self._create_launch_command(tmp_path) == ["/usr/bin/server", "--stdio"]
        assert self._create_launch_command(tmp_path, ls_path="/opt/server") == ["/opt/server", "--stdio"]
        assert self.downloads == []

    def test_user_chooses_version(self, tmp_path: Path) -> None:
        for settings, version in (({}, "2.0"), ({"server_version": "3.0"}, "3.0")):
            expected_path = tmp_path / f"server-{version}-linux-x64" / "bin" / "server"
            assert self._create_launch_command(tmp_path, **settings) == [str(expected_path), "--stdio"]


@pytest.mark.parametrize("release", DECLARED_RELEASES, ids=lambda release: release.program_name)
def test_pinned_downloads_can_be_verified(release: Release) -> None:
    database = DownloadedDependencyHashDatabase.get_instance()
    unknown_urls = [dependency.get_url() for dependency in release.get_pinned_dependencies() if database.get_sha256(dependency) is None]
    assert unknown_urls == [], "run scripts/update_downloaded_dependency_hashes.py"
