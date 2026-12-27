from __future__ import annotations

import hashlib
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.ls_utils import FileUtils, PathUtils, PlatformId, PlatformUtils


@pytest.mark.parametrize("folder", ["m%20folder", "m folder", "literal%2Fname", "literal%23name", "# + @"])
def test_file_uri_round_trip_preserves_literal_escapes(tmp_path: Path, folder: str) -> None:
    """Keep literal percent sequences distinct from URI-encoded characters."""
    path = tmp_path / folder / "f.m"
    assert Path(PathUtils.uri_to_path(PathUtils.path_to_uri(str(path)))) == path


@pytest.mark.skipif(os.name != "nt", reason="Windows drive and UNC paths")
@pytest.mark.parametrize(
    ("uri", "expected"),
    [
        ("file:///c%3A/work/m%2520folder/%2Bpkg/%40Class/f.m", r"C:\work\m%20folder\+pkg\@Class\f.m"),
        ("file:///c%3a/work/m%20folder/f.m", r"C:\work\m folder\f.m"),
        ("file://server/share/m%2520folder/f.m", r"\\server\share\m%20folder\f.m"),
    ],
)
def test_windows_file_uri_preserves_path_identity(uri: str, expected: str) -> None:
    """Accept encoded drive letters and preserve the UNC authority."""
    assert Path(PathUtils.uri_to_path(uri)) == Path(expected)


class _FakeResponse:
    def __init__(self, payload: bytes, final_url: str, *, status_code: int = 200, headers: dict[str, str] | None = None) -> None:
        self.status_code = status_code
        self.headers = headers if headers is not None else {"content-encoding": "gzip"}
        self.url = final_url
        self._payload = payload

    def iter_content(self, chunk_size: int = 1):
        for offset in range(0, len(self._payload), chunk_size):
            yield self._payload[offset : offset + chunk_size]

    def close(self) -> None:
        return None


def test_download_file_verified_writes_decoded_response_body(tmp_path: Path) -> None:
    """Gzip-encoded transfer bodies should be written as decoded payload bytes."""
    payload = b"PK\x03\x04zip-content"
    target_path = tmp_path / "downloaded.vsix"
    final_url = "https://marketplace.visualstudio.com/example.vsix"

    with patch(
        "solidlsp.ls_utils.requests.get",
        return_value=_FakeResponse(payload, final_url),
    ):
        FileUtils.download_file_verified(
            "https://marketplace.visualstudio.com/example.vsix",
            str(target_path),
            expected_sha256=hashlib.sha256(payload).hexdigest(),
            allowed_hosts=("marketplace.visualstudio.com",),
        )

    assert target_path.read_bytes() == payload


def test_download_file_verified_validates_redirects_and_max_bytes(tmp_path: Path) -> None:
    """Redirect hops are checked before connecting, HTTPS cannot downgrade to HTTP, and max_bytes caps writes."""
    payload = b"verified-archive-payload"
    sha = hashlib.sha256(payload).hexdigest()

    # allowed HTTPS redirect hop succeeds
    requested_urls: list[str] = []

    def _allowed_redirect(url: str, **_kwargs):
        requested_urls.append(url)
        if url.startswith("https://github.com/"):
            return _FakeResponse(b"", url, status_code=302, headers={"LOCATION": " https://objects.githubusercontent.com/file.tar.gz "})
        return _FakeResponse(payload, url)

    ok_target = tmp_path / "ok.tar.gz"
    with patch("solidlsp.ls_utils.requests.get", side_effect=_allowed_redirect):
        FileUtils.download_file_verified(
            "https://github.com/org/repo/releases/download/v1/file.tar.gz",
            str(ok_target),
            expected_sha256=sha,
            allowed_hosts=("github.com", "objects.githubusercontent.com"),
            max_bytes=len(payload),
        )
    assert ok_target.read_bytes() == payload
    assert requested_urls == [
        "https://github.com/org/repo/releases/download/v1/file.tar.gz",
        "https://objects.githubusercontent.com/file.tar.gz",
    ]

    # disallowed redirect host is rejected BEFORE contacting it
    disallowed_calls: list[str] = []

    def _disallowed_redirect(url: str, **_kwargs):
        disallowed_calls.append(url)
        return _FakeResponse(b"", url, status_code=302, headers={"Location": "https://evil.internal/payload.tar.gz"})

    with patch("solidlsp.ls_utils.requests.get", side_effect=_disallowed_redirect):
        with pytest.raises(SolidLSPException):
            FileUtils.download_file_verified(
                "https://github.com/org/repo/releases/download/v1/file.tar.gz",
                str(tmp_path / "blocked.tar.gz"),
                allowed_hosts=("github.com",),
            )
    assert disallowed_calls == ["https://github.com/org/repo/releases/download/v1/file.tar.gz"]

    # HTTPS -> HTTP downgrade on redirect is rejected BEFORE contacting HTTP
    downgrade_calls: list[str] = []

    def _downgrade_redirect(url: str, **_kwargs):
        downgrade_calls.append(url)
        return _FakeResponse(b"", url, status_code=302, headers={"Location": "http://github.com/insecure.tar.gz"})

    with patch("solidlsp.ls_utils.requests.get", side_effect=_downgrade_redirect):
        with pytest.raises(SolidLSPException):
            FileUtils.download_file_verified(
                "https://github.com/org/repo/releases/download/v1/file.tar.gz",
                str(tmp_path / "downgrade.tar.gz"),
                allowed_hosts=("github.com",),
            )
    assert downgrade_calls == ["https://github.com/org/repo/releases/download/v1/file.tar.gz"]

    # streaming response exceeding max_bytes fails and leaves no target file
    oversized_target = tmp_path / "oversized.tar.gz"
    with patch("solidlsp.ls_utils.requests.get", return_value=_FakeResponse(payload, "https://github.com/file.tar.gz")):
        with pytest.raises(SolidLSPException):
            FileUtils.download_file_verified(
                "https://github.com/file.tar.gz",
                str(oversized_target),
                allowed_hosts=("github.com",),
                max_bytes=len(payload) - 1,
            )
    assert not oversized_target.exists()


# A file that cannot be decoded with the project encoding, forcing read_file's
# charset_normalizer fallback. The accented characters make the bytes invalid UTF-8,
# and the content is long enough for encoding detection to be reliable.
_CP1252_LINES = [
    "# -*- coding: cp1252 -*-",
    "# Author: José Fernández",
    "# Copyright (c) 2019 Müller & Söhne GmbH.",
    "",
    "import os",
    "",
    "",
    "class ConfiguracionBasica:",
    '    """Clase de configuración para el módulo de facturación."""',
    "",
    "    def __init__(self, nombre, valor=None):",
    "        self.nombre = nombre",
    "        self.valor = valor",
    "",
    "    def describir(self):",
    '        return f"{self.nombre}: {self.valor}"',
]


def test_read_file_fallback_normalizes_crlf(tmp_path: Path) -> None:
    """The charset_normalizer fallback should apply universal newlines, just like the primary path."""
    file_path = tmp_path / "config_cp1252.py"
    file_path.write_bytes(("\r\n".join(_CP1252_LINES) + "\r\n").encode("cp1252"))

    # guard against a vacuous test: the fixture must actually force the fallback
    with pytest.raises(UnicodeDecodeError):
        file_path.read_text(encoding="utf-8")

    content = FileUtils.read_file(str(file_path), "utf-8")

    assert "José Fernández" in content, "fallback should decode the file as cp1252"
    assert "\r" not in content
    assert content.splitlines() == _CP1252_LINES


def test_read_file_fallback_normalizes_lone_cr(tmp_path: Path) -> None:
    """Old-style lone CR separators should be normalized by the fallback as well."""
    file_path = tmp_path / "lone_cr_cp1252.py"
    file_path.write_bytes(("\r".join(_CP1252_LINES) + "\r").encode("cp1252"))

    content = FileUtils.read_file(str(file_path), "utf-8")

    assert "\r" not in content
    assert content.splitlines() == _CP1252_LINES


def test_read_file_primary_path_normalizes_crlf(tmp_path: Path) -> None:
    """Control: the primary open() path already normalizes; both paths must agree."""
    lines = ["import os", "", "def f():", "    return 1"]
    file_path = tmp_path / "config_utf8.py"
    file_path.write_bytes(("\r\n".join(lines) + "\r\n").encode("utf-8"))

    content = FileUtils.read_file(str(file_path), "utf-8")

    assert "\r" not in content
    assert content.splitlines() == lines


@pytest.mark.parametrize(
    ("system", "machine", "expected"),
    [
        pytest.param("FreeBSD", "amd64", PlatformId.FREEBSD_x64, id="freebsd-amd64"),
        pytest.param("FreeBSD", "arm64", PlatformId.FREEBSD_arm64, id="freebsd-arm64"),
    ],
)
def test_get_platform_id_freebsd(system: str, machine: str, expected: PlatformId) -> None:
    """FreeBSD should resolve to a freebsd platform id."""
    with (
        patch("solidlsp.ls_utils.platform.system", return_value=system),
        patch("solidlsp.ls_utils.platform.machine", return_value=machine),
        patch("solidlsp.ls_utils.platform.architecture", return_value=("64bit",)),
    ):
        assert PlatformUtils.get_platform_id() is expected


def test_get_platform_id_freebsd_i386_raises() -> None:
    """32-bit FreeBSD was deprecated with the release of FreeBSD 15.0 and must fail with the standard error."""
    with (
        patch("solidlsp.ls_utils.platform.system", return_value="FreeBSD"),
        patch("solidlsp.ls_utils.platform.machine", return_value="i386"),
        patch("solidlsp.ls_utils.platform.architecture", return_value=("32bit",)),
    ):
        with pytest.raises(SolidLSPException, match="Unknown platform"):
            PlatformUtils.get_platform_id()


def test_get_platform_id_unknown_platform_still_raises() -> None:
    """Platforms without an explicit mapping must keep failing explicitly."""
    with (
        patch("solidlsp.ls_utils.platform.system", return_value="SunOS"),
        patch("solidlsp.ls_utils.platform.machine", return_value="i86pc"),
        patch("solidlsp.ls_utils.platform.architecture", return_value=("64bit",)),
    ):
        with pytest.raises(SolidLSPException):
            PlatformUtils.get_platform_id()


def test_uri_to_path_authority_and_clean_relative_path_guards() -> None:
    """Non-local drive authorities are rejected on Windows, and rooted/drive paths are not clean relative paths."""
    if os.name == "nt":
        assert Path(PathUtils.uri_to_path("file://localhost/C:/work/foo.m")) == Path(r"C:\work\foo.m")
        with pytest.raises(ValueError, match="authority"):
            PathUtils.uri_to_path("file://evilhost/C:/work/foo.m")
    else:
        assert PathUtils.uri_to_path("file://server/share/foo.m") == "//server/share/foo.m"

    for bad_rel in ("/foo.m", r"\foo.m", "C:foo.m", "C:/foo.m", "../foo.m", "a/../b.m"):
        assert not PathUtils.is_clean_relative_path(bad_rel), f"Expected {bad_rel!r} to be rejected"
    for good_rel in ("foo.m", "pkg/sub/foo.m"):
        assert PathUtils.is_clean_relative_path(good_rel), f"Expected {good_rel!r} to be accepted"

    # Non-file URIs must not be double-unquoted by url2pathname
    non_file_path = PathUtils.uri_to_path("untitled:///C:/repo/100%2520ok.m" if os.name == "nt" else "untitled:///repo/100%2520ok.m")
    assert "100%20ok.m" in non_file_path


def test_extract_tar_archive_rejects_symlinks_and_content_length_rejects_negative(tmp_path: Path) -> None:
    """Tar extraction refuses symlink members and LSP header parsing rejects negative or malformed Content-Length."""
    import io
    import tarfile

    from solidlsp.lsp_protocol_handler.server import content_length

    archive_path = tmp_path / "evil.tar.gz"
    with tarfile.open(archive_path, "w:gz") as tf:
        info = tarfile.TarInfo("link.txt")
        info.type = tarfile.SYMTYPE
        info.linkname = "../outside.txt"
        tf.addfile(info)

        ok_info = tarfile.TarInfo("ok.txt")
        payload = b"safe"
        ok_info.size = len(payload)
        tf.addfile(ok_info, io.BytesIO(payload))

    dest_dir = tmp_path / "out"
    dest_dir.mkdir()
    with pytest.raises(SolidLSPException, match="links and device files"):
        FileUtils._extract_tar_archive(str(archive_path), str(dest_dir), "gztar")
    assert not (dest_dir / "link.txt").exists()

    assert content_length(b"Content-Length: 42\r\n") == 42
    for bad_header in (b"Content-Length: -1\r\n", b"Content-Length: +5\r\n", b"Content-Length: 10:20\r\n"):
        with pytest.raises(ValueError, match="Invalid Content-Length"):
            content_length(bad_header)
    assert content_length(b"Content-Type: application/vscode-jsonrpc; charset=utf-8\r\n") is None


@pytest.mark.parametrize(
    ("machine", "bitness", "libc", "expected"),
    [
        ("x86_64", "64bit", "glibc", PlatformId.LINUX_x64),
        ("aarch64", "64bit", "musl", PlatformId.LINUX_MUSL_arm64),
        ("x86_64", "64bit", "", PlatformId.LINUX_MUSL_x64),
        ("armv7l", "32bit", "glibc", PlatformId.LINUX_arm),
    ],
)
def test_linux_platform_detection(monkeypatch: pytest.MonkeyPatch, machine: str, bitness: str, libc: str, expected: PlatformId) -> None:
    """Python versions before 3.14 report an empty string instead of the name of the musl libc."""
    monkeypatch.setattr("platform.system", lambda: "Linux")
    monkeypatch.setattr("platform.machine", lambda: machine)
    monkeypatch.setattr("platform.architecture", lambda: (bitness, "ELF"))
    monkeypatch.setattr("platform.libc_ver", lambda: (libc, ""))
    assert PlatformUtils.get_platform_id() == expected
