import logging
import os
import pathlib
import shutil
import threading
from contextlib import contextmanager
from typing import Any, cast, get_args
from unittest.mock import Mock, patch

import pytest

from solidlsp import ls_types
from solidlsp.field_analysis import FieldCoverageCause
from solidlsp.language_servers.matlab_language_server import MATLAB_ANALYSIS_PROTOCOL_VERSION, MatlabLanguageServer
from solidlsp.language_servers.matlab_refusal import MatlabMutationRefusal
from solidlsp.ls import ImplementationLocationsResult
from solidlsp.ls_config import LanguageServerConfig, LanguageServerId
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.lsp_protocol_handler.lsp_types import ErrorCodes
from solidlsp.lsp_protocol_handler.server import LSPError
from solidlsp.mutations import (
    MutationPlan,
    MutationPlanToken,
    MutationSynced,
    RenameBindingConflict,
    RenameDestinationConflict,
    RenameDestinationConflictCause,
    RenameRefusal,
    RenameResourceConflict,
    RenameSiteConflict,
    RenameSiteConflictCause,
    SafeDeleteRefusal,
    SealedPlan,
)
from solidlsp.navigation import (
    BoundNameTarget,
    BoundPositionTarget,
    ImplementationCoverage,
    NavigationHierarchyCycle,
    NavigationPosition,
    NavigationRange,
    NavigationUnresolvedCandidate,
    NavigationUnresolvedSuperclass,
)
from solidlsp.settings import SolidLSPSettings
from test.solidlsp.matlab.contract_fixtures import MatlabContractFixture
from test.solidlsp.matlab.contract_stdio import resolve_paired_stdio_server


def _valid_protocol_capabilities(**overrides: Any) -> dict[str, Any]:
    caps: dict[str, Any] = {
        "textDocumentSync": 2,
        "diagnosticProvider": {"interFileDependencies": False, "workspaceDiagnostics": False},
        "hoverProvider": True,
        "documentSymbolProvider": True,
        "experimental": {"matlabAnalysisProtocol": {"version": MATLAB_ANALYSIS_PROTOCOL_VERSION}},
    }
    caps.update(overrides)
    return caps


def test_matlab_dependency_provider_resolves_explicit_server_script(monkeypatch, tmp_path) -> None:
    script = tmp_path / "server" / "out" / "index.js"
    script.parent.mkdir(parents=True)
    script.write_text("// stub\n", encoding="utf-8")

    monkeypatch.delenv("MATLAB_EXTENSION_PATH", raising=False)
    monkeypatch.setattr("solidlsp.language_servers.matlab_language_server.shutil.which", lambda name: "/usr/bin/node")
    monkeypatch.setattr(MatlabLanguageServer.DependencyProvider, "_check_node_version", staticmethod(lambda _path: None))

    provider = MatlabLanguageServer.DependencyProvider(
        SolidLSPSettings.CustomLSSettings({"server_script": str(script)}),
        str(tmp_path / "ls-resources"),
    )
    assert provider.create_launch_command() == ["/usr/bin/node", os.path.normpath(str(script)), "--stdio"]

    # Verify leading tilde expansion
    home = tmp_path / "home"
    tilde_script = home / "matlab-ls" / "out" / "index.js"
    tilde_script.parent.mkdir(parents=True)
    tilde_script.write_text("// stub\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))

    tilde_provider = MatlabLanguageServer.DependencyProvider(
        SolidLSPSettings.CustomLSSettings({"server_script": "~/matlab-ls/out/index.js"}),
        str(tmp_path / "ls-resources"),
    )
    assert tilde_provider.create_launch_command() == ["/usr/bin/node", os.path.normpath(str(tilde_script)), "--stdio"]


def test_matlab_dependency_provider_enforces_minimum_node_version(monkeypatch, tmp_path) -> None:
    import subprocess
    from types import SimpleNamespace

    script = tmp_path / "out" / "index.js"
    script.parent.mkdir(parents=True)
    script.write_text("// stub\n", encoding="utf-8")
    monkeypatch.setattr("solidlsp.language_servers.matlab_language_server.shutil.which", lambda name: "/usr/bin/node")

    provider = MatlabLanguageServer.DependencyProvider(
        SolidLSPSettings.CustomLSSettings({"server_script": str(script)}),
        str(tmp_path / "ls-resources"),
    )

    for accepted in ("v26.0.0\n", "26.13.1\n", "v28.1.0-rc.1\n"):
        monkeypatch.setattr(
            "solidlsp.language_servers.matlab_language_server.subprocess.run",
            lambda *args, _out=accepted, **kwargs: SimpleNamespace(stdout=_out),
        )
        assert provider.create_launch_command() == ["/usr/bin/node", os.path.normpath(str(script)), "--stdio"]

    for rejected in ("v22.12.0\n", "v25.99.99\n", "v18.20.8\n", "not-a-version\n", ""):
        monkeypatch.setattr(
            "solidlsp.language_servers.matlab_language_server.subprocess.run",
            lambda *args, _out=rejected, **kwargs: SimpleNamespace(stdout=_out),
        )
        with pytest.raises(RuntimeError, match=r"requires Node\.js >= 26\.0\.0"):
            provider.create_launch_command()

    def _failing_run(*args: Any, **kwargs: Any) -> Any:
        raise subprocess.CalledProcessError(returncode=1, cmd=args[0])

    monkeypatch.setattr("solidlsp.language_servers.matlab_language_server.subprocess.run", _failing_run)
    with pytest.raises(RuntimeError, match="Failed to determine Node.js version"):
        provider.create_launch_command()


def test_matlab_dependency_provider_rejects_invalid_and_obsolete_settings(monkeypatch, tmp_path) -> None:
    valid_script = tmp_path / "out" / "index.js"
    valid_script.parent.mkdir(parents=True)
    valid_script.write_text("// stub\n", encoding="utf-8")
    script_dir = tmp_path / "server_dir"
    script_dir.mkdir()

    # Even if legacy env var or VS Code stock extension directory exists, missing server_script must fail
    home = tmp_path / "home"
    (home / ".vscode" / "extensions" / "mathworks.language-matlab-1.3.16").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("MATLAB_EXTENSION_PATH", str(tmp_path))

    from solidlsp.language_servers import matlab_language_server as mls_mod

    # Disable pinned default archive so missing-setting validation is exercised directly
    monkeypatch.setattr(mls_mod, "DEFAULT_SERVER_ARCHIVE_URL", None)
    monkeypatch.setattr(mls_mod, "DEFAULT_SERVER_ARCHIVE_SHA256", None)

    # Validation must fail BEFORE checking Node.js so configuration errors are reported directly
    monkeypatch.setattr("solidlsp.language_servers.matlab_language_server.shutil.which", lambda _name: None)

    invalid_cases: list[tuple[Any, str]] = [
        ({}, r"server_script.*serena_config\.yml.*matlab_quickstart\.md"),
        ({"server_script": ""}, "server_script"),
        ({"server_script": "   "}, "server_script"),
        ({"server_script": 123}, "server_script"),
        ({"server_script": "out/index.js"}, "absolute path"),
        ({"server_script": str(tmp_path / "missing" / "index.js")}, "does not exist"),
        ({"server_script": str(script_dir)}, "must be a file"),
        ({"matlab_extension_version": "1.3.9"}, "Obsolete MATLAB setting 'matlab_extension_version'"),
        ({"matlab_extension_version": None, "server_script": str(valid_script)}, "Obsolete MATLAB setting 'matlab_extension_version'"),
        ({"ls_path": str(valid_script), "server_script": str(valid_script)}, "Unsupported MATLAB setting"),
        ({"extension_path": str(tmp_path), "server_script": str(valid_script)}, "Unsupported MATLAB setting"),
        ({"matlab_extension_path": str(tmp_path), "server_script": str(valid_script)}, "Unsupported MATLAB setting"),
        ({"server_script": str(valid_script), "index_workspace": "false"}, "index_workspace must be a boolean"),
        ({"server_script": str(valid_script), "index_workspace": None}, "index_workspace must be a boolean"),
        ({"server_script": str(valid_script), "index_workspace": 1}, "index_workspace must be a boolean"),
        ({"server_script": str(valid_script), "matlab_path": ""}, "matlab_path must be a non-empty string"),
        ({"server_script": str(valid_script), "matlab_path": 42}, "matlab_path must be a non-empty string"),
        ({"server_script": str(valid_script), "initializationOptions": ["bad"]}, "initializationOptions must be a mapping"),
        ("not-a-mapping", "must be a mapping"),
    ]

    for raw_settings, match_text in invalid_cases:
        provider = MatlabLanguageServer.DependencyProvider(
            SolidLSPSettings.CustomLSSettings(raw_settings),
            str(tmp_path / "ls-resources"),
        )
        with pytest.raises(ValueError, match=match_text):
            provider.create_launch_command()

    # Valid script still checks Node.js availability
    ok_provider = MatlabLanguageServer.DependencyProvider(
        SolidLSPSettings.CustomLSSettings({"server_script": str(valid_script)}),
        str(tmp_path / "ls-resources"),
    )
    with pytest.raises(RuntimeError, match="Node.js"):
        ok_provider.create_launch_command()


def test_matlab_verified_server_archive_installation_and_fail_closed_validation(monkeypatch, tmp_path) -> None:
    import hashlib
    import io
    import json
    import shutil
    import tarfile
    import zipfile
    from pathlib import Path

    from solidlsp.language_servers import matlab_language_server as mls_mod

    def _make_tar_gz(dest: Path, files: dict[str, bytes], *, symlink_entry: tuple[str, str] | None = None) -> str:
        with tarfile.open(dest, "w:gz") as tf:
            for name, payload in files.items():
                info = tarfile.TarInfo(name=name)
                info.size = len(payload)
                tf.addfile(info, io.BytesIO(payload))
            if symlink_entry is not None:
                link_name, link_target = symlink_entry
                sym = tarfile.TarInfo(name=link_name)
                sym.type = tarfile.SYMTYPE
                sym.linkname = link_target
                tf.addfile(sym)
        return hashlib.sha256(dest.read_bytes()).hexdigest()

    def _make_zip(dest: Path, files: dict[str, bytes], *, symlink_entry: str | None = None) -> str:
        with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for name, payload in files.items():
                zf.writestr(name, payload)
            if symlink_entry is not None:
                zi = zipfile.ZipInfo(symlink_entry)
                zi.external_attr = 0o120777 << 16
                zf.writestr(zi, "target")
        return hashlib.sha256(dest.read_bytes()).hexdigest()

    valid_files = {
        "release-manifest.json": json.dumps(
            {"protocolVersion": MATLAB_ANALYSIS_PROTOCOL_VERSION, "entryScript": "out/index.js", "externals": ["chokidar"]}
        ).encode("utf-8"),
        "out/index.js": b"// verified server entry\n",
        "matlab/initmatlabls.m": b"function initmatlabls()\nend\n",
        "node_modules/chokidar/package.json": b'{"name": "chokidar"}\n',
        "node_modules/chokidar/index.js": b"module.exports = {};\n",
    }

    tar_archive = tmp_path / "mls-v56.tar.gz"
    tar_sha = _make_tar_gz(tar_archive, valid_files)
    zip_archive = tmp_path / "mls-v56.zip"
    zip_sha = _make_zip(zip_archive, valid_files)

    # Stub node lookup + version check so create_launch_command returns the resolved command
    monkeypatch.setattr(
        "solidlsp.language_servers.matlab_language_server.shutil.which", lambda name: "/usr/bin/node" if name == "node" else None
    )
    monkeypatch.setattr(MatlabLanguageServer.DependencyProvider, "_check_node_version", staticmethod(lambda _path: None))

    # 1. Local .tar.gz verified install
    resources_dir = tmp_path / "ls-resources"
    tar_provider = MatlabLanguageServer.DependencyProvider(
        SolidLSPSettings.CustomLSSettings({"server_archive": str(tar_archive), "server_archive_sha256": tar_sha.upper()}),
        str(resources_dir),
    )
    tar_cmd = tar_provider.create_launch_command()
    assert tar_cmd[0] == "/usr/bin/node" and tar_cmd[2] == "--stdio"
    installed_tar_entry = Path(tar_cmd[1])
    assert installed_tar_entry.is_file()
    assert (installed_tar_entry.parent.parent / "matlab" / "initmatlabls.m").is_file()
    assert (installed_tar_entry.parent.parent / "node_modules" / "chokidar" / "index.js").is_file()

    # 2. Local .zip verified install
    zip_provider = MatlabLanguageServer.DependencyProvider(
        SolidLSPSettings.CustomLSSettings({"server_archive": str(zip_archive), "server_archive_sha256": zip_sha}),
        str(resources_dir),
    )
    zip_cmd = zip_provider.create_launch_command()
    assert Path(zip_cmd[1]).is_file()
    assert zip_cmd[1] != tar_cmd[1]

    # 3. HTTPS verified download caches across invocations and forwards allowed_hosts + expected_sha256 + max_bytes
    download_calls: list[tuple[str, str | None, tuple[str, ...] | None, int | None]] = []

    def _fake_download(
        url: str,
        target_path: str,
        expected_sha256: str | None = None,
        allowed_hosts=None,
        max_bytes: int | None = None,
    ) -> None:
        download_calls.append((url, expected_sha256, tuple(allowed_hosts) if allowed_hosts is not None else None, max_bytes))
        shutil.copyfile(tar_archive, target_path)

    monkeypatch.setattr(mls_mod.FileUtils, "download_file_verified", staticmethod(_fake_download))
    https_resources = tmp_path / "https-resources"
    https_url = "https://artifacts.example.com/matlab-language-server-v56-1.3.17.tar.gz"
    https_provider = MatlabLanguageServer.DependencyProvider(
        SolidLSPSettings.CustomLSSettings(
            {
                "server_archive": https_url,
                "server_archive_sha256": tar_sha,
                "server_archive_allowed_hosts": ["artifacts.example.com"],
            }
        ),
        str(https_resources),
    )
    first_cmd = https_provider.create_launch_command()
    second_cmd = https_provider.create_launch_command()
    assert first_cmd == second_cmd
    assert len(download_calls) == 1
    assert download_calls[0] == (
        https_url,
        tar_sha,
        ("artifacts.example.com",),
        MatlabLanguageServer.DependencyProvider._MAX_ARCHIVE_EXTRACTED_BYTES,
    )

    # 4. Production default archive pin is populated and zero-config download uses it when settings are empty
    assert mls_mod.DEFAULT_SERVER_ARCHIVE_URL is not None
    assert mls_mod.DEFAULT_SERVER_ARCHIVE_URL.startswith(
        "https://github.com/etabrail/MATLAB-language-server/releases/download/protocol-v56.3/"
    )
    assert mls_mod.DEFAULT_SERVER_ARCHIVE_SHA256 is not None and len(mls_mod.DEFAULT_SERVER_ARCHIVE_SHA256) == 64

    default_resources = tmp_path / "default-resources"
    default_url = "https://github.com/etabrail/MATLAB-language-server/releases/download/v56/matlab-language-server-v56-1.3.17.tar.gz"
    monkeypatch.setattr(mls_mod, "DEFAULT_SERVER_ARCHIVE_URL", default_url)
    monkeypatch.setattr(mls_mod, "DEFAULT_SERVER_ARCHIVE_SHA256", tar_sha)
    default_provider = MatlabLanguageServer.DependencyProvider(
        SolidLSPSettings.CustomLSSettings({}),
        str(default_resources),
    )
    default_cmd = default_provider.create_launch_command()
    assert Path(default_cmd[1]).is_file()
    assert len(download_calls) == 2
    assert download_calls[1] == (
        default_url,
        tar_sha,
        mls_mod.DEFAULT_SERVER_ARCHIVE_ALLOWED_HOSTS,
        MatlabLanguageServer.DependencyProvider._MAX_ARCHIVE_EXTRACTED_BYTES,
    )

    # Reset defaults before negative tests
    monkeypatch.setattr(mls_mod, "DEFAULT_SERVER_ARCHIVE_URL", None)
    monkeypatch.setattr(mls_mod, "DEFAULT_SERVER_ARCHIVE_SHA256", None)

    # 5. Fail-closed setting validations
    bad_settings: list[tuple[dict[str, Any], type[Exception], str]] = [
        (
            {"server_script": str(installed_tar_entry), "server_archive": str(tar_archive), "server_archive_sha256": tar_sha},
            ValueError,
            "not both",
        ),
        (
            {"server_script": str(installed_tar_entry), "server_archive_sha256": tar_sha},
            ValueError,
            "not both",
        ),
        ({"server_archive": str(tar_archive)}, ValueError, "64-character hexadecimal"),
        ({"server_archive": str(tar_archive), "server_archive_sha256": "not-hex"}, ValueError, "64-character hexadecimal"),
        ({"server_archive": "http://example.com/a.tar.gz", "server_archive_sha256": tar_sha}, ValueError, "https://"),
        ({"server_archive": "relative/a.tar.gz", "server_archive_sha256": tar_sha}, ValueError, "must be absolute"),
        ({"server_archive": str(tmp_path / "missing.tar.gz"), "server_archive_sha256": tar_sha}, ValueError, "does not exist"),
        (
            {"server_archive": str(tar_archive), "server_archive_sha256": tar_sha, "server_archive_allowed_hosts": []},
            ValueError,
            "non-empty list",
        ),
        ({"server_archive": str(tar_archive), "server_archive_sha256": "0" * 64}, SolidLSPException, "Checksum verification failed"),
    ]
    bad_ext = tmp_path / "mls.rar"
    bad_ext.write_bytes(b"rar")
    bad_settings.append(
        ({"server_archive": str(bad_ext), "server_archive_sha256": "a" * 64}, ValueError, "Unsupported MATLAB server archive format")
    )

    for settings_dict, exc_type, match_text in bad_settings:
        prov = MatlabLanguageServer.DependencyProvider(
            SolidLSPSettings.CustomLSSettings(settings_dict),
            str(tmp_path / "bad-resources"),
        )
        with pytest.raises(exc_type, match=match_text):
            prov.create_launch_command()

    # 6. Fail-closed archive content validations: wrong protocol, missing matlab helpers, traversal, tar symlink, zip symlink
    wrong_proto_tar = tmp_path / "wrong-proto.tar.gz"
    wrong_proto_sha = _make_tar_gz(
        wrong_proto_tar,
        {**valid_files, "release-manifest.json": json.dumps({"protocolVersion": 55, "entryScript": "out/index.js"}).encode("utf-8")},
    )
    missing_matlab_tar = tmp_path / "no-matlab.tar.gz"
    missing_matlab_sha = _make_tar_gz(
        missing_matlab_tar,
        {k: v for k, v in valid_files.items() if not k.startswith("matlab/")},
    )
    missing_external_tar = tmp_path / "no-chokidar.tar.gz"
    missing_external_sha = _make_tar_gz(
        missing_external_tar,
        {k: v for k, v in valid_files.items() if not k.startswith("node_modules/chokidar/")},
    )
    traversal_tar = tmp_path / "traversal.tar.gz"
    traversal_sha = _make_tar_gz(traversal_tar, {**valid_files, "../escape.js": b"bad"})
    symlink_tar = tmp_path / "symlink.tar.gz"
    symlink_tar_sha = _make_tar_gz(symlink_tar, valid_files, symlink_entry=("out/link.js", "/etc/passwd"))
    symlink_zip = tmp_path / "symlink.zip"
    symlink_zip_sha = _make_zip(symlink_zip, valid_files, symlink_entry="out/link.js")
    fifo_zip = tmp_path / "fifo.zip"
    with zipfile.ZipFile(fifo_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, payload in valid_files.items():
            zf.writestr(name, payload)
        zi = zipfile.ZipInfo("out/pipe.js")
        zi.external_attr = 0o010644 << 16
        zf.writestr(zi, "")
    fifo_zip_sha = hashlib.sha256(fifo_zip.read_bytes()).hexdigest()
    dup_tar = tmp_path / "dup.tar.gz"
    with tarfile.open(dup_tar, "w:gz") as tf:
        for name, payload in [*valid_files.items(), ("out/index.js", b"// duplicate\n")]:
            info = tarfile.TarInfo(name=name)
            info.size = len(payload)
            tf.addfile(info, io.BytesIO(payload))
    dup_tar_sha = hashlib.sha256(dup_tar.read_bytes()).hexdigest()
    dir_file_collision_tar = tmp_path / "collision.tar.gz"
    with tarfile.open(dir_file_collision_tar, "w:gz") as tf:
        dir_info = tarfile.TarInfo(name="out/index.js")
        dir_info.type = tarfile.DIRTYPE
        tf.addfile(dir_info)
        for name, payload in valid_files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(payload)
            tf.addfile(info, io.BytesIO(payload))
    dir_file_collision_sha = hashlib.sha256(dir_file_collision_tar.read_bytes()).hexdigest()
    corrupt_tar = tmp_path / "corrupt.tar.gz"
    corrupt_tar.write_bytes(b"not-a-valid-gzip-stream")
    corrupt_tar_sha = hashlib.sha256(corrupt_tar.read_bytes()).hexdigest()

    for bad_archive, bad_sha, match_text in [
        (wrong_proto_tar, wrong_proto_sha, f"exact version {MATLAB_ANALYSIS_PROTOCOL_VERSION}"),
        (missing_matlab_tar, missing_matlab_sha, "missing MATLAB runtime helpers"),
        (missing_external_tar, missing_external_sha, "missing required external runtime package 'chokidar'"),
        (traversal_tar, traversal_sha, "Unsafe archive member path"),
        (symlink_tar, symlink_tar_sha, "Refusing non-regular tar entry"),
        (symlink_zip, symlink_zip_sha, "Refusing symlink zip entry"),
        (fifo_zip, fifo_zip_sha, "Refusing non-regular zip entry"),
        (dup_tar, dup_tar_sha, "Refusing duplicate archive file entry"),
        (dir_file_collision_tar, dir_file_collision_sha, "Refusing archive file colliding with directory"),
        (corrupt_tar, corrupt_tar_sha, "Failed to extract MATLAB server archive"),
    ]:
        prov = MatlabLanguageServer.DependencyProvider(
            SolidLSPSettings.CustomLSSettings({"server_archive": str(bad_archive), "server_archive_sha256": bad_sha}),
            str(tmp_path / "reject-resources"),
        )
        with pytest.raises(SolidLSPException, match=match_text):
            prov.create_launch_command()

    monkeypatch.setattr(MatlabLanguageServer.DependencyProvider, "_MAX_ARCHIVE_MEMBERS", 2)
    capped_prov = MatlabLanguageServer.DependencyProvider(
        SolidLSPSettings.CustomLSSettings({"server_archive": str(tar_archive), "server_archive_sha256": tar_sha}),
        str(tmp_path / "capped-resources"),
    )
    with pytest.raises(SolidLSPException, match="exceeds maximum member count"):
        capped_prov.create_launch_command()


def test_matlab_find_installation_discovers_windows_and_path_installations(monkeypatch, tmp_path) -> None:
    win_root = tmp_path / "MATLAB" / "R2026b"
    (win_root / "bin").mkdir(parents=True)
    matlab_exe = win_root / "bin" / "matlab.exe"
    matlab_exe.touch()

    monkeypatch.delenv("MATLAB_PATH", raising=False)
    monkeypatch.setattr("solidlsp.language_servers.matlab_language_server.platform.system", lambda: "Windows")
    monkeypatch.setattr(
        "solidlsp.language_servers.matlab_language_server.glob.glob",
        lambda pattern: [str(win_root)] if pattern == "C:\\Program Files\\MATLAB\\R*" else [],
    )
    monkeypatch.setattr("solidlsp.language_servers.matlab_language_server.shutil.which", lambda _name: None)
    assert MatlabLanguageServer.DependencyProvider._find_matlab_installation() == str(win_root)

    monkeypatch.setattr("solidlsp.language_servers.matlab_language_server.platform.system", lambda: "Linux")
    monkeypatch.setattr("solidlsp.language_servers.matlab_language_server.glob.glob", lambda _pattern: [])
    monkeypatch.setattr(
        "solidlsp.language_servers.matlab_language_server.shutil.which", lambda name: str(matlab_exe) if name == "matlab" else None
    )
    assert MatlabLanguageServer.DependencyProvider._find_matlab_installation() == str(win_root)

    # An empty or non-directory MATLAB_PATH falls through to PATH discovery.
    monkeypatch.setenv("MATLAB_PATH", "")
    assert MatlabLanguageServer.DependencyProvider._find_matlab_installation() == str(win_root)

    monkeypatch.setattr("solidlsp.language_servers.matlab_language_server.shutil.which", lambda _name: None)
    with pytest.raises(RuntimeError, match="MATLAB installation not found"):
        MatlabLanguageServer.DependencyProvider._find_matlab_installation()


def test_is_matlab_available_uses_server_discovery_and_requires_script_file(monkeypatch, tmp_path) -> None:
    from test.conftest import _is_matlab_available

    script = tmp_path / "out" / "index.js"
    script.parent.mkdir()
    script.write_text("// stub\n", encoding="utf-8")

    monkeypatch.setenv("SERENA_TEST_MATLAB_SERVER_SCRIPT", str(script))
    monkeypatch.setattr(MatlabLanguageServer.DependencyProvider, "_find_matlab_installation", staticmethod(lambda: "C:/MATLAB/R2026b"))
    assert _is_matlab_available() is True

    def _missing() -> str:
        raise RuntimeError("MATLAB installation not found")

    monkeypatch.setattr(MatlabLanguageServer.DependencyProvider, "_find_matlab_installation", staticmethod(_missing))
    assert _is_matlab_available() is False

    monkeypatch.setattr(MatlabLanguageServer.DependencyProvider, "_find_matlab_installation", staticmethod(lambda: "C:/MATLAB/R2026b"))
    monkeypatch.setenv("SERENA_TEST_MATLAB_SERVER_SCRIPT", str(tmp_path / "missing.js"))
    assert _is_matlab_available() is False

    monkeypatch.setenv("SERENA_TEST_MATLAB_SERVER_SCRIPT", str(tmp_path / "out"))
    assert _is_matlab_available() is False

    monkeypatch.delenv("SERENA_TEST_MATLAB_SERVER_SCRIPT")
    assert _is_matlab_available() is False


def test_matlab_client_capabilities_declare_pull_diagnostics() -> None:
    language_server = object.__new__(MatlabLanguageServer)

    initialize_params = language_server._create_base_initialize_params()
    diagnostic_cap = initialize_params["capabilities"]["textDocument"]["diagnostic"]

    assert diagnostic_cap == {"dynamicRegistration": False}


def _make_diagnostics_test_server(authoritative: bool, *, mock_filter: bool = True) -> tuple[MatlabLanguageServer, Mock, Mock]:
    language_server = object.__new__(MatlabLanguageServer)
    wait_mock = Mock(return_value=[])
    server_mock = Mock()
    language_server._is_pull_diagnostics_authoritative = Mock(return_value=authoritative)
    language_server._validate_text_document_diagnostics_request = Mock(return_value="file:///repo/clean.m")
    language_server._get_published_diagnostics_uri = Mock(return_value="file:///repo/clean.m")
    language_server._get_published_diagnostics_generation = Mock(return_value=0)
    language_server._wait_for_relevant_published_diagnostics = wait_mock
    language_server._get_published_diagnostics_wait_timeout = Mock(return_value=2.5)
    if mock_filter:
        language_server._filter_diagnostics = Mock(side_effect=lambda diags, *_args: diags)

    @contextmanager
    def open_file(_relative_path: str):
        yield Mock()

    language_server.open_file = open_file
    language_server.server = server_mock
    return language_server, server_mock, wait_mock


def test_authoritative_empty_pull_diagnostics_skips_published_wait() -> None:
    language_server, server_mock, wait_mock = _make_diagnostics_test_server(authoritative=True)
    server_mock.send.text_document_diagnostic.return_value = {"kind": "full", "items": []}

    result = language_server.request_text_document_diagnostics("clean.m")

    assert result == []
    wait_mock.assert_not_called()


def test_non_authoritative_empty_pull_diagnostics_still_falls_back_to_published() -> None:
    language_server, server_mock, wait_mock = _make_diagnostics_test_server(authoritative=False)
    server_mock.send.text_document_diagnostic.return_value = {"kind": "full", "items": []}

    result = language_server.request_text_document_diagnostics("clean.m")

    assert result == []
    wait_mock.assert_called_once()


def test_authoritative_pull_diagnostics_propagates_analysis_errors() -> None:
    language_server, server_mock, wait_mock = _make_diagnostics_test_server(authoritative=True)
    failure = SolidLSPException("lint failed", cause=LSPError(ErrorCodes.InternalError, "checkcode error"))
    server_mock.send.text_document_diagnostic.side_effect = failure

    with pytest.raises(SolidLSPException) as exc_info:
        language_server.request_text_document_diagnostics("clean.m")

    assert exc_info.value is failure
    wait_mock.assert_not_called()


def test_authoritative_pull_diagnostics_propagates_method_not_found() -> None:
    language_server, server_mock, wait_mock = _make_diagnostics_test_server(authoritative=True)
    failure = SolidLSPException("unsupported", cause=LSPError(ErrorCodes.MethodNotFound, "method not found"))
    server_mock.send.text_document_diagnostic.side_effect = failure

    with pytest.raises(SolidLSPException) as exc_info:
        language_server.request_text_document_diagnostics("clean.m")

    assert exc_info.value is failure
    wait_mock.assert_not_called()


def test_non_authoritative_pull_diagnostics_method_not_found_falls_back_to_published() -> None:
    language_server, server_mock, wait_mock = _make_diagnostics_test_server(authoritative=False)
    published = [
        {
            "uri": "file:///repo/clean.m",
            "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}},
            "severity": 1,
            "message": "Published error",
        }
    ]
    wait_mock.return_value = published
    server_mock.send.text_document_diagnostic.side_effect = SolidLSPException(
        "unsupported", cause=LSPError(ErrorCodes.MethodNotFound, "method not found")
    )

    result = language_server.request_text_document_diagnostics("clean.m")

    assert result == published
    wait_mock.assert_called_once()


@pytest.mark.parametrize("authoritative", [True, False])
@pytest.mark.parametrize("invalid_code", [None, True, False, {"value": "X"}])
def test_pull_diagnostics_with_omitted_optional_fields_and_invalid_code(authoritative: bool, invalid_code: object) -> None:
    language_server, server_mock, wait_mock = _make_diagnostics_test_server(authoritative=authoritative, mock_filter=False)

    item: dict = {
        "range": {"start": {"line": 1, "character": 0}, "end": {"line": 1, "character": 5}},
        "message": "Diagnostic without severity",
    }
    if invalid_code is not None:
        item["code"] = invalid_code

    server_mock.send.text_document_diagnostic.return_value = {"kind": "full", "items": [item]}

    result = language_server.request_text_document_diagnostics("clean.m", min_severity=1)

    assert len(result) == 1
    diag = result[0]
    assert diag["uri"] == "file:///repo/clean.m"
    assert diag["message"] == "Diagnostic without severity"
    assert diag["range"] == item["range"]
    assert "severity" not in diag
    assert "code" not in diag
    assert "source" not in diag
    assert MatlabLanguageServer._filter_diagnostics(result, 0, -1, 1) == result
    wait_mock.assert_not_called()


def test_pull_diagnostics_without_items_raises() -> None:
    language_server, server_mock, _wait_mock = _make_diagnostics_test_server(authoritative=True)
    server_mock.send.text_document_diagnostic.return_value = {"kind": "unchanged", "resultId": "v1"}

    with pytest.raises(SolidLSPException, match="did not include diagnostic items"):
        language_server.request_text_document_diagnostics("clean.m")


@pytest.mark.skipif(os.name != "nt", reason="Windows path separator behavior")
def test_windows_symbol_caches_share_forward_and_backslash_paths(tmp_path: pathlib.Path) -> None:
    from solidlsp.util.cache import RelativePathCache

    language_server = object.__new__(MatlabLanguageServer)
    language_server._raw_document_symbols_cache = RelativePathCache(
        tmp_path / "raw.pkl", "raw document symbol cache", (2, 3), loader=language_server._cache_loader, root_path=str(tmp_path)
    )
    language_server._document_symbols_cache = RelativePathCache(
        tmp_path / "doc.pkl", "document symbol cache", (6, (2, 3)), loader=language_server._cache_loader, root_path=str(tmp_path)
    )
    file_data = Mock(content_hash="content-hash")

    @contextmanager
    def open_file_context(relative_file_path, file_buffer=None, open_in_ls=False):
        yield file_data

    language_server._open_file_context = open_file_context
    raw_symbols = [{"name": "f"}]
    document_symbols = Mock(root_symbols=[{"name": "f"}])
    language_server._request_raw_document_symbols = Mock(return_value=raw_symbols)
    language_server._build_document_symbols_from_raw_symbols = Mock(return_value=document_symbols)

    assert language_server._get_raw_document_symbols("matlab/src/f.m", None) == raw_symbols
    assert language_server._get_raw_document_symbols(r"matlab\src\f.m", None) == raw_symbols
    assert language_server.request_document_symbols("matlab/src/f.m") is document_symbols
    assert language_server.request_document_symbols(r"matlab\src\f.m") is document_symbols

    language_server._request_raw_document_symbols.assert_called_once_with("matlab/src/f.m", file_data=file_data)
    language_server._build_document_symbols_from_raw_symbols.assert_called_once_with("matlab/src/f.m", file_buffer=file_data)
    assert language_server._raw_document_symbols_cache.get_value(r"matlab\src\f.m", "content-hash") == raw_symbols
    assert language_server._document_symbols_cache.get_value(r"matlab\src\f.m", "content-hash") is document_symbols


def test_matlab_client_capabilities_declare_configuration_watchers_and_stale_retry() -> None:
    language_server = object.__new__(MatlabLanguageServer)

    initialize_params = language_server._create_base_initialize_params()
    workspace_caps = initialize_params["capabilities"]["workspace"]
    general_caps = initialize_params["capabilities"]["general"]
    experimental_caps = initialize_params["capabilities"]["experimental"]

    assert workspace_caps["configuration"] is True
    assert workspace_caps["didChangeWatchedFiles"] == {"dynamicRegistration": True}
    assert workspace_caps["workspaceEdit"] == {
        "documentChanges": True,
        "resourceOperations": ["delete", "rename"],
        "failureHandling": "transactional",
    }
    assert experimental_caps == {
        "matlabAnalysisProtocol": {"version": 56},
        "matlabReferenceRuns": True,
        "matlabReferenceEntityRows": True,
    }
    assert general_caps == {
        "staleRequestSupport": {
            "cancel": False,
            "retryOnContentModified": [
                "matlab/validatePlanFreshness",
                "matlab/syncAfterWorkspaceMutation",
                "textDocument/diagnostic",
                "textDocument/prepareTypeHierarchy",
                "typeHierarchy/supertypes",
                "typeHierarchy/subtypes",
            ],
        }
    }


def _start_mock_matlab_server(
    tmp_path: pathlib.Path,
    server_capabilities: dict | None = None,
    *,
    custom_settings: dict | None = None,
    ignored_paths: list[str] | None = None,
) -> tuple[MatlabLanguageServer, Mock, dict]:
    root = tmp_path / "repo"
    root.mkdir(exist_ok=True)

    caps = _valid_protocol_capabilities() if server_capabilities is None else server_capabilities
    server = Mock()
    server.send.initialize.return_value = {"capabilities": caps}
    request_handlers: dict = {}
    server.on_request.side_effect = lambda method, handler: request_handlers.__setitem__(method, handler)

    language_server = object.__new__(MatlabLanguageServer)
    language_server.repository_root_path = str(root)
    language_server._abs_workspace_folders_all = [str(root.resolve())]
    language_server._matlab_path = "matlab"
    language_server.config = LanguageServerConfig(
        ls_id=LanguageServerId.MATLAB,
        ignored_paths=ignored_paths or [],
    )
    language_server._custom_settings = SolidLSPSettings.CustomLSSettings(custom_settings or {})
    language_server.server = server
    language_server.server_started = True
    language_server.server_ready = threading.Event()
    language_server.server_ready.set()
    language_server.open_file_buffers = {}
    language_server._open_file_buffers_lock = threading.Lock()
    language_server._protocol_session = None
    language_server._has_waited_for_cross_file_references = False
    language_server.cache_dir = tmp_path / "cache" / "matlab"
    language_server._persist_caches = True
    language_server._create_initialize_params = Mock(return_value={})

    language_server._register_default_message_handlers()
    language_server._start_server()
    return language_server, server, request_handlers


@pytest.mark.parametrize(
    "sync_cap",
    [
        1,
        2,
        {"openClose": True, "change": 2},
        {"change": 1},
    ],
)
@pytest.mark.parametrize(
    ("custom_settings", "expected_index_workspace"),
    [
        ({}, True),
        ({"index_workspace": True}, True),
        ({"index_workspace": False}, False),
    ],
)
def test_matlab_protocol_handshake_accepts_current_version_and_serves_workspace_configuration(
    tmp_path: pathlib.Path,
    sync_cap: object,
    custom_settings: dict,
    expected_index_workspace: bool,
) -> None:
    ignored_patterns = ["build/", "!build/keep.m", "benchmarks/**"]
    language_server, _server, request_handlers = _start_mock_matlab_server(
        tmp_path,
        _valid_protocol_capabilities(textDocumentSync=sync_cap, hoverProvider={}, documentSymbolProvider={}),
        custom_settings=custom_settings,
        ignored_paths=ignored_patterns,
    )

    assert language_server._is_index_workspace_enabled() is expected_index_workspace
    assert language_server.supports_reference_diagnostics() is expected_index_workspace
    assert language_server.supports_implementation_request_for_server() is expected_index_workspace
    assert language_server.supports_struct_shape_for_server() is expected_index_workspace
    assert language_server.supports_authoritative_symbol_query() is True
    assert language_server._is_pull_diagnostics_authoritative() is True
    assert language_server.include_file_and_section_reference_diagnostics() is True
    assert language_server._get_wait_time_for_cross_file_referencing() == 0.0

    config_response = request_handlers["workspace/configuration"]({"items": [{"section": "MATLAB"}, {"section": "other"}]})
    assert config_response == [
        {
            "installPath": "matlab",
            "matlabConnectionTiming": "onStart",
            "indexWorkspace": expected_index_workspace,
            "prewarmGraphics": False,
            "projectNotifications": False,
            "workspaceIndexSourceBatchSize": 100,
            "telemetry": False,
            "defaultEditor": False,
            "ignoredPaths": ignored_patterns,
            "ignoredPathsBaseUri": (tmp_path / "repo").resolve().as_uri(),
            "indexCacheFolder": str((tmp_path / "cache" / "matlab").resolve()),
        },
        None,
    ]

    # the server must not write to a cache folder which Serena itself considers unsafe
    language_server._persist_caches = False
    assert request_handlers["workspace/configuration"]({"items": [{"section": "MATLAB.indexCacheFolder"}]}) == [None]


@pytest.mark.parametrize(
    ("init_response", "match_text"),
    [
        ("not-a-dict", "expected object"),
        ({}, "missing 'capabilities'"),
        ({"capabilities": {"textDocumentSync": 2}}, "matlabAnalysisProtocol"),
        (
            {
                "capabilities": {
                    "textDocumentSync": 2,
                    "diagnosticProvider": {},
                    "hoverProvider": True,
                    "documentSymbolProvider": True,
                    "experimental": {
                        "matlabDefinition": {"version": 1, "supportsDefinitionStatus": True},
                        "matlabCrossFileReferences": {"version": 1, "supportsReferenceStatus": True},
                    },
                }
            },
            "matlabAnalysisProtocol",
        ),
        *[
            (
                {"capabilities": _valid_protocol_capabilities(experimental={"matlabAnalysisProtocol": {"version": version}})},
                f"expected exact version {MATLAB_ANALYSIS_PROTOCOL_VERSION}",
            )
            for version in (
                *range(1, MATLAB_ANALYSIS_PROTOCOL_VERSION),
                MATLAB_ANALYSIS_PROTOCOL_VERSION + 1,
                True,
                str(MATLAB_ANALYSIS_PROTOCOL_VERSION),
                MATLAB_ANALYSIS_PROTOCOL_VERSION + 0.5,
            )
        ],
        (
            {
                "capabilities": _valid_protocol_capabilities(
                    experimental={"matlabAnalysisProtocol": {"version": MATLAB_ANALYSIS_PROTOCOL_VERSION, "extra": True}}
                )
            },
            "malformed",
        ),
        (
            {"capabilities": _valid_protocol_capabilities(experimental={"matlabAnalysisProtocol": None})},
            "malformed",
        ),
        ({"capabilities": _valid_protocol_capabilities(textDocumentSync=0)}, "textDocumentSync"),
        ({"capabilities": _valid_protocol_capabilities(textDocumentSync=True)}, "textDocumentSync"),
        (
            {"capabilities": _valid_protocol_capabilities(textDocumentSync={"openClose": False, "change": 2})},
            "textDocumentSync",
        ),
        ({"capabilities": _valid_protocol_capabilities(textDocumentSync={"change": 0})}, "textDocumentSync"),
        ({"capabilities": _valid_protocol_capabilities(diagnosticProvider=True)}, "diagnosticProvider"),
        ({"capabilities": _valid_protocol_capabilities(diagnosticProvider=None)}, "diagnosticProvider"),
        ({"capabilities": _valid_protocol_capabilities(hoverProvider=False)}, "hoverProvider"),
        ({"capabilities": _valid_protocol_capabilities(hoverProvider=None)}, "hoverProvider"),
        ({"capabilities": _valid_protocol_capabilities(documentSymbolProvider=False)}, "documentSymbolProvider"),
        ({"capabilities": _valid_protocol_capabilities(documentSymbolProvider=None)}, "documentSymbolProvider"),
    ],
)
def test_matlab_protocol_handshake_rejects_missing_malformed_or_mismatched_capabilities(
    tmp_path: pathlib.Path,
    init_response: object,
    match_text: str,
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    server = Mock()
    server.send.initialize.return_value = init_response

    language_server = object.__new__(MatlabLanguageServer)
    language_server.repository_root_path = str(root)
    language_server._abs_workspace_folders_all = [str(root)]
    language_server._matlab_path = "matlab"
    language_server._custom_settings = SolidLSPSettings.CustomLSSettings({})
    language_server.server = server
    language_server.server_ready = threading.Event()
    language_server._protocol_session = None
    language_server._create_initialize_params = Mock(return_value={})

    with pytest.raises(SolidLSPException, match=match_text):
        language_server._start_server()

    assert language_server._protocol_session is None
    assert not language_server.server_ready.is_set()
    server.notify.initialized.assert_not_called()


@pytest.mark.parametrize("is_running", [True, False])
def test_matlab_start_failure_stops_process_and_clears_readiness(tmp_path: pathlib.Path, is_running: bool) -> None:
    root = tmp_path / "repo"
    root.mkdir()

    notification_handlers: dict[str, Any] = {}
    server = Mock()
    server.is_running.return_value = is_running
    server.on_notification.side_effect = lambda method, handler: notification_handlers.__setitem__(method, handler)

    def initialize_with_early_ready_log(_params: dict) -> dict:
        # Early MVM log before protocol validation completes must not leave server_ready set
        notification_handlers["window/logMessage"]({"message": "MVM attach success"})
        return {"capabilities": {"textDocumentSync": 2}}

    server.send.initialize.side_effect = initialize_with_early_ready_log

    language_server = object.__new__(MatlabLanguageServer)
    language_server.ls_id = LanguageServerId.MATLAB
    language_server.repository_root_path = str(root)
    language_server._abs_workspace_folders_all = [str(root)]
    language_server._matlab_path = "matlab"
    language_server._custom_settings = SolidLSPSettings.CustomLSSettings({})
    language_server.server = server
    language_server._progress = Mock()
    language_server.server_started = False
    language_server.server_ready = threading.Event()
    language_server._protocol_session = None
    language_server._create_initialize_params = Mock(return_value={})

    with pytest.raises(SolidLSPException, match="matlabAnalysisProtocol"):
        language_server.start()

    if is_running:
        server.stop.assert_called_once()
    else:
        server.stop.assert_not_called()
    assert language_server.server_started is False
    assert language_server._protocol_session is None
    assert not language_server.server_ready.is_set()


def test_matlab_stop_clears_protocol_session_and_blocks_custom_requests(tmp_path: pathlib.Path) -> None:
    ls, server, _handlers = _start_mock_matlab_server(tmp_path)
    ls.open_file_buffers = {}

    from solidlsp.ls import SymbolQuery, SymbolQueryAllSelector

    # Direct standard workspace/symbol bypass fails closed even while running
    with pytest.raises(SolidLSPException, match="request_symbol_query"):
        ls.request_workspace_symbol("foo")

    (pathlib.Path(ls.repository_root_path) / "foo.m").write_bytes(b"function foo()\nend\n")
    cast(Any, ls).is_ignored_path = Mock(return_value=False)
    named_target = ls.get_authoritative_navigation().bind_name_target("foo.m", "/foo")
    field_target = BoundPositionTarget(source=named_target.source, position=NavigationPosition(line=0, character=0))
    ls.stop()

    assert ls.server_started is False
    assert ls._protocol_session is None
    assert not ls.server_ready.is_set()
    assert ls.supports_reference_diagnostics() is False
    assert ls.supports_implementation_request_for_server() is False
    assert ls.supports_struct_shape_for_server() is False
    assert ls.supports_authoritative_symbol_query() is False

    token_plan = MutationPlan(
        workspace_edit={"documentChanges": []},
        plan_token=MutationPlanToken(plan_id="p1", edit_digest="a" * 64),
    )
    ws_query = SymbolQuery(scope_kind="workspace", selector=SymbolQueryAllSelector())

    for call in (
        lambda: ls.request_definition_with_status("foo.m", 0, 0),
        lambda: ls.request_references("foo.m", 0, 0),
        lambda: ls.request_references_with_status("foo.m", 0, 0),
        lambda: ls.request_implementation_with_status("foo.m", 0, 0),
        lambda: ls.request_field_path_usages_with_status(field_target),
        lambda: ls.request_struct_shape_with_status(field_target, site_mode="sampled"),
        lambda: ls.get_authoritative_navigation().resolve_outgoing_calls(named_target),
        lambda: ls.request_symbol_query(ws_query),
        lambda: ls.get_authoritative_mutations(),
        lambda: ls.validate_plan_freshness(token_plan),
        lambda: ls.sync_after_workspace_mutation([]),
    ):
        with pytest.raises(SolidLSPException, match="Language Server not started"):
            call()

    # Started server without validated protocol session also fails closed
    ls.server_started = True
    with pytest.raises(SolidLSPException, match="protocol session is not ready"):
        ls.request_symbol_query(ws_query)

    server.send_request.assert_not_called()


def _setup_refs_with_status_server(
    tmp_path: pathlib.Path,
    *,
    index_workspace: bool = True,
    ignored_paths: list[str] | None = None,
    reference_runs: bool = False,
    entity_rows: bool = False,
) -> tuple[MatlabLanguageServer, Mock, pathlib.Path]:
    caps = _valid_protocol_capabilities()
    if reference_runs:
        caps["experimental"]["matlabReferenceRuns"] = True
    if entity_rows:
        caps["experimental"]["matlabReferenceEntityRows"] = True
    language_server, server, _handlers = _start_mock_matlab_server(
        tmp_path,
        caps,
        custom_settings={"index_workspace": index_workspace},
        ignored_paths=ignored_paths,
    )
    root = tmp_path / "repo"

    @contextmanager
    def open_file(_relative_path: str):
        yield Mock()

    ls_any = cast(Any, language_server)
    ls_any.open_file = open_file
    ls_any.is_ignored_path = Mock(side_effect=lambda rel_path, **_kwargs: str(rel_path).replace("\\", "/").startswith("ignored/"))
    return language_server, server, root


def _v6_closed_source(file_path: pathlib.Path) -> dict[str, Any]:
    import hashlib

    raw = file_path.read_bytes() if file_path.exists() else b""
    return {
        "uri": file_path.as_uri(),
        "lifecycleState": "closed",
        "rawByteSha256": hashlib.sha256(raw).hexdigest(),
    }


def _v6_symbol_entity(
    eid: str,
    file_path: pathlib.Path,
    name: str,
    *,
    kind: int = 12,
    rng: dict[str, Any] | None = None,
    sel_rng: dict[str, Any] | None = None,
) -> dict[str, Any]:
    r = rng or {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 3}}
    sr = sel_rng or r
    return {
        "id": eid,
        "entityKind": "symbol",
        "name": name,
        "namePath": name,
        "containerName": "",
        "symbolKind": kind,
        "range": r,
        "selectionRange": sr,
    }


def _reference_site(owner_id: str, line: int = 0, *, role: str = "identifier") -> dict[str, Any]:
    return {
        "span": {"start": {"line": line, "character": 0}, "end": {"line": line, "character": 3}},
        "role": role,
        "ownerId": owner_id,
    }


def test_matlab_references_with_status_complete_partial_and_unsupported(tmp_path: pathlib.Path) -> None:
    language_server, server, root = _setup_refs_with_status_server(tmp_path)
    target = root / "foo.m"
    caller = root / "caller.m"
    target.write_bytes(b"function foo()\nend\n")
    caller.write_bytes(b"foo();\nfoo();\n")
    target_src_rec = _v6_closed_source(target)
    caller_src_rec = _v6_closed_source(caller)

    # multiple sites share the caller revision, and the target has no sites
    server.send_request.return_value = {
        "outcome": "analyzed",
        "limitations": [],
        "targetEntityId": "e0",
        "symbolScope": "workspace",
        "files": [
            {
                "revision": caller_src_rec,
                "entities": [
                    _v6_symbol_entity(
                        "e1", caller, "caller", rng={"start": {"line": 0, "character": 0}, "end": {"line": 1, "character": 6}}
                    )
                ],
                "sites": [_reference_site("e1", 0), _reference_site("e1", 1)],
            },
            {"revision": target_src_rec, "entities": [_v6_symbol_entity("e0", target, "foo")], "sites": []},
        ],
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedCandidates": [],
    }
    res = language_server.request_references_with_status("foo.m", 0, 9)
    assert res.coverage.status == "complete"
    assert res.coverage.reason is None
    assert res.coverage.symbol_scope == "workspace"
    assert [(loc["relativePath"], loc["range"]["start"]["line"]) for loc in res.locations] == [("caller.m", 0), ("caller.m", 1)]
    assert res.coverage.dropped_locations == ()
    server.send_request.assert_called_once_with(
        "matlab/referencesWithStatus",
        {
            "target": {
                "kind": "position",
                "source": target_src_rec,
                "position": {"line": 0, "character": 9},
            },
            "includeDeclaration": False,
            "includeImports": True,
        },
    )

    # Partial response with structured diagnostics
    broken = root / "broken.m"
    huge = root / "huge.m"
    server.send_request.return_value = {
        "outcome": "analyzed",
        "limitations": [],
        "targetEntityId": "e0",
        "symbolScope": "workspace",
        "files": [{"revision": target_src_rec, "entities": [_v6_symbol_entity("e0", target, "foo")], "sites": []}],
        "failedFiles": [broken.as_uri()],
        "skippedFiles": [huge.as_uri()],
        "unresolvedCandidates": [
            {
                "uri": caller.as_uri(),
                "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 3}},
                "expression": "foo",
                "causeCode": "unverified_reference",
            }
        ],
    }
    partial_res = language_server.request_references_with_status("foo.m", 0, 9)
    assert partial_res.coverage.status == "partial"
    assert partial_res.coverage.coverage_causes == ("failed_files", "skipped_files", "unresolved_candidates")
    assert partial_res.coverage.failed_files == ("broken.m",)
    assert partial_res.coverage.skipped_files == ("huge.m",)
    assert partial_res.coverage.unresolved_candidates == (
        NavigationUnresolvedCandidate(
            uri=caller.as_uri(),
            relative_path="caller.m",
            range=NavigationRange(start=NavigationPosition(line=0, character=0), end=NavigationPosition(line=0, character=3)),
            expression="foo",
            cause_code="unverified_reference",
            reason="MATLAB could not verify the reference.",
        ),
    )

    server.send_request.return_value = {
        "outcome": "analyzed",
        "limitations": [],
        "targetEntityId": "e0",
        "symbolScope": "workspace",
        "files": [{"revision": target_src_rec, "entities": [_v6_symbol_entity("e0", target, "foo")], "sites": []}],
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedCandidates": [
            {
                "uri": caller.as_uri(),
                "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 3}},
                "expression": "foo",
                "causeCode": "inheritance",
            }
        ],
    }
    inheritance_res = language_server.request_references_with_status("foo.m", 0, 9)
    (inheritance_candidate,) = inheritance_res.coverage.unresolved_candidates
    assert inheritance_candidate.cause_code == "inheritance"
    assert inheritance_candidate.reason == "MATLAB could not verify an inherited reference."

    # Unsupported response (target-verified)
    server.send_request.return_value = {
        "outcome": "unsupported",
        "targetEntityId": "e0",
        "symbolScope": "class",
        "reason": "Untyped instance member reference resolution is unsupported.",
        "files": [{"revision": target_src_rec, "entities": [_v6_symbol_entity("e0", target, "foo")], "sites": []}],
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedCandidates": [],
    }
    unsupported_res = language_server.request_references_with_status("foo.m", 0, 9)
    assert unsupported_res.coverage.status == "unsupported"
    assert unsupported_res.coverage.symbol_scope == "class"
    assert "Untyped instance member" in (unsupported_res.coverage.reason or "")

    # unsupported search without a selected target
    server.send_request.return_value = {
        "outcome": "unsupported",
        "reason": "Cannot resolve target.",
        "files": [],
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedCandidates": [],
    }
    unresolved = language_server.request_references_with_status("foo.m", 0, 9)
    assert unresolved.coverage.status == "unsupported"
    assert unresolved.coverage.reason == "Cannot resolve target."
    assert unresolved.locations == []


def test_matlab_reference_groups_require_exact_target_and_owner_coverage_before_admission(tmp_path: pathlib.Path) -> None:
    language_server, server, root = _setup_refs_with_status_server(tmp_path)
    target = root / "foo.m"
    target.write_bytes(b"function foo()\nend\n")
    caller = root / "ignored" / "caller.m"
    caller.parent.mkdir()
    caller.write_bytes(b"foo();\n")

    target_group = {"revision": _v6_closed_source(target), "entities": [_v6_symbol_entity("e0", target, "foo")], "sites": []}
    caller_group = {
        "revision": _v6_closed_source(caller),
        "entities": [_v6_symbol_entity("e1", caller, "caller")],
        "sites": [_reference_site("e1")],
    }
    legacy_site = {
        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 3}},
        "source": "identifier",
        "isDeclaration": False,
        "owner": {"kind": "entity", "entityId": "e1"},
    }
    missing_role_site = {
        "span": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 3}},
        "ownerId": "e1",
    }
    missing_owner_site = {
        "span": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 3}},
        "role": "identifier",
    }
    both_owners_site = {**_reference_site("e1"), "ownerIssue": "ambiguous_callable"}
    legacy_owner_reason_site = {
        "span": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 3}},
        "role": "identifier",
        "ownerReason": "Legacy free-text owner reason.",
    }
    invalid_owner_issue_site = {
        "span": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 3}},
        "role": "identifier",
        "ownerIssue": "not_a_valid_issue",
    }
    for files in (
        [caller_group],
        [target_group, caller_group, caller_group],
        [target_group, {**caller_group, "sites": [_reference_site("e0")]}],
        [target_group, {**caller_group, "sites": [{**_reference_site("e1"), "uri": caller.as_uri()}]}],
        [target_group, caller_group, {"revision": _v6_closed_source(root / "unused.m"), "entities": [], "sites": []}],
        # v53, v55, mixed, missing/invalid-role, and duplicate-range sites are protocol errors even in an ignored file
        [target_group, {**caller_group, "sites": [legacy_site]}],
        [target_group, {**caller_group, "sites": [{**_reference_site("e1"), "source": "identifier", "isDeclaration": False}]}],
        [target_group, {**caller_group, "sites": [{**_reference_site("e1"), "isDeclaration": False}]}],
        [target_group, {**caller_group, "sites": [{**_reference_site("e1"), "source": "identifier"}]}],
        [target_group, {**caller_group, "sites": [missing_role_site]}],
        [target_group, {**caller_group, "sites": [missing_owner_site]}],
        [target_group, {**caller_group, "sites": [both_owners_site]}],
        [target_group, {**caller_group, "sites": [legacy_owner_reason_site]}],
        [target_group, {**caller_group, "sites": [invalid_owner_issue_site]}],
        [target_group, {**caller_group, "sites": [_reference_site("e1", role="other")]}],
        [target_group, {**caller_group, "sites": [_reference_site("e1"), _reference_site("e1")]}],
    ):
        server.send_request.return_value = {
            "outcome": "analyzed",
            "limitations": [],
            "targetEntityId": "e0",
            "symbolScope": "workspace",
            "files": files,
            "failedFiles": [],
            "skippedFiles": [],
            "unresolvedCandidates": [],
        }
        with pytest.raises(SolidLSPException, match="Invalid matlab/referencesWithStatus response"):
            language_server.request_references_with_status("foo.m", 0, 9)


def test_reference_admission_preserves_order_and_rechecks_files_between_requests(tmp_path: pathlib.Path) -> None:
    language_server, server, root = _setup_refs_with_status_server(tmp_path)
    target = root / "foo.m"
    target.write_bytes(b"function foo()\nend\n")
    callers = [root / f"caller {i}.m" for i in reversed(range(130))]
    callers[31] = root / "ignored" / "excluded.m"
    callers[31].parent.mkdir()
    for caller in callers:
        caller.write_bytes(b"foo();\n")

    # retain the server's order across ignored and missing files
    groups = [{"revision": _v6_closed_source(target), "entities": [_v6_symbol_entity("target", target, "foo")], "sites": []}]
    for i, caller in enumerate(callers):
        owner = f"e{i}"
        groups.append(
            {
                "revision": _v6_closed_source(caller),
                "entities": [_v6_symbol_entity(owner, caller, f"caller{i}")],
                "sites": [_reference_site(owner)],
            }
        )
    server.send_request.return_value = {
        "outcome": "analyzed",
        "limitations": [],
        "targetEntityId": "target",
        "symbolScope": "workspace",
        "files": groups,
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedCandidates": [],
    }

    # restore the first missing file and remove another before the second response
    for i in (96, 3):
        callers[i].unlink()
        result = language_server.request_references_with_status("foo.m", 0, 9)
        assert result.coverage.status == "partial"
        assert [loc["relativePath"] for loc in result.locations] == [p.name for p in callers if p not in (callers[31], callers[i])]
        reasons = [drop.reason for drop in result.coverage.dropped_locations]
        assert reasons == (["ignored_path", "nonexistent_path"] if i > 31 else ["nonexistent_path", "ignored_path"])
        callers[i].write_bytes(b"foo();\n")


def test_matlab_references_with_status_dropped_locations_downgrade_complete_to_partial(tmp_path: pathlib.Path) -> None:
    language_server, server, root = _setup_refs_with_status_server(tmp_path)
    target = root / "foo.m"
    target.write_bytes(b"function foo()\nend\n")
    valid = root / "valid.m"
    valid.write_bytes(b"foo();\n")
    ignored = root / "ignored" / "skip.m"
    ignored.parent.mkdir(parents=True)
    ignored.write_bytes(b"foo();\nfoo();\n")
    outside = tmp_path / "external" / "outside.m"
    outside.parent.mkdir(parents=True)
    outside.write_bytes(b"foo();\n")
    missing = root / "missing.m"

    server.send_request.return_value = {
        "outcome": "analyzed",
        "limitations": [],
        "targetEntityId": "e0",
        "symbolScope": "workspace",
        "files": [
            {"revision": _v6_closed_source(target), "entities": [_v6_symbol_entity("e0", target, "foo")], "sites": []},
            {"revision": _v6_closed_source(valid), "entities": [_v6_symbol_entity("e1", valid, "valid")], "sites": [_reference_site("e1")]},
            {
                "revision": _v6_closed_source(ignored),
                "entities": [_v6_symbol_entity("e2", ignored, "skip")],
                "sites": [_reference_site("e2"), _reference_site("e2", 1)],
            },
            {
                "revision": _v6_closed_source(outside),
                "entities": [_v6_symbol_entity("e3", outside, "outside")],
                "sites": [_reference_site("e3")],
            },
            {
                "revision": _v6_closed_source(missing),
                "entities": [_v6_symbol_entity("e4", missing, "missing")],
                "sites": [_reference_site("e4")],
            },
        ],
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedCandidates": [],
    }

    res = language_server.request_references_with_status("foo.m", 0, 9)

    assert res.coverage.status == "partial"
    assert len(res.locations) == 1
    assert res.locations[0]["relativePath"] == "valid.m"
    assert {d.reason for d in res.coverage.dropped_locations} == {
        "ignored_path",
        "outside_repository",
        "nonexistent_path",
    }
    assert len(res.coverage.dropped_locations) == 4


@pytest.mark.parametrize(
    "bad_payload",
    [
        None,
        [],
        {"outcome": "analyzed"},
        {"locations": [], "status": "complete", "symbolScope": "workspace"},
        {"locations": "not-a-list", "status": "complete"},
        {
            "outcome": "unknown",
            "limitations": [],
            "files": [],
            "failedFiles": [],
            "skippedFiles": [],
            "unresolvedCandidates": [],
        },
        {
            "outcome": "analyzed",
            "limitations": [],
            "targetEntityId": "e0",
            "symbolScope": "invalid",
            "files": [],
            "failedFiles": [],
            "skippedFiles": [],
            "unresolvedCandidates": [],
        },
        {
            "outcome": "analyzed",
            "limitations": [],
            "targetEntityId": "e0",
            "symbolScope": "workspace",
            "files": [],
            "failedFiles": [123],
            "skippedFiles": [],
            "unresolvedCandidates": [],
        },
        {
            "outcome": "analyzed",
            "limitations": [],
            "targetEntityId": "e0",
            "symbolScope": "workspace",
            "files": [],
            "failedFiles": [],
            "skippedFiles": [],
            "unresolvedCandidates": [{"uri": "file:///a.m"}],
        },
        {
            "outcome": "analyzed",
            "limitations": [],
            "targetEntityId": "e0",
            "symbolScope": "workspace",
            "files": [],
            "failedFiles": [],
            "skippedFiles": [],
            "unresolvedCandidates": [
                {
                    "uri": "file:///a.m",
                    "range": {"start": {"line": -1, "character": 0}, "end": {"line": 0, "character": 1}},
                    "expression": "foo",
                    "causeCode": "unverified_reference",
                }
            ],
        },
        # v40 candidate without causeCode, replaced script_execution code, and mixed cause/causeCode are rejected
        {
            "outcome": "analyzed",
            "limitations": [],
            "targetEntityId": "e0",
            "symbolScope": "workspace",
            "files": [],
            "failedFiles": [],
            "skippedFiles": [],
            "unresolvedCandidates": [
                {
                    "uri": "file:///a.m",
                    "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 3}},
                    "expression": "foo",
                }
            ],
        },
        {
            "outcome": "analyzed",
            "limitations": [],
            "targetEntityId": "e0",
            "symbolScope": "workspace",
            "files": [],
            "failedFiles": [],
            "skippedFiles": [],
            "unresolvedCandidates": [
                {
                    "uri": "file:///a.m",
                    "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 3}},
                    "expression": "foo",
                    "causeCode": "script_execution",
                }
            ],
        },
        {
            "outcome": "analyzed",
            "limitations": [],
            "targetEntityId": "e0",
            "symbolScope": "workspace",
            "files": [],
            "failedFiles": [],
            "skippedFiles": [],
            "unresolvedCandidates": [
                {
                    "uri": "file:///a.m",
                    "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 3}},
                    "expression": "foo",
                    "cause": "unverified_reference",
                    "causeCode": "unverified_reference",
                }
            ],
        },
        # Unreferenced entity / broken closure
        {
            "outcome": "unsupported",
            "reason": "x",
            "files": [
                {
                    "revision": {"uri": "file:///workspace/foo.m", "lifecycleState": "closed", "rawByteSha256": "0" * 64},
                    "entities": [{"id": "e0"}],
                    "sites": [],
                }
            ],
            "failedFiles": [],
            "skippedFiles": [],
            "unresolvedCandidates": [],
        },
        # Non-file URI in a revision
        {
            "outcome": "analyzed",
            "limitations": [],
            "targetEntityId": "e0",
            "symbolScope": "workspace",
            "files": [
                {
                    "revision": {"uri": "untitled:Untitled-1.m", "lifecycleState": "closed", "rawByteSha256": "0" * 64},
                    "entities": [],
                    "sites": [],
                }
            ],
            "failedFiles": [],
            "skippedFiles": [],
            "unresolvedCandidates": [],
        },
    ],
)
def test_matlab_references_with_status_malformed_payload_raises(tmp_path: pathlib.Path, bad_payload: object) -> None:
    language_server, server, root = _setup_refs_with_status_server(tmp_path)
    (root / "foo.m").write_bytes(b"function foo()\nend\n")
    server.send_request.return_value = bad_payload

    with pytest.raises(SolidLSPException, match="Invalid matlab/referencesWithStatus response"):
        language_server.request_references_with_status("foo.m", 0, 9)


def test_matlab_references_with_status_enforces_path_policy_and_sanitizes_reasons(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import dataclasses

    from solidlsp.language_servers import matlab_language_server as mls_mod

    server_caps: dict[str, Any] = _valid_protocol_capabilities(textDocumentSync=1, referencesProvider=True)
    sibling = tmp_path / "sibling_pkg"
    sibling.mkdir()
    (sibling / "ignored").mkdir()
    sibling_valid = sibling / "ext_caller.m"
    sibling_valid.write_text("foo();\n", encoding="utf-8")
    sibling_ignored = sibling / "ignored" / "secret.m"
    sibling_ignored.write_text("foo();\n", encoding="utf-8")

    # Use real SolidLanguageServer.is_ignored_path (not the lambda mock) with ignored_paths=["ignored/**"]
    language_server, server, _handlers = _start_mock_matlab_server(
        tmp_path,
        server_caps,
        custom_settings={"index_workspace": True},
        ignored_paths=["ignored/**"],
    )
    language_server.config = dataclasses.replace(language_server.config, is_project_trusted=False)
    import pathspec

    language_server.ls_id = LanguageServerId.MATLAB
    language_server._ignore_spec = pathspec.PathSpec.from_lines(pathspec.patterns.GitWildMatchPattern, ["ignored/**"])
    root = tmp_path / "repo"
    language_server._abs_workspace_folders_all = [str(root.resolve()), str(sibling.resolve())]

    @contextmanager
    def open_file(_relative_path: str):
        yield Mock()

    cast(Any, language_server).open_file = open_file

    target = root / "foo.m"
    target.write_bytes(b"function foo()\nend\n")
    caller = root / "condCaller.m"
    caller.write_bytes(b"sharedFn();\n")
    linked = root / "linked_caller.m"
    linked.write_bytes(b"sharedFn();\n")
    ignored_existing = root / "ignored" / "hidden.m"
    ignored_existing.parent.mkdir(parents=True)
    ignored_existing.write_bytes(b"sharedFn();\n")
    ignored_missing = root / "ignored" / "missing.m"
    outside = tmp_path / "outside" / "secret.m"
    outside.parent.mkdir(parents=True)
    outside.write_bytes(b"sharedFn();\n")
    broken_in_repo = root / "broken.m"

    monkeypatch.setattr(mls_mod, "is_symlink_or_junction", lambda p: str(p).endswith("linked_caller.m"))

    rng = {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 8}}

    # 1. Mixed allowed + disallowed candidates, failed/skipped files, and UNC/opaque/untitled URIs
    server.send_request.return_value = {
        "outcome": "analyzed",
        "limitations": [],
        "targetEntityId": "e0",
        "symbolScope": "workspace",
        "files": [{"revision": _v6_closed_source(target), "entities": [_v6_symbol_entity("e0", target, "foo")], "sites": []}],
        "failedFiles": [
            broken_in_repo.as_uri(),
            ignored_missing.as_uri(),  # non-existent file inside ignored dir must still be ignored
            sibling_ignored.as_uri(),  # same-drive additional workspace folder anchored ignore
            outside.as_uri(),
            "file:c:\\outside\\opaque.m",
            "file://evil-host/share/remote.m",
            "untitled:Untitled-1.m",
        ],
        "skippedFiles": [
            sibling_valid.as_uri(),
            linked.as_uri(),  # untrusted symlink must be dropped as outside_repository
        ],
        "unresolvedCandidates": [
            {
                "uri": caller.as_uri(),
                "range": rng,
                "expression": "sharedFn",
                "causeCode": "script_effects_unverified",
            },
            {
                "uri": linked.as_uri(),
                "range": rng,
                "expression": "secretLinked",
                "causeCode": "unverified_reference",
            },
            {
                "uri": ignored_existing.as_uri(),
                "range": rng,
                "expression": "secretIgnored",
                "causeCode": "script_variable_conflict",
            },
            {
                "uri": outside.as_uri(),
                "range": rng,
                "expression": "secretOutside",
                "causeCode": "unverified_reference",
            },
            {
                "uri": "file://evil-host/share/unc.m",
                "range": rng,
                "expression": "secretUnc",
                "causeCode": "unverified_reference",
            },
        ],
    }

    res = language_server.request_references_with_status("foo.m", 0, 9)
    assert res.coverage.status == "partial"
    assert res.coverage.failed_files == ("broken.m",)
    assert res.coverage.skipped_files == (os.path.join("..", "sibling_pkg", "ext_caller.m"),)
    assert len(res.coverage.unresolved_candidates) == 1
    retained = res.coverage.unresolved_candidates[0]
    assert retained.relative_path == "condCaller.m"
    assert retained.expression == "sharedFn"
    assert retained.cause_code == "script_effects_unverified"
    assert retained.reason == "MATLAB resolved the script but could not verify its effects."

    # report rejected diagnostics separately from reference occurrences
    assert res.coverage.coverage_causes == ("failed_files", "skipped_files", "unresolved_candidates")
    assert res.coverage.dropped_locations == ()
    assert len(res.coverage.dropped_diagnostics) == 11
    assert {d.kind for d in res.coverage.dropped_diagnostics} == {"failed_files", "skipped_files", "unresolved_candidates"}
    assert {"ignored_path", "outside_repository", "invalid_item"} <= {d.reason for d in res.coverage.dropped_diagnostics}

    # preserve the same normalized paths and drop counts in the symbol view
    symbols = language_server.request_referencing_symbols_with_status("foo.m", 0, 9)
    assert symbols.coverage == res.coverage

    # preserve independent causes when every diagnostic is filtered out
    server.send_request.return_value = {
        "outcome": "analyzed",
        "limitations": ["workspace_discovery"],
        "targetEntityId": "e0",
        "symbolScope": "workspace",
        "files": [{"revision": _v6_closed_source(target), "entities": [_v6_symbol_entity("e0", target, "foo")], "sites": []}],
        "failedFiles": [outside.as_uri()],
        "skippedFiles": [],
        "unresolvedCandidates": [
            {
                "uri": ignored_existing.as_uri(),
                "range": rng,
                "expression": "hiddenExpr",
                "causeCode": "conditional_import",
            }
        ],
    }
    res_all_dropped = language_server.request_references_with_status("foo.m", 0, 9)
    assert res_all_dropped.coverage.status == "partial"
    assert res_all_dropped.coverage.unresolved_candidates == ()
    assert res_all_dropped.coverage.failed_files == ()
    assert res_all_dropped.coverage.coverage_causes == ("failed_files", "unresolved_candidates", "workspace_discovery")
    assert res_all_dropped.coverage.dropped_locations == ()
    assert {(d.kind, d.reason) for d in res_all_dropped.coverage.dropped_diagnostics} == {
        ("failed_files", "outside_repository"),
        ("unresolved_candidates", "ignored_path"),
    }


def test_matlab_request_references_delegates_to_references_with_status(tmp_path: pathlib.Path) -> None:
    language_server, server, root = _setup_refs_with_status_server(tmp_path)
    target = root / "foo.m"
    caller = root / "caller.m"
    target.write_bytes(b"function foo()\nend\n")
    caller.write_bytes(b"foo();\n")
    server.send_request.return_value = {
        "outcome": "analyzed",
        "limitations": [],
        "targetEntityId": "e0",
        "symbolScope": "workspace",
        "files": [
            {
                "revision": _v6_closed_source(caller),
                "entities": [_v6_symbol_entity("e1", caller, "caller")],
                "sites": [_reference_site("e1")],
            },
            {"revision": _v6_closed_source(target), "entities": [_v6_symbol_entity("e0", target, "foo")], "sites": []},
        ],
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedCandidates": [],
    }

    locations = language_server.request_references("foo.m", 0, 9)

    assert len(locations) == 1
    assert locations[0]["relativePath"] == "caller.m"
    server.send_request.assert_called_once()
    server.send.references.assert_not_called()


def test_matlab_references_with_status_disabled_index_workspace_returns_unsupported(tmp_path: pathlib.Path) -> None:
    language_server, server, root = _setup_refs_with_status_server(tmp_path, index_workspace=False)
    (root / "foo.m").write_text("function foo()\nend\n", encoding="utf-8")

    res = language_server.request_references_with_status("foo.m", 0, 9)

    assert res.coverage.status == "unsupported"
    assert res.locations == []
    assert "index_workspace" in (res.coverage.reason or "")
    assert language_server.request_references("foo.m", 0, 9) == []
    server.send_request.assert_not_called()
    server.send.references.assert_not_called()


def _setup_impl_with_status_server(
    tmp_path: pathlib.Path,
    *,
    index_workspace: bool = True,
    ignored_paths: list[str] | None = None,
) -> tuple[MatlabLanguageServer, Mock, pathlib.Path]:
    language_server, server, _handlers = _start_mock_matlab_server(
        tmp_path,
        _valid_protocol_capabilities(),
        custom_settings={"index_workspace": index_workspace},
        ignored_paths=ignored_paths,
    )
    root = tmp_path / "repo"

    @contextmanager
    def open_file(_relative_path: str):
        yield Mock()

    ls_any = cast(Any, language_server)
    ls_any.open_file = open_file
    ls_any.is_ignored_path = Mock(side_effect=lambda rel_path, **_kwargs: str(rel_path).replace("\\", "/").startswith("ignored/"))
    return language_server, server, root


@pytest.mark.parametrize(("index_workspace", "expected_supported"), [(True, True), (False, False)])
def test_matlab_implementation_support_tracks_index_workspace(
    tmp_path: pathlib.Path,
    index_workspace: bool,
    expected_supported: bool,
) -> None:
    assert MatlabLanguageServer.supports_implementation_request() is True

    language_server, _server, _handlers = _start_mock_matlab_server(
        tmp_path,
        _valid_protocol_capabilities(),
        custom_settings={"index_workspace": index_workspace},
    )
    assert language_server.supports_implementation_request_for_server() is expected_supported


def _make_v7_class_entity(
    eid: str,
    file_path: pathlib.Path,
    class_name: str,
    *,
    body_end_line: int = 1,
    body_end_char: int = 3,
    sel_start_char: int = 9,
) -> dict[str, Any]:
    return {
        "id": eid,
        "entityKind": "symbol",
        "name": class_name,
        "namePath": class_name,
        "containerName": "",
        "symbolKind": 5,
        "range": {"start": {"line": 0, "character": 0}, "end": {"line": body_end_line, "character": body_end_char}},
        "selectionRange": {
            "start": {"line": 0, "character": sel_start_char},
            "end": {"line": 0, "character": sel_start_char + len(class_name)},
        },
        "qualifiedName": class_name,
        "declarationRole": "definition",
    }


def _make_closed_source_record(file_path: pathlib.Path) -> dict[str, Any]:
    import hashlib

    return {
        "uri": file_path.as_uri(),
        "lifecycleState": "closed",
        "rawByteSha256": hashlib.sha256(file_path.read_bytes()).hexdigest(),
    }


@pytest.mark.parametrize("operation", ["references", "implementations"])
def test_matlab_navigation_derives_coverage_before_filtering(tmp_path: pathlib.Path, operation: str) -> None:
    """Derive coverage from all evidence, including diagnostics hidden by project rules."""
    ls, server, root = _setup_refs_with_status_server(tmp_path)
    base = root / "Base.m"
    base.write_bytes(b"classdef Base\nend\n")
    ignored = root / "ignored" / "large.m"
    ignored.parent.mkdir()
    ignored.write_bytes(b"function large()\nend\n")
    nav = ls.get_authoritative_navigation()
    target = nav.bind_name_target("Base.m", "Base")
    response: dict[str, Any] = {
        "outcome": "analyzed",
        "limitations": ["release_unavailable"],
        "failedFiles": [],
        "skippedFiles": [ignored.as_uri()],
    }
    if operation == "references":
        resolve = nav.resolve_references
        response.update(
            targetEntityId="base",
            symbolScope="workspace",
            files=[
                {
                    "revision": _make_closed_source_record(base),
                    "entities": [_make_v7_class_entity("base", base, "Base")],
                    "sites": [],
                }
            ],
            unresolvedCandidates=[],
        )
        invalid_limit = "unverified_implementation"
    else:
        resolve = nav.resolve_implementations
        response.update(
            target={"kind": "entity", "entityId": "base"},
            implementationIds=[],
            files=[{"revision": _make_closed_source_record(base), "entities": [_make_v7_class_entity("base", base, "Base")]}],
            unresolvedSuperclasses=[],
            cycles=[],
        )
        invalid_limit = "unresolved_owners"

    # preserve the global warning even when the skipped file is hidden
    server.send_request.return_value = response
    coverage = resolve(target).coverage
    assert coverage.status == "partial"
    assert coverage.coverage_causes == ("release_unavailable", "skipped_files")
    assert coverage.skipped_files == ()
    assert coverage.dropped_locations == ()
    assert [(d.kind, d.reason) for d in coverage.dropped_diagnostics] == [("skipped_files", "ignored_path")]

    # reject mixed protocol versions, derived causes and unsupported limitations
    for changes in (
        {"status": "partial"},
        {"coverageCauses": ["skipped_files", "release_unavailable"]},
        {"limitations": "release_unavailable"},
        {"limitations": ["release_unavailable", "release_unavailable"]},
        {"limitations": ["unknown"]},
        {"limitations": ["skipped_files"]},
        {"limitations": [invalid_limit]},
        {"reason": "Rejected file"},
    ):
        server.send_request.return_value = {**response, **changes}
        with pytest.raises(SolidLSPException, match="Invalid matlab/"):
            resolve(target)

    # preserve unsupported status and diagnostic counts when the same skipped file is hidden
    fields = {key: value for key, value in response.items() if key not in {"limitations", "outcome"}}
    server.send_request.return_value = {**fields, "outcome": "unsupported", "reason": "Unsupported target."}
    details = resolve(target).coverage
    assert details.status == "unsupported"
    assert details.reason == "Unsupported target."
    assert details.coverage_causes == ()
    assert details.dropped_diagnostics == coverage.dropped_diagnostics

    # require the outcome-specific fields and reject a status-based response
    for envelope in (
        {"outcome": "analyzed"},
        {"outcome": "unsupported"},
        {"outcome": "unsupported", "reason": "Unsupported target.", "limitations": []},
        {"status": "partial", "coverageCauses": ["skipped_files"]},
    ):
        server.send_request.return_value = {**fields, **envelope}
        with pytest.raises(SolidLSPException, match="Invalid matlab/"):
            resolve(target)


@pytest.mark.parametrize(("reference_runs", "entity_rows"), [(False, False), (True, False), (True, True)])
def test_matlab_recursive_reference_returns_the_owner_body_for_each_revision(
    tmp_path: pathlib.Path, reference_runs: bool, entity_rows: bool
) -> None:
    """A recursive call has the selected function as its physical owner."""
    ls, server, root = _setup_refs_with_status_server(tmp_path, reference_runs=reference_runs, entity_rows=entity_rows)
    nav = ls.get_authoritative_navigation()
    path = root / "foo.m"
    entity = _v6_symbol_entity(
        "e0",
        path,
        "foo",
        rng={"start": {"line": 0, "character": 0}, "end": {"line": 4, "character": 3}},
        sel_rng={"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 12}},
    )
    row = ["e0", "symbol", "foo", "foo", "", 12, None, None, None, 0, 0, 4, 3, 0, 9, 0, 12]

    # reuse the response ID after an edit to the selected function
    for step, column in ((1, 0), (2, 0), (3, 4)):
        body = f"function foo(n)\nif n > 0\n{' ' * column}foo(n - {step});\nend\nend"
        if reference_runs:
            records = {"runs": [{"spans": [2, column, 2, column + 3], "ownerId": "e0", "role": "identifier"}]}
        else:
            site = _reference_site("e0", 2)
            site["span"]["start"]["character"] = column
            site["span"]["end"]["character"] = column + 3
            records = {"sites": [site]}
        path.write_text(body, encoding="utf-8")
        target = nav.bind_name_target("foo.m", "/foo")
        server.send_request.return_value = {
            "outcome": "analyzed",
            "limitations": [],
            "targetEntityId": "e0",
            "symbolScope": "workspace",
            "files": [{"revision": _v6_closed_source(path), "entities": [row if entity_rows else entity], **records}],
            "failedFiles": [],
            "skippedFiles": [],
            "unresolvedCandidates": [],
        }

        result = nav.resolve_references(target, include_body=True)
        (call,) = result.occurrences
        assert result.target is not None and call.owner is not None
        assert (call.range.start.character, call.range.end.character) == (column, column + 3)
        assert call.owner.source_snapshot == result.target.source_snapshot == target.source
        assert call.owner.body is not None and call.owner.body.get_text() == body


def test_matlab_reference_rows_follow_the_current_owner_and_selection(tmp_path: pathlib.Path) -> None:
    """Keep response IDs local when the owner changes during an edit."""
    ls, server, root = _setup_refs_with_status_server(tmp_path, reference_runs=True, entity_rows=True)
    nav = ls.get_authoritative_navigation()
    target = root / "foo.m"
    target.write_bytes(b"function foo()\nend\n")
    bound = nav.bind_name_target("foo.m", "/foo")
    caller = root / "caller.m"
    caller.write_bytes(b"function caller()\nfoo();\nend\n")
    target_row = ["e0", "symbol", "foo", "foo", "", 12, None, None, "definition", 0, 0, 1, 3, 0, 9, 0, 12]
    owner = ["e1", "symbol", "caller", "caller", "", 12, None, None, "definition", 0, 0, 2, 3, 0, 9, 0, 15]
    run = {"role": "identifier", "ownerId": "e1", "spans": [1, 0, 1, 3]}
    server.send_request.return_value = {
        "outcome": "analyzed",
        "limitations": [],
        "targetEntityId": "e0",
        "symbolScope": "workspace",
        "files": [
            {"revision": _v6_closed_source(target), "entities": [target_row], "runs": []},
            {"revision": _v6_closed_source(caller), "entities": [owner], "runs": [run]},
        ],
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedCandidates": [],
    }
    (first,) = nav.resolve_references(bound).occurrences
    assert first.owner and first.owner.name == "caller"

    # the next response uses the same ID for the local function
    caller.write_bytes(b"function caller()\nend\nfunction other()\nfoo();\nend\n")
    server.send_request.return_value["files"][1]["revision"] = _v6_closed_source(caller)
    owner[:] = ["e1", "symbol", "other", "other", "", 12, None, None, "definition", 2, 0, 4, 3, 2, 9, 2, 14]
    run["spans"] = [3, 0, 3, 3]
    (second,) = nav.resolve_references(bound).occurrences
    assert second.owner and second.owner.name == "other"
    assert (second.owner.selection_range.start.line, second.owner.selection_range.end.character) == (2, 14)
    assert first.owner.name == "caller"


def test_matlab_reference_runs_bind_each_revision_and_preserve_owner_issues(tmp_path: pathlib.Path) -> None:
    """Keep identical coordinates local to each file and preserve unresolved references."""
    ls, server, root = _setup_refs_with_status_server(tmp_path, reference_runs=True)
    target = root / "foo.m"
    target.write_bytes(b"function foo()\nend\n")
    nav = ls.get_authoritative_navigation()
    bound = nav.bind_name_target("foo.m", "/foo")
    groups: list[dict[str, Any]] = [
        {"revision": _v6_closed_source(target), "entities": [_v6_symbol_entity("e0", target, "foo")], "runs": []},
    ]
    for name in ("first", "second"):
        path = root / f"{name}.m"
        path.write_bytes(b"foo();\nfoo();\n")
        groups.append(
            {
                "revision": _v6_closed_source(path),
                "entities": [],
                "runs": [{"spans": [0, 0, 0, 3, 1, 0, 1, 3], "role": "identifier", "ownerIssue": "ambiguous_callable"}],
            }
        )
    server.send_request.return_value = {
        "outcome": "analyzed",
        "limitations": [],
        "targetEntityId": "e0",
        "symbolScope": "workspace",
        "files": groups,
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedCandidates": [],
    }
    result = nav.resolve_references(bound)
    assert result.coverage.unresolved_owners == result.occurrences
    assert [(site.relative_path, site.range.start.line, site.unresolved_owner_issue) for site in result.occurrences] == [
        (name, line, "ambiguous_callable") for name in ("first.m", "second.m") for line in (0, 1)
    ]

    # check the negotiated format and range contract before project filtering
    run = groups[1]["runs"][0]
    for spans in ([], [0, 0, 0], [False, 0, 0, 3, 1, 0, 1, 3], [1, 0, 0, 3], [0, 0, 0, 3, 0, 0, 0, 3]):
        groups[1]["runs"] = [{**run, "spans": spans}]
        with pytest.raises(SolidLSPException, match="Invalid matlab/referencesWithStatus response"):
            nav.resolve_references(bound)


@pytest.mark.parametrize("plus", ["+", "%2B", "%2b"])
def test_matlab_source_table_preserves_spelling_and_keys_across_folders(tmp_path: pathlib.Path, plus: str) -> None:
    from solidlsp.language_servers.matlab_sources import MatlabSourceTable

    root = tmp_path / "Model \u00e9"
    files = [
        root / "+package" / "MixedCase.m",
        root / "+package" / "Next.m",
        root / "+package" / "+sub" / "calc.m",
        root / "+package" / "+Other" / "calc.m",
        root / "+Tools" / "+sub" / "testRun.m",
        root / "plain" / "calc.m",
        root / "Next.m",
        root / "other name.m",
    ]
    records = [_v6_closed_source(file) for file in files]
    for record in records:
        record["uri"] = record["uri"].replace("%2B", plus)
        if os.name == "nt":
            record["uri"] = record["uri"].replace(tmp_path.drive, tmp_path.drive.replace(":", "%3A"))

    for _ in range(2):
        table = MatlabSourceTable(records, "matlab/referencesWithStatus")
        for file, record in zip(files, records, strict=True):
            uri = record["uri"]
            assert table.record(uri).path == str(file)
            assert MatlabSourceTable.checked_file_key(uri) == os.path.normcase(str(file))


def _setup_sibling_references(root: pathlib.Path, server: Mock, count: int) -> list[pathlib.Path]:
    """Set up a reference response with callers in reverse order in one subdirectory."""
    target = root / "foo.m"
    target.write_bytes(b"function foo()\nend\n")
    group = root / "group"
    group.mkdir()
    callers = [group / f"caller{i}.m" for i in reversed(range(count))]
    files: list[dict[str, Any]] = [
        {"revision": _v6_closed_source(target), "entities": [_v6_symbol_entity("target", target, "foo")], "sites": []}
    ]
    for caller in callers:
        caller.write_bytes(b"foo();\n")
        files.append(
            {
                "revision": _v6_closed_source(caller),
                "entities": [_v6_symbol_entity(caller.stem, caller, caller.stem)],
                "sites": [_reference_site(caller.stem)],
            }
        )
    server.send_request.return_value = {
        "outcome": "analyzed",
        "limitations": [],
        "targetEntityId": "target",
        "symbolScope": "workspace",
        "files": files,
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedCandidates": [],
    }
    return callers


@pytest.mark.parametrize("trusted", [True, False])
def test_matlab_sibling_references_follow_project_rules_and_deletions(tmp_path: pathlib.Path, trusted: bool) -> None:
    """Keep wire order and apply file-level ignores and existence checks on each query."""
    from dataclasses import replace

    import pathspec

    ls, server, root = _setup_refs_with_status_server(tmp_path, ignored_paths=["group/caller3.m"])
    ls.config = replace(ls.config, is_project_trusted=trusted)
    ls._ignore_spec = pathspec.PathSpec.from_lines(pathspec.patterns.GitWildMatchPattern, ls.config.ignored_paths)
    del cast(Any, ls).is_ignored_path
    callers = _setup_sibling_references(root, server, 20)
    first = ls.request_references_with_status("foo.m", 0, 9)
    expected = [p.name for p in callers if p.name != "caller3.m"]
    assert [os.path.basename(loc["relativePath"]) for loc in first.locations] == expected
    assert [item.reason for item in first.coverage.dropped_locations] == ["ignored_path"]

    # remove one caller and then most callers while keeping the ignored file
    for missing in (callers[:1], callers[:12]):
        for path in missing:
            path.unlink()
        second = ls.request_references_with_status("foo.m", 0, 9)
        assert [os.path.basename(loc["relativePath"]) for loc in second.locations] == expected[len(missing) :]
        assert sorted(item.reason for item in second.coverage.dropped_locations) == ["ignored_path"] + ["nonexistent_path"] * len(missing)

        # restore every missing file and alternate between two spellings of the first URI
        for path in missing:
            path.write_bytes(b"foo();\n")
        original = callers[0].as_uri()
        escaped = original.replace("/caller", "/%63aller")
        for spelling in (escaped, original, escaped):
            server.send_request.return_value["files"][1]["revision"]["uri"] = spelling
            restored = ls.request_references_with_status("foo.m", 0, 9)
            assert [os.path.basename(loc["relativePath"]) for loc in restored.locations] == expected
            assert [item.reason for item in restored.coverage.dropped_locations] == ["ignored_path"]


def test_matlab_reference_runs_follow_edits_and_admission(tmp_path: pathlib.Path) -> None:
    """Keep each owner and source current across repeated requests and changes in project access."""
    ls, server, root = _setup_refs_with_status_server(tmp_path, reference_runs=True)
    target = root / "foo.m"
    target.write_bytes(b"function foo()\nend\n")
    nav = ls.get_authoritative_navigation()
    bound = nav.bind_name_target("foo.m", "/foo")
    caller = root / "caller.m"
    calls = "foo();\n" * 66
    spans = [n for line in range(1, 67) for n in (line, 0, line, 3)]
    run = {"spans": spans, "role": "identifier", "ownerId": "e1"}
    entity = _v6_symbol_entity(
        "e1",
        caller,
        "caller",
        rng={"start": {"line": 0, "character": 0}, "end": {"line": 67, "character": 3}},
        sel_rng={"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 15}},
    )
    group: dict[str, Any] = {"entities": [entity], "runs": [run]}
    server.send_request.return_value = {
        "outcome": "analyzed",
        "limitations": [],
        "targetEntityId": "e0",
        "symbolScope": "workspace",
        "files": [{"revision": _v6_closed_source(target), "entities": [_v6_symbol_entity("e0", target, "foo")], "runs": []}, group],
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedCandidates": [],
    }

    # change the file without moving any calls or changing the owner ID
    for version in (1, 1, 2):
        body = f"function caller() % {version}\n{calls}end"
        caller.write_text(body, encoding="utf-8")
        group["revision"] = _v6_closed_source(caller)
        result = nav.resolve_references(bound)
        assert [site.range.start.line for site in result.occurrences] == list(range(1, 67))
        source, _ = nav.capture_source_view("caller.m")
        assert all(site.source_snapshot == source and site.owner and site.owner.source_snapshot == source for site in result.occurrences)

    # bind bodies separately and apply project rules on every request
    with_body = nav.resolve_references(bound, include_body=True)
    assert all(site.owner and site.owner.body and site.owner.body.get_text() == body for site in with_body.occurrences)
    plain = nav.resolve_references(bound)
    assert all(site.owner and site.owner.body is None for site in plain.occurrences)
    caller.unlink()
    rejected = nav.resolve_references(bound)
    assert rejected.coverage.status == "partial"
    assert len(rejected.coverage.dropped_locations) == 66
    assert all(item.reason == "nonexistent_path" for item in rejected.coverage.dropped_locations)


def test_matlab_reference_owner_coverage_matches_sites(tmp_path: pathlib.Path) -> None:
    """Distinguish a confirmed occurrence with no resolved owner from an unresolved candidate."""
    ls, server, root = _setup_refs_with_status_server(tmp_path)
    target = root / "foo.m"
    target.write_bytes(b"function foo()\nend\n")
    caller = root / "caller.m"
    caller.write_bytes(b"foo();\n")
    site = {
        "span": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 3}},
        "role": "identifier",
        "ownerIssue": "ambiguous_callable",
    }
    response = {
        "outcome": "analyzed",
        "limitations": [],
        "targetEntityId": "e0",
        "symbolScope": "workspace",
        "files": [
            {"revision": _v6_closed_source(caller), "entities": [], "sites": [site]},
            {"revision": _v6_closed_source(target), "entities": [_v6_symbol_entity("e0", target, "foo")], "sites": []},
        ],
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedCandidates": [],
    }
    server.send_request.return_value = response
    result = ls.request_references_with_status("foo.m", 0, 9)
    assert result.coverage.coverage_causes == ("unresolved_owners",)
    assert [location["relativePath"] for location in result.locations] == ["caller.m"]
    assert result.coverage.unresolved_candidates == ()
    (owner,) = result.coverage.unresolved_owners
    assert (owner.relative_path, owner.range.start.line, owner.unresolved_owner_issue) == ("caller.m", 0, "ambiguous_callable")
    assert owner.unresolved_owner_reason == "Multiple enclosing callable ranges conflict for this reference."
    snapshot, _ = ls.get_authoritative_navigation().capture_source_view("caller.m")
    assert owner.source_snapshot == snapshot
    symbols = ls.request_referencing_symbols_with_status("foo.m", 0, 9)
    assert symbols.coverage == result.coverage

    # keep the cause when project rules hide the only unresolved owner
    ignored = root / "ignored" / "caller.m"
    ignored.parent.mkdir()
    ignored.write_bytes(caller.read_bytes())
    server.send_request.return_value = {
        **response,
        "files": [
            {"revision": _v6_closed_source(ignored), "entities": [], "sites": [site]},
            {"revision": _v6_closed_source(target), "entities": [_v6_symbol_entity("e0", target, "foo")], "sites": []},
        ],
    }
    filtered = ls.request_references_with_status("foo.m", 0, 9)
    assert filtered.coverage.status == "partial"
    assert filtered.coverage.coverage_causes == ("unresolved_owners",)
    assert filtered.coverage.unresolved_owners == ()
    assert [drop.reason for drop in filtered.coverage.dropped_locations] == ["ignored_path"]


@pytest.mark.parametrize("role", ["declaration", "identifier", "import", "metaclass", "string_dispatch", "run_script"])
def test_matlab_reference_sites_decode_single_role(tmp_path: pathlib.Path, role: str) -> None:
    ls, server, root = _setup_refs_with_status_server(tmp_path)
    target = root / "foo.m"
    caller = root / "caller.m"
    target.write_bytes(b"function foo()\nend\n")
    caller.write_bytes(b"foo();\n")
    server.send_request.return_value = {
        "outcome": "analyzed",
        "limitations": [],
        "targetEntityId": "e0",
        "symbolScope": "workspace",
        "files": [
            {
                "revision": _v6_closed_source(caller),
                "entities": [_v6_symbol_entity("e1", caller, "caller")],
                "sites": [_reference_site("e1", role=role)],
            },
            {"revision": _v6_closed_source(target), "entities": [_v6_symbol_entity("e0", target, "foo")], "sites": []},
        ],
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedCandidates": [],
    }
    result = ls.request_references_with_status("foo.m", 0, 9)
    assert result.coverage.status == "complete"
    assert [loc["relativePath"] for loc in result.locations] == ["caller.m"]
    nav = ls.get_authoritative_navigation()
    snap, _ = nav.capture_source_view("foo.m")
    auth_result = nav.resolve_references(BoundPositionTarget(source=snap, position=NavigationPosition(line=0, character=9)))
    (occ,) = auth_result.occurrences
    assert occ.role == role
    assert not hasattr(occ, "source_kind")
    assert not hasattr(occ, "is_declaration")


@pytest.mark.parametrize("operation", ["references", "implementations"])
def test_matlab_named_local_target_matches_requested_file(tmp_path: pathlib.Path, operation: str) -> None:
    language_server, server, root = _setup_refs_with_status_server(tmp_path)
    requested = root / "Base.m"
    other = root / "other" / "Base.m"
    other.parent.mkdir()
    requested.write_bytes(b"classdef Base\nend\n")
    other.write_bytes(b"classdef Base\nend\n% other class\n")
    nav = language_server.get_authoritative_navigation()
    named = nav.bind_name_target("Base.m", "Base")

    payload: dict[str, Any] = {"outcome": "analyzed", "limitations": [], "failedFiles": [], "skippedFiles": []}
    if operation == "references":
        payload.update(targetEntityId="base", symbolScope="workspace", unresolvedCandidates=[])
    else:
        payload.update(target={"kind": "entity", "entityId": "base"}, implementationIds=[], unresolvedSuperclasses=[], cycles=[])

    def resolve_status(target: BoundNameTarget | BoundPositionTarget) -> str:
        if operation == "references":
            return nav.resolve_references(target).coverage.status
        return nav.resolve_implementations(target).coverage.status

    def set_declaration(path: pathlib.Path) -> None:
        entities = [_make_v7_class_entity("base", path, "Base")]
        revision = _make_closed_source_record(path)
        if operation == "references":
            payload["files"] = [{"revision": revision, "entities": entities, "sites": []}]
        else:
            payload["files"] = [{"revision": revision, "entities": entities}]

    # a named selection identifies a physical declaration in the requested file
    server.send_request.return_value = payload
    set_declaration(requested)
    assert resolve_status(named) == "complete"

    # a position can refer to a declaration in another file
    set_declaration(other)
    position = BoundPositionTarget(source=named.source, position=NavigationPosition(line=0, character=9))
    assert resolve_status(position) == "complete"
    with pytest.raises(SolidLSPException, match="named target"):
        resolve_status(named)


def test_matlab_implementations_with_status_complete_partial_unsupported_and_dropped(tmp_path: pathlib.Path) -> None:
    language_server, server, root = _setup_impl_with_status_server(tmp_path)
    base_file = root / "Base.m"
    sub_file = root / "Sub.m"
    broken_file = root / "broken.m"
    huge_file = root / "huge.m"
    ignored_file = root / "ignored" / "IgnoredSub.m"
    ignored_file.parent.mkdir(parents=True)
    base_file.write_text("classdef Base\nend\n", encoding="utf-8")
    sub_file.write_text("classdef Sub < Base\nend\n", encoding="utf-8")
    broken_file.write_text("classdef broken\n", encoding="utf-8")
    huge_file.write_text("classdef huge\nend\n", encoding="utf-8")
    ignored_file.write_text("classdef IgnoredSub < Base\nend\n", encoding="utf-8")

    base_ent = _make_v7_class_entity("ent_base", base_file, "Base")
    sub_ent = _make_v7_class_entity("ent_sub", sub_file, "Sub")
    ignored_ent = _make_v7_class_entity("ent_ignored", ignored_file, "IgnoredSub")
    base_src = _make_closed_source_record(base_file)
    sub_src = _make_closed_source_record(sub_file)
    ignored_src = _make_closed_source_record(ignored_file)

    # 1. Complete response projects selectionRange (not body range) and sends bound v7 target
    server.send_request.return_value = {
        "outcome": "analyzed",
        "limitations": [],
        "target": {"kind": "entity", "entityId": "ent_base"},
        "implementationIds": ["ent_sub"],
        "files": [{"revision": base_src, "entities": [base_ent]}, {"revision": sub_src, "entities": [sub_ent]}],
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedSuperclasses": [],
        "cycles": [],
    }
    res = language_server.request_implementation_with_status("Base.m", 0, 9)
    assert res.coverage.status == "complete"
    assert len(res.locations) == 1
    assert res.locations[0]["relativePath"] == "Sub.m"
    assert res.locations[0]["range"] == sub_ent["selectionRange"]
    assert res.coverage.dropped_locations == ()
    server.send_request.assert_called_once_with(
        "matlab/resolveImplementations",
        {
            "target": {
                "kind": "position",
                "source": base_src,
                "position": {"line": 0, "character": 9},
            }
        },
    )

    # independent limitations can make an implementation lookup partial without file diagnostics
    server.send_request.return_value = {
        **server.send_request.return_value,
        "limitations": ["workspace_discovery", "unverified_implementation"],
    }
    limited = language_server.request_implementation_with_status("Base.m", 0, 9)
    assert limited.coverage.status == "partial"
    assert limited.coverage.coverage_causes == ("unverified_implementation", "workspace_discovery")
    assert limited.locations == res.locations

    # combine unresolved superclasses, file diagnostics and an external cycle
    server.send_request.return_value = {
        "outcome": "analyzed",
        "limitations": [],
        "target": {"kind": "entity", "entityId": "ent_base"},
        "implementationIds": [],
        "files": [{"revision": base_src, "entities": [base_ent]}],
        "failedFiles": [broken_file.as_uri()],
        "skippedFiles": [huge_file.as_uri()],
        "unresolvedSuperclasses": [
            {
                "subclassUri": sub_file.as_uri(),
                "subclassName": "Sub",
                "superclassName": "MissingBase",
                "cause": "not_found",
            }
        ],
        "cycles": [{"classes": ["A", "ExtCycle", "A"], "uris": [base_file.as_uri()]}],
    }
    partial_res = language_server.request_implementation_with_status("Base.m", 0, 9)
    assert partial_res.coverage.status == "partial"
    assert partial_res.coverage.coverage_causes == ("failed_files", "inheritance_cycles", "skipped_files", "unresolved_superclasses")
    assert partial_res.coverage.failed_files == ("broken.m",)
    assert partial_res.coverage.skipped_files == ("huge.m",)
    assert partial_res.coverage.unresolved_superclasses == (
        NavigationUnresolvedSuperclass(
            subclass_uri=sub_file.as_uri(),
            subclass_relative_path="Sub.m",
            subclass_name="Sub",
            superclass_name="MissingBase",
            cause="not_found",
            reason="The superclass could not be found in the workspace or MATLAB class metadata.",
        ),
    )
    assert partial_res.coverage.cycles == (NavigationHierarchyCycle(classes=("A", "ExtCycle", "A"), uris=(base_file.as_uri(),)),)

    # an ignored implementation makes the result partial
    server.send_request.return_value = {
        "outcome": "analyzed",
        "limitations": [],
        "target": {"kind": "entity", "entityId": "ent_base"},
        "implementationIds": ["ent_sub", "ent_ignored"],
        "files": [
            {"revision": base_src, "entities": [base_ent]},
            {"revision": sub_src, "entities": [sub_ent]},
            {"revision": ignored_src, "entities": [ignored_ent]},
        ],
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedSuperclasses": [],
        "cycles": [],
    }
    dropped_res = language_server.request_implementation_with_status("Base.m", 0, 9)
    assert dropped_res.coverage.status == "partial"
    assert len(dropped_res.locations) == 1
    assert dropped_res.locations[0]["relativePath"] == "Sub.m"
    assert len(dropped_res.coverage.dropped_locations) == 1
    assert dropped_res.coverage.dropped_locations[0].reason == "ignored_path"
    assert dropped_res.coverage.dropped_diagnostics == ()

    # 4. Rejected local target (ignored or outside repo) raises ValueError without disclosing outside path
    outside_file = tmp_path / "secret_outside.m"
    outside_file.write_text("classdef secret_outside\nend\n", encoding="utf-8")
    outside_ent = _make_v7_class_entity("ent_out", outside_file, "secret_outside")
    outside_src = _make_closed_source_record(outside_file)
    server.send_request.return_value = {
        "outcome": "analyzed",
        "limitations": [],
        "target": {"kind": "entity", "entityId": "ent_out"},
        "implementationIds": [],
        "files": [{"revision": outside_src, "entities": [outside_ent]}],
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedSuperclasses": [],
        "cycles": [],
    }
    with pytest.raises(ValueError, match="outside-repository path") as exc_info:
        language_server.request_implementation_with_status("Base.m", 0, 9)
    assert "secret_outside" not in str(exc_info.value)

    # 5. External target keeps admitted local workspace implementations
    server.send_request.return_value = {
        "outcome": "analyzed",
        "limitations": [],
        "target": {"kind": "external", "externalTarget": {"origin": "metadata", "qualifiedName": "CustomTestBase", "kind": "class"}},
        "implementationIds": ["ent_sub"],
        "files": [{"revision": sub_src, "entities": [sub_ent]}],
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedSuperclasses": [],
        "cycles": [],
    }
    ext_res = language_server.request_implementation_with_status("Base.m", 0, 9)
    assert ext_res.coverage.status == "complete"
    assert len(ext_res.locations) == 1
    assert ext_res.locations[0]["relativePath"] == "Sub.m"


def test_matlab_implementations_with_status_malformed_payload_raises(tmp_path: pathlib.Path) -> None:
    language_server, server, root = _setup_impl_with_status_server(tmp_path)
    base_file = root / "Base.m"
    sub_file = root / "Sub.m"
    base_file.write_text("classdef Base\nend\n", encoding="utf-8")
    sub_file.write_text("classdef Sub < Base\nend\n", encoding="utf-8")

    base_ent = _make_v7_class_entity("ent_base", base_file, "Base")
    sub_ent = _make_v7_class_entity("ent_sub", sub_file, "Sub")
    binding_ent = {
        "id": "ent_bind",
        "entityKind": "binding",
        "name": "x",
        "namePath": "x",
        "containerName": "",
        "symbolKind": 13,
        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}},
        "selectionRange": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}},
    }
    base_src = _make_closed_source_record(base_file)
    sub_src = _make_closed_source_record(sub_file)

    base_group = {"revision": base_src, "entities": [base_ent]}
    sub_group = {"revision": sub_src, "entities": [sub_ent]}
    binding_group = {"revision": sub_src, "entities": [binding_ent]}
    valid_analyzed = {
        "outcome": "analyzed",
        "limitations": [],
        "target": {"kind": "entity", "entityId": "ent_base"},
        "implementationIds": ["ent_sub"],
        "files": [base_group, sub_group],
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedSuperclasses": [],
        "cycles": [],
    }

    bad_payloads: list[object] = [
        None,
        [],
        # Legacy v6 location-only response rejected fail-closed
        {"locations": [], "status": "complete"},
        {**valid_analyzed, "outcome": "bogus"},
        {**valid_analyzed, "extra": True},
        {**valid_analyzed, "reason": "unexpected reason"},
        {**valid_analyzed, "failedFiles": None},
        # Duplicate or dangling implementationIds
        {**valid_analyzed, "implementationIds": ["ent_sub", "ent_sub"]},
        {**valid_analyzed, "implementationIds": ["missing_id"]},
        # Non-symbol implementation entity (binding forbidden)
        {**valid_analyzed, "implementationIds": ["ent_bind"], "files": [base_group, {"revision": sub_src, "entities": [binding_ent]}]},
        # reject a binding as the target of an analyzed search
        {
            **valid_analyzed,
            "target": {"kind": "entity", "entityId": "ent_bind"},
            "implementationIds": [],
            "files": [binding_group],
        },
        # Unreferenced entity / unreferenced file group
        {**valid_analyzed, "implementationIds": []},
        {**valid_analyzed, "implementationIds": [], "files": [base_group, {"revision": sub_src, "entities": []}]},
        # Unsupported with non-empty implementationIds
        {
            "outcome": "unsupported",
            "reason": "unsupported target",
            "implementationIds": ["ent_sub"],
            "files": [sub_group],
            "failedFiles": [],
            "skippedFiles": [],
            "unresolvedSuperclasses": [],
            "cycles": [],
        },
        # Targetless unsupported with non-empty files
        {
            "outcome": "unsupported",
            "reason": "unsupported target",
            "implementationIds": [],
            "files": [base_group],
            "failedFiles": [],
            "skippedFiles": [],
            "unresolvedSuperclasses": [],
            "cycles": [],
        },
        # Malformed partial diagnostics (including legacy v55 reason and unknown cause)
        {
            "outcome": "analyzed",
            "limitations": [],
            "target": {"kind": "entity", "entityId": "ent_base"},
            "implementationIds": [],
            "files": [base_group],
            "failedFiles": [],
            "skippedFiles": [],
            "unresolvedSuperclasses": [{"subclassUri": sub_file.as_uri()}],
            "cycles": [],
        },
        {
            "outcome": "analyzed",
            "limitations": [],
            "target": {"kind": "entity", "entityId": "ent_base"},
            "implementationIds": [],
            "files": [base_group],
            "failedFiles": [],
            "skippedFiles": [],
            "unresolvedSuperclasses": [
                {
                    "subclassUri": sub_file.as_uri(),
                    "subclassName": "Sub",
                    "superclassName": "MissingBase",
                    "reason": "Legacy v55 prose forbidden in v56",
                }
            ],
            "cycles": [],
        },
        {
            "outcome": "analyzed",
            "limitations": [],
            "target": {"kind": "entity", "entityId": "ent_base"},
            "implementationIds": [],
            "files": [base_group],
            "failedFiles": [],
            "skippedFiles": [],
            "unresolvedSuperclasses": [
                {
                    "subclassUri": sub_file.as_uri(),
                    "subclassName": "Sub",
                    "superclassName": "MissingBase",
                    "cause": "unknown_cause",
                }
            ],
            "cycles": [],
        },
        {
            "outcome": "analyzed",
            "limitations": [],
            "target": {"kind": "entity", "entityId": "ent_base"},
            "implementationIds": [],
            "files": [base_group],
            "failedFiles": [],
            "skippedFiles": [],
            "unresolvedSuperclasses": [
                {
                    "subclassUri": f"{sub_file.as_uri()}?query=1",
                    "subclassName": "Sub",
                    "superclassName": "MissingBase",
                    "cause": "not_found",
                }
            ],
            "cycles": [],
        },
        {
            "outcome": "analyzed",
            "limitations": [],
            "target": {"kind": "entity", "entityId": "ent_base"},
            "implementationIds": [],
            "files": [base_group],
            "failedFiles": [],
            "skippedFiles": [],
            "unresolvedSuperclasses": [
                {
                    "subclassUri": sub_file.as_uri(),
                    "subclassName": "   ",
                    "superclassName": "MissingBase",
                    "cause": "not_found",
                }
            ],
            "cycles": [],
        },
        {
            "outcome": "analyzed",
            "limitations": [],
            "target": {"kind": "entity", "entityId": "ent_base"},
            "implementationIds": [],
            "files": [base_group],
            "failedFiles": [],
            "skippedFiles": [],
            "unresolvedSuperclasses": [
                {
                    "subclassUri": sub_file.as_uri(),
                    "subclassName": "Sub",
                    "superclassName": "MissingBase",
                    "cause": "not_found",
                },
                {
                    "subclassUri": sub_file.as_uri(),
                    "subclassName": "Sub",
                    "superclassName": "MissingBase",
                    "cause": "not_found",
                },
            ],
            "cycles": [],
        },
        {
            "outcome": "analyzed",
            "limitations": [],
            "target": {"kind": "entity", "entityId": "ent_base"},
            "implementationIds": [],
            "files": [base_group],
            "failedFiles": [],
            "skippedFiles": [],
            "unresolvedSuperclasses": [],
            "cycles": [{"classes": [], "uris": []}],
        },
    ]

    for bad_payload in bad_payloads:
        server.send_request.return_value = bad_payload
        with pytest.raises(SolidLSPException, match="Invalid matlab/resolveImplementations response"):
            language_server.request_implementation_with_status("Base.m", 0, 9)


def test_matlab_implementations_with_status_fails_closed_when_index_workspace_disabled(tmp_path: pathlib.Path) -> None:
    language_server, server, root = _setup_impl_with_status_server(tmp_path, index_workspace=False)
    (root / "Base.m").write_text("classdef Base\nend\n", encoding="utf-8")

    res = language_server.request_implementation_with_status("Base.m", 0, 9)
    assert res.coverage.status == "unsupported"
    assert res.locations == []
    assert "index_workspace" in (res.coverage.reason or "")
    server.send_request.assert_not_called()
    server.send.implementation.assert_not_called()


def test_matlab_implementations_external_target_admission_and_coverage(tmp_path: pathlib.Path) -> None:
    """Check workspace target admission and preserve coverage when filtering results or diagnostics."""
    import pathspec

    language_server, server, root = _setup_impl_with_status_server(tmp_path)
    base_file = root / "Base.m"
    sub_file = root / "Sub.m"
    broken_file = root / "Broken.m"
    ignored_dir = root / "ignored"
    ignored_dir.mkdir()
    ignored_base = ignored_dir / "SecretBase.m"
    ignored_sub = ignored_dir / "SecretSub.m"
    outside_dir = tmp_path / "external_lib"
    outside_dir.mkdir()
    outside_base = outside_dir / "RealExtBase.m"

    for p, txt in (
        (base_file, "classdef Base\nend\n"),
        (sub_file, "classdef Sub < Base\nend\n"),
        (broken_file, "classdef Broken\n"),
        (ignored_base, "classdef SecretBase\nend\n"),
        (ignored_sub, "classdef SecretSub < Base\nend\n"),
        (outside_base, "classdef RealExtBase\nend\n"),
    ):
        p.write_text(txt, encoding="utf-8")

    spec = pathspec.PathSpec.from_lines("gitwildmatch", ["ignored/**"])
    language_server._ignored_path_spec = spec  # type: ignore[attr-defined]
    language_server.is_ignored_path = lambda rel, **_kw: spec.match_file(str(rel).replace("\\", "/"))  # type: ignore[method-assign]

    base_ent = _make_v7_class_entity("ent_base", base_file, "Base")
    sub_ent = _make_v7_class_entity("ent_sub", sub_file, "Sub")
    ignored_sub_ent = _make_v7_class_entity("ent_ign_sub", ignored_sub, "SecretSub")
    base_src = _make_closed_source_record(base_file)
    sub_src = _make_closed_source_record(sub_file)
    ignored_sub_src = _make_closed_source_record(ignored_sub)

    # 1. External target pointing to ignored workspace file -> ValueError (ignored_path)
    server.send_request.return_value = {
        "outcome": "analyzed",
        "limitations": [],
        "target": {
            "kind": "external",
            "externalTarget": {"origin": "file", "qualifiedName": "SecretBase", "kind": "class", "uri": ignored_base.as_uri()},
        },
        "implementationIds": ["ent_sub"],
        "files": [{"revision": sub_src, "entities": [sub_ent]}],
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedSuperclasses": [],
        "cycles": [],
    }
    with pytest.raises(ValueError, match="ignored_path"):
        language_server.request_implementation_with_status("Sub.m", 0, 15)

    # 2. External target pointing to admitted workspace file -> SolidLSPException (protocol error)
    server.send_request.return_value = {
        "outcome": "analyzed",
        "limitations": [],
        "target": {
            "kind": "external",
            "externalTarget": {"origin": "file", "qualifiedName": "Base", "kind": "class", "uri": base_file.as_uri()},
        },
        "implementationIds": ["ent_sub"],
        "files": [{"revision": sub_src, "entities": [sub_ent]}],
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedSuperclasses": [],
        "cycles": [],
    }
    with pytest.raises(SolidLSPException, match="resolves inside a configured workspace folder"):
        language_server.request_implementation_with_status("Sub.m", 0, 15)

    # 3. Genuine outside-repository external target URI -> admitted
    server.send_request.return_value = {
        "outcome": "analyzed",
        "limitations": [],
        "target": {
            "kind": "external",
            "externalTarget": {"origin": "file", "qualifiedName": "RealExtBase", "kind": "class", "uri": outside_base.as_uri()},
        },
        "implementationIds": ["ent_sub"],
        "files": [{"revision": sub_src, "entities": [sub_ent]}],
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedSuperclasses": [],
        "cycles": [],
    }
    ext_ok = language_server.request_implementation_with_status("Sub.m", 0, 15)
    assert ext_ok.coverage.status == "complete"
    assert len(ext_ok.locations) == 1

    # a rejected implementation leaves independent coverage evidence intact
    server.send_request.return_value = {
        "outcome": "analyzed",
        "limitations": ["release_unavailable"],
        "target": {"kind": "entity", "entityId": "ent_base"},
        "implementationIds": ["ent_sub", "ent_ign_sub"],
        "files": [
            {"revision": base_src, "entities": [base_ent]},
            {"revision": sub_src, "entities": [sub_ent]},
            {"revision": ignored_sub_src, "entities": [ignored_sub_ent]},
        ],
        "failedFiles": [broken_file.as_uri()],
        "skippedFiles": [],
        "unresolvedSuperclasses": [],
        "cycles": [],
    }
    res_preserved = language_server.request_implementation_with_status("Base.m", 0, 9)
    assert res_preserved.coverage.status == "partial"
    assert res_preserved.coverage.coverage_causes == ("failed_files", "release_unavailable")
    assert [d.reason for d in res_preserved.coverage.dropped_locations] == ["ignored_path"]
    assert res_preserved.coverage.dropped_diagnostics == ()
    assert res_preserved.coverage.failed_files == ("Broken.m",)

    # a rejected diagnostic conveys only its kind and the reason for exclusion
    server.send_request.return_value = {
        "outcome": "analyzed",
        "limitations": ["release_unavailable"],
        "target": {"kind": "entity", "entityId": "ent_base"},
        "implementationIds": ["ent_sub"],
        "files": [{"revision": base_src, "entities": [base_ent]}, {"revision": sub_src, "entities": [sub_ent]}],
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedSuperclasses": [
            {
                "subclassUri": ignored_sub.as_uri(),
                "subclassName": "SecretSub",
                "superclassName": "TopSecretInternalBase",
                "cause": "metadata_error",
            }
        ],
        "cycles": [],
    }
    res_redacted = language_server.request_implementation_with_status("Base.m", 0, 9)
    assert res_redacted.coverage.status == "partial"
    assert res_redacted.coverage.coverage_causes == ("release_unavailable", "unresolved_superclasses")
    assert res_redacted.coverage.dropped_locations == ()
    assert [(d.kind, d.reason) for d in res_redacted.coverage.dropped_diagnostics] == [("unresolved_superclasses", "ignored_path")]
    assert res_redacted.coverage.unresolved_superclasses == ()


def test_matlab_implementation_cycle_with_an_ignored_member_is_one_hidden_diagnostic(tmp_path: pathlib.Path) -> None:
    """Exclude the entire cycle when its class names identify a rejected file."""
    ls, server, root = _setup_impl_with_status_server(tmp_path)
    base = root / "Base.m"
    base.write_bytes(b"classdef Base < Hidden\nend\n")
    hidden = root / "ignored" / "Hidden.m"
    hidden.parent.mkdir()
    hidden.write_bytes(b"classdef Hidden < Base\nend\n")
    server.send_request.return_value = {
        "outcome": "analyzed",
        "limitations": [],
        "target": {"kind": "entity", "entityId": "base"},
        "implementationIds": [],
        "files": [{"revision": _make_closed_source_record(base), "entities": [_make_v7_class_entity("base", base, "Base")]}],
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedSuperclasses": [],
        "cycles": [{"classes": ["Base", "Hidden", "Base"], "uris": [base.as_uri(), hidden.as_uri()]}],
    }
    result = ls.request_implementation_with_status("Base.m", 0, 9)
    assert result.coverage.status == "partial"
    assert result.coverage.coverage_causes == ("inheritance_cycles",)
    assert result.coverage.cycles == ()
    assert result.coverage.dropped_locations == ()
    assert [(d.kind, d.reason) for d in result.coverage.dropped_diagnostics] == [("inheritance_cycles", "ignored_path")]


def test_request_implementing_symbols_downgrades_on_dropped_symbol_but_not_on_dedup(tmp_path: pathlib.Path) -> None:
    language_server, _server, root = _setup_impl_with_status_server(tmp_path)
    sub_a = root / "SubA.m"
    sub_b = root / "SubB.m"
    sub_a.write_text("classdef SubA < Base\nend\n", encoding="utf-8")
    sub_b.write_text("classdef SubB < Base\nend\n", encoding="utf-8")

    rng = {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 13}}
    loc_a = {"uri": sub_a.as_uri(), "range": rng, "absolutePath": str(sub_a), "relativePath": "SubA.m"}
    loc_b = {"uri": sub_b.as_uri(), "range": rng, "absolutePath": str(sub_b), "relativePath": "SubB.m"}

    sym_a = {
        "name": "SubA",
        "kind": 5,
        "range": rng,
        "selectionRange": rng,
        "location": loc_a,
    }
    sym_missing_loc = {
        "name": "SubB",
        "kind": 5,
        "range": rng,
        "selectionRange": rng,
    }

    ls_any = cast(Any, language_server)
    # Exercise generic non-authoritative SolidLanguageServer fallback behavior
    ls_any.get_authoritative_navigation = Mock(return_value=None)
    # 1. Duplicate locations resolving to same symbol -> intentional dedup stays complete
    ls_any.request_implementation_with_status = Mock(return_value=ImplementationLocationsResult(locations=[loc_a, loc_a]))
    ls_any._request_symbol_at_location = Mock(side_effect=lambda path, *_args, **_kwargs: sym_a if path == "SubA.m" else None)

    dedup_res = language_server.request_implementing_symbols_with_status("Base.m", 0, 9)
    assert dedup_res.coverage.status == "complete"
    assert len(dedup_res.symbols) == 1
    assert dedup_res.coverage.dropped_symbol_locations == ()

    # 2. Location -> None downgrades complete -> partial
    ls_any.request_implementation_with_status = Mock(return_value=ImplementationLocationsResult(locations=[loc_a, loc_b]))
    dropped_none_res = language_server.request_implementing_symbols_with_status("Base.m", 0, 9)
    assert dropped_none_res.coverage.status == "partial"
    assert len(dropped_none_res.symbols) == 1
    assert dropped_none_res.coverage.dropped_symbol_locations == ("SubB.m:1",)
    assert "Failed to resolve implementing symbol" in (dropped_none_res.coverage.reason or "")

    # retain the provider's coverage when symbol resolution drops an additional match
    ls_any.request_implementation_with_status.return_value = ImplementationLocationsResult(
        locations=[loc_a, loc_b],
        coverage=ImplementationCoverage(coverage_causes=("workspace_discovery",)),
    )
    ls_any._request_symbol_at_location = Mock(side_effect=lambda path, *_args, **_kwargs: sym_a if path == "SubA.m" else sym_missing_loc)
    dropped_noloc_res = language_server.request_implementing_symbols_with_status("Base.m", 0, 9)
    assert dropped_noloc_res.coverage.status == "partial"
    assert len(dropped_noloc_res.symbols) == 1
    assert dropped_noloc_res.coverage.dropped_symbol_locations == ("SubB.m:1",)
    assert dropped_noloc_res.coverage.coverage_causes == ("workspace_discovery",)


def test_cross_drive_additional_workspace_implementation_is_preserved(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    language_server, server, root = _setup_impl_with_status_server(tmp_path)
    base_file = root / "Base.m"
    base_file.write_text("classdef Base\nend\n", encoding="utf-8")

    ext_root = tmp_path / "other_drive_ws"
    ext_root.mkdir()
    ext_sub = ext_root / "ExtSub.m"
    ext_sub.write_text("classdef ExtSub < Base\nend\n", encoding="utf-8")

    language_server._abs_workspace_folders_all = [str(root.resolve()), str(ext_root.resolve())]
    language_server.is_ignored_dirname = Mock(return_value=False)  # type: ignore[method-assign]

    from solidlsp.ls_utils import PathUtils

    orig_rel = PathUtils.get_relative_path

    def fake_rel(path: str, base_path: str) -> str | None:
        if pathlib.Path(path).resolve() == ext_sub.resolve():
            return None
        return orig_rel(path, base_path)

    base_ent = _make_v7_class_entity("ent_base", base_file, "Base")
    ext_ent = _make_v7_class_entity("ent_ext", ext_sub, "ExtSub")
    base_src = _make_closed_source_record(base_file)
    ext_src = _make_closed_source_record(ext_sub)

    monkeypatch.setattr(PathUtils, "get_relative_path", staticmethod(fake_rel))
    server.send_request.return_value = {
        "outcome": "analyzed",
        "limitations": [],
        "target": {"kind": "entity", "entityId": "ent_base"},
        "implementationIds": ["ent_ext"],
        "files": [{"revision": base_src, "entities": [base_ent]}, {"revision": ext_src, "entities": [ext_ent]}],
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedSuperclasses": [],
        "cycles": [],
    }

    res = language_server.request_implementation_with_status("Base.m", 0, 9)
    assert res.coverage.status == "complete"
    assert len(res.locations) == 1
    assert res.coverage.dropped_locations == ()
    assert pathlib.Path(res.locations[0]["absolutePath"]).resolve() == ext_sub.resolve()

    # Cross-drive path matching configured ignored_paths (e.g., generated/**) MUST be dropped as ignored_path
    import pathspec

    gen_dir = ext_root / "generated"
    gen_dir.mkdir()
    gen_sub = gen_dir / "GenSub.m"
    gen_sub.write_text("classdef GenSub < Base\nend\n", encoding="utf-8")
    gen_ent = _make_v7_class_entity("ent_gen", gen_sub, "GenSub")
    gen_src = _make_closed_source_record(gen_sub)

    # Remove the instance-level mock so real SolidLanguageServer.is_ignored_path runs with configured ignore spec
    del language_server.__dict__["is_ignored_path"]
    language_server._ignore_spec = pathspec.PathSpec.from_lines(pathspec.patterns.GitWildMatchPattern, ["generated/**"])
    language_server.get_ignore_spec = Mock(return_value=language_server._ignore_spec)  # type: ignore[method-assign]
    fn_matcher = Mock()
    fn_matcher.is_relevant_filename.return_value = True
    language_server.get_source_fn_matcher = Mock(return_value=fn_matcher)  # type: ignore[method-assign]

    def fake_rel_both(path: str, base_path: str) -> str | None:
        resolved = pathlib.Path(path).resolve()
        if resolved in (ext_sub.resolve(), gen_sub.resolve()):
            return None
        return orig_rel(path, base_path)

    monkeypatch.setattr(PathUtils, "get_relative_path", staticmethod(fake_rel_both))
    server.send_request.return_value = {
        "outcome": "analyzed",
        "limitations": [],
        "target": {"kind": "entity", "entityId": "ent_base"},
        "implementationIds": ["ent_ext", "ent_gen"],
        "files": [
            {"revision": base_src, "entities": [base_ent]},
            {"revision": ext_src, "entities": [ext_ent]},
            {"revision": gen_src, "entities": [gen_ent]},
        ],
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedSuperclasses": [],
        "cycles": [],
    }
    res_ignored = language_server.request_implementation_with_status("Base.m", 0, 9)
    assert res_ignored.coverage.status == "partial"
    assert len(res_ignored.locations) == 1
    assert len(res_ignored.coverage.dropped_locations) == 1
    assert res_ignored.coverage.dropped_locations[0].reason == "ignored_path"


def test_angular_request_implementation_with_status_reports_unsupported_for_non_ts() -> None:
    from solidlsp.language_servers.angular_language_server import AngularLanguageServer

    angular_ls = object.__new__(AngularLanguageServer)
    angular_ls._ts_server = None
    res = angular_ls.request_implementation_with_status("app/template.html", 0, 0)
    assert res.coverage.status == "unsupported"
    assert res.locations == []
    assert res.coverage.reason


def _setup_mutation_server(
    tmp_path: pathlib.Path,
    *,
    index_workspace: bool = True,
) -> tuple[MatlabLanguageServer, Mock, pathlib.Path]:
    root = tmp_path / "repo"
    root.mkdir(exist_ok=True)
    server = Mock()
    server.is_running.return_value = True

    ls = object.__new__(MatlabLanguageServer)
    ls.repository_root_path = str(root)
    ls._abs_workspace_folders_all = [str(root.resolve())]
    ls.server = server
    ls.server_started = True
    ls.open_file_buffers = {}
    ls._encoding = "utf-8"
    ls.language_id = "matlab"
    ls._protocol_session = MatlabLanguageServer._MatlabAnalysisProtocolSession(
        version=MATLAB_ANALYSIS_PROTOCOL_VERSION,
        index_workspace=index_workspace,
    )
    ls.config = LanguageServerConfig(ls_id=LanguageServerId.MATLAB, ignored_paths=[])
    cast(Any, ls).is_ignored_path = Mock(return_value=False)
    ls._ensure_reservation_state()
    return ls, server, root


def _mutation_position(ls: MatlabLanguageServer, path: str) -> BoundPositionTarget:
    source, _view = ls.get_authoritative_navigation().capture_source_view(path)
    return BoundPositionTarget(source=source, position=NavigationPosition(line=0, character=10))


@pytest.mark.parametrize("operation", ["rename", "safeDelete"])
def test_matlab_mutation_preserves_original_selection(tmp_path: pathlib.Path, operation: str) -> None:
    """A replacement declaration at identical coordinates must not change the request identity."""
    import hashlib

    ls, server, root = _setup_mutation_server(tmp_path)
    path = root / "demo.m"
    path.write_bytes(b"function demo()\nend\nfunction f0()\nend\n")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    nav = ls.get_authoritative_navigation()
    source, _ = nav.capture_source_view(path.name)
    target = BoundNameTarget(source=source, selector=nav.parse_named_selector("f0"))
    path.write_bytes(path.read_bytes().replace(b"f0", b"f2"))

    server.send_request.side_effect = SolidLSPException("stale target")
    expected: dict[str, Any] = {
        "operation": operation,
        "target": {
            "kind": "name",
            "source": {"uri": path.as_uri(), "lifecycleState": "closed", "rawByteSha256": digest},
            "selector": {"kind": "namePath", "segments": [{"name": "f0"}], "matchMode": "suffix"},
        },
    }
    with pytest.raises(SolidLSPException, match="stale target"):
        if operation == "rename":
            expected["newName"] = "freshName"
            ls.get_authoritative_mutations().plan_rename(target, "freshName")
        else:
            ls.get_authoritative_mutations().plan_safe_delete(target)
    server.send_request.assert_called_once_with("matlab/planMutation", expected)


def test_matlab_mutation_rejects_inconsistent_source_identity(tmp_path: pathlib.Path) -> None:
    """An admitted path cannot authorize a different URI or absolute file."""
    from dataclasses import replace

    ls, server, root = _setup_mutation_server(tmp_path)
    (root / "demo.m").write_text("function demo()\nend\n", encoding="utf-8")
    target = _mutation_position(ls, "demo.m")
    other = root / "other.m"
    for source in (
        replace(target.source, uri=other.as_uri()),
        replace(target.source, absolute_path=str(other)),
    ):
        with pytest.raises(ValueError, match="source"):
            ls.get_authoritative_mutations().plan_safe_delete(replace(target, source=source))
    server.send_request.assert_not_called()


@pytest.mark.parametrize("field", ["code", "reasonCode", "scan", "blockingSites", "failedFiles", "skippedFiles", "unresolvedCandidates"])
def test_matlab_safe_delete_requires_complete_refusal(tmp_path: pathlib.Path, field: str) -> None:
    """Each refusal identifies its cause and all available evidence, including empty collections."""
    ls, server, root = _setup_mutation_server(tmp_path)
    path = root / "demo.m"
    path.write_bytes(b"function demo()\nend\n")
    payload: dict[str, Any] = {
        "outcome": "refused",
        "code": "unsupported",
        "reasonCode": "constructor_only_delete",
        "scan": "complete",
        "blockingSites": [],
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedCandidates": [],
    }
    del payload[field]
    server.send_request.return_value = payload
    with pytest.raises(SolidLSPException, match="Invalid matlab/planMutation"):
        ls.get_authoritative_mutations().plan_safe_delete(_mutation_position(ls, path.name))


def test_matlab_mutations_fail_closed_when_index_workspace_disabled(tmp_path: pathlib.Path) -> None:
    ls, server, root = _setup_mutation_server(tmp_path, index_workspace=False)
    (root / "foo.m").write_text("function foo()\nend\n", encoding="utf-8")

    rename_res = ls.get_authoritative_mutations().plan_rename(_mutation_position(ls, "foo.m"), "bar")
    assert isinstance(rename_res, RenameRefusal)
    assert rename_res.code == "unsupported"
    assert "index_workspace" in rename_res.reason
    with pytest.raises(SolidLSPException, match="plan_rename"):
        ls.request_rename_symbol_edit("foo.m", 0, 10, "bar")

    delete_res = ls.get_authoritative_mutations().plan_safe_delete(_mutation_position(ls, "foo.m"))
    assert isinstance(delete_res, SafeDeleteRefusal)
    assert delete_res.code == "unsupported"
    assert "index_workspace" in delete_res.reason

    server.send_request.assert_not_called()
    server.send.rename.assert_not_called()


def test_matlab_request_rename_symbol_edit_refuses_even_when_supported(tmp_path: pathlib.Path) -> None:
    """Legacy tokenless request_rename_symbol_edit must refuse on MATLAB so freshness checks cannot be bypassed."""
    ls, server, root = _setup_mutation_server(tmp_path, index_workspace=True)
    (root / "foo.m").write_text("function foo()\nend\n", encoding="utf-8")

    with pytest.raises(SolidLSPException, match="source-bound MutationPlan"):
        ls.request_rename_symbol_edit("foo.m", 0, 10, "bar")

    server.send_request.assert_not_called()
    server.send.rename.assert_not_called()


def _workspace_edit_digest(edit: object) -> str:
    import hashlib
    import json

    encoded = json.dumps(edit, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def test_matlab_plan_rename_valid_plan_and_freshness(tmp_path: pathlib.Path) -> None:
    import hashlib

    ls, server, root = _setup_mutation_server(tmp_path)
    old_file = root / "oldFn.m"
    new_file = root / "newFn.m"
    old_file.write_text("function oldFn()\nend\n", encoding="utf-8")
    file_sha = hashlib.sha256(old_file.read_bytes()).hexdigest()

    edit: ls_types.WorkspaceEdit = {
        "documentChanges": [
            {
                "textDocument": {"uri": old_file.as_uri(), "version": None},
                "edits": [
                    {
                        "range": {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 14}},
                        "newText": "newFn",
                    }
                ],
            },
            {
                "kind": "rename",
                "oldUri": old_file.as_uri(),
                "newUri": new_file.as_uri(),
                "options": {"overwrite": False, "ignoreIfExists": False},
            },
        ]
    }
    digest = _workspace_edit_digest(edit)
    server.send_request.return_value = {
        "outcome": "planned",
        "workspaceEdit": edit,
        "planToken": {
            "planId": "rename-plan-1",
            "editDigest": digest,
            "resources": {"files": {old_file.as_uri(): file_sha}, "directories": []},
        },
        "summary": "Rename oldFn to newFn",
    }

    plan = ls.get_authoritative_mutations().plan_rename(_mutation_position(ls, "oldFn.m"), "newFn")
    assert isinstance(plan, MutationPlan)
    assert plan.plan_token.plan_id == "rename-plan-1"
    assert plan.summary == "Rename oldFn to newFn"

    server.send_request.assert_called_once_with(
        "matlab/planMutation",
        {
            "operation": "rename",
            "newName": "newFn",
            "target": {
                "kind": "position",
                "source": {
                    "uri": old_file.as_uri(),
                    "lifecycleState": "closed",
                    "rawByteSha256": file_sha,
                },
                "position": {"line": 0, "character": 10},
            },
        },
    )

    # Freshness and mutation barrier work under the validated protocol session
    server.send_request.return_value = {"outcome": "fresh", "sealedPlanId": "rename-plan-1"}
    fresh = ls.validate_plan_freshness(plan)
    server.send_request.assert_called_with("matlab/validatePlanFreshness", {"planId": "rename-plan-1", "editDigest": digest})
    assert isinstance(fresh, SealedPlan)
    assert fresh.sealed_plan_id == "rename-plan-1"

    server.send_request.return_value = {"outcome": "synced", "workspaceEpoch": 2, "pathEpoch": 3}
    sync = ls.sync_after_workspace_mutation([old_file.as_uri(), new_file.as_uri()])
    assert isinstance(sync, MutationSynced)
    assert (sync.workspace_epoch, sync.path_epoch) == (2, 3)


@pytest.mark.parametrize(
    "response",
    [
        {"outcome": "fresh", "sealedPlanId": "p1", "affectedUris": []},
        {"outcome": "fresh", "sealedPlanId": "another-plan"},
        {"outcome": "stale", "reasonCode": "workspace_changed", "affectedUris": None},
        {"outcome": "stale", "reasonCode": "workspace_changed", "affectedUris": [], "reason": "changed"},
        {"outcome": "stale", "reasonCode": "sync_failed", "affectedUris": []},
        {"outcome": "stale", "reasonCode": "file_set_changed", "affectedUris": ["relative.m"]},
    ],
)
def test_matlab_freshness_requires_exact_result(tmp_path: pathlib.Path, response: dict[str, Any]) -> None:
    ls, server, root = _setup_mutation_server(tmp_path)
    edit: ls_types.WorkspaceEdit = {"documentChanges": [{"kind": "delete", "uri": (root / "demo.m").as_uri()}]}
    plan = MutationPlan(
        workspace_edit=edit,
        plan_token=MutationPlanToken(plan_id="p1", edit_digest=_workspace_edit_digest(edit)),
    )
    server.send_request.return_value = response
    with pytest.raises(SolidLSPException, match="Invalid matlab/validatePlanFreshness"):
        ls.validate_plan_freshness(plan)


@pytest.mark.parametrize(
    "response",
    [
        {"outcome": "synced", "workspaceEpoch": 1},
        {"outcome": "synced", "workspaceEpoch": True, "pathEpoch": 1},
        {"outcome": "synced", "workspaceEpoch": 2, "pathEpoch": 1, "affectedUris": []},
        {"outcome": "failed", "reasonCode": "index_mismatch", "affectedUris": [], "reason": "failed"},
        {"outcome": "failed", "reasonCode": "plan_inactive", "affectedUris": []},
        {"outcome": "failed", "reasonCode": "index_incomplete", "affectedUris": ["relative.m"]},
    ],
)
def test_matlab_sync_requires_exact_result(tmp_path: pathlib.Path, response: dict[str, Any]) -> None:
    ls, server, root = _setup_mutation_server(tmp_path)
    server.send_request.return_value = response
    with pytest.raises(SolidLSPException, match="Invalid matlab/syncAfterWorkspaceMutation"):
        ls.sync_after_workspace_mutation([(root / "demo.m").as_uri()])


def test_matlab_seals_canonical_unicode_edit(tmp_path: pathlib.Path) -> None:
    """A digest from the TypeScript server covers UTF-8 text, options and ordered changes."""
    ls, server, _ = _setup_mutation_server(tmp_path)
    plan = MutationPlan(
        workspace_edit={
            "documentChanges": [
                {
                    "textDocument": {"version": None, "uri": "file:///fixture.m"},
                    "edits": [
                        {
                            "range": {"start": {"line": 2, "character": 7}, "end": {"line": 2, "character": 10}},
                            "newText": "f\u00e9\U0001f600\n",
                        }
                    ],
                },
                {
                    "kind": "rename",
                    "oldUri": "file:///fixture.m",
                    "newUri": "file:///renamed.m",
                    "options": {"overwrite": False, "ignoreIfExists": False},
                },
            ]
        },
        plan_token=MutationPlanToken(plan_id="p1", edit_digest="883fad8163247a3f9ba5ee5e77e4319fd69103a48667ff3f2f702bb0dbf5414d"),
    )
    server.send_request.return_value = {"outcome": "fresh", "sealedPlanId": "p1"}
    assert isinstance(ls.validate_plan_freshness(plan), SealedPlan)


@pytest.mark.parametrize("extra_at", ["range", "start", "end"])
def test_matlab_plan_rejects_unknown_edit_coordinates(tmp_path: pathlib.Path, extra_at: str) -> None:
    """An edit range and both positions have closed wire shapes."""
    import hashlib

    ls, server, root = _setup_mutation_server(tmp_path)
    path = root / "demo.m"
    path.write_bytes(b"function demo()\nend\n")
    span: dict[str, Any] = {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 13}}
    record = span if extra_at == "range" else span[extra_at]
    record["extra"] = True
    change = {"textDocument": {"uri": path.as_uri(), "version": None}, "edits": [{"range": span, "newText": "renamed"}]}
    edit = {"documentChanges": [change]}
    server.send_request.return_value = {
        "outcome": "planned",
        "workspaceEdit": edit,
        "planToken": {
            "planId": "p1",
            "editDigest": _workspace_edit_digest(edit),
            "resources": {"files": {path.as_uri(): hashlib.sha256(path.read_bytes()).hexdigest()}, "directories": []},
        },
    }
    with pytest.raises(SolidLSPException, match="Invalid matlab/planMutation response"):
        ls.get_authoritative_mutations().plan_rename(_mutation_position(ls, path.name), "renamed")


@pytest.mark.parametrize("field", ["blockingSites", "collisions", "unresolvedCandidates"])
@pytest.mark.parametrize("extra_at", ["record", "position"])
@pytest.mark.parametrize("operation", ["rename", "safeDelete"])
def test_matlab_plan_rejects_unknown_diagnostic_fields(tmp_path: pathlib.Path, field: str, extra_at: str, operation: str) -> None:
    """A refusal with unexpected fields must surface a protocol error."""
    if field == "collisions" and operation == "safeDelete":
        pytest.skip("Safe delete refusals never carry collisions.")
    ls, server, root = _setup_mutation_server(tmp_path)
    path = root / "demo.m"
    path.write_bytes(b"function demo()\nend\n")
    record: dict[str, Any] = {
        "uri": path.as_uri(),
        "range": {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 13}},
    }
    if field == "blockingSites":
        record["role"] = "identifier"
    elif field == "collisions":
        record.update(kind="destination_conflict", cause="builtin_shadowing")
    elif field == "unresolvedCandidates":
        record.update(expression="demo", causeCode="unverified_reference")
    nested = record if extra_at == "record" else record["range"]["start"]
    nested["extra"] = True
    payload: dict[str, Any] = {
        "outcome": "refused",
        "code": "partial",
        "reasonCode": "references_incomplete",
        "scan": "partial",
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedCandidates": [],
        "blockingSites": [],
    }
    if operation == "rename":
        payload["collisions"] = []
    payload[field] = [record]
    server.send_request.return_value = payload
    target = _mutation_position(ls, path.name)
    with pytest.raises(SolidLSPException, match="Invalid matlab/planMutation response"):
        if operation == "rename":
            ls.get_authoritative_mutations().plan_rename(target, "disp")
        else:
            ls.get_authoritative_mutations().plan_safe_delete(target)


def test_matlab_rename_checks_both_paths_of_each_collision(tmp_path: pathlib.Path) -> None:
    """A visible declaration can conflict with files in both admitted and ignored folders."""
    ls, server, root = _setup_mutation_server(tmp_path)
    target = root / "demo.m"
    target.write_bytes(b"function demo()\nend\n")
    cast(Any, ls).is_ignored_path = lambda path, **_kwargs: pathlib.Path(path).parts[0] == "ignored"
    conflicts = [root / folder / "helper.m" for folder in ("ignored", "visible")]
    for conflict in conflicts:
        conflict.parent.mkdir()
        conflict.write_bytes(b"function helper()\nend\n")

    # report each competing path as a separate collision with no source range
    server.send_request.return_value = {
        "outcome": "refused",
        "code": "rejected",
        "reasonCode": "rename_collision",
        "scan": "complete",
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedCandidates": [],
        "blockingSites": [],
        "collisions": [
            {"uri": target.as_uri(), "kind": "destination_conflict", "cause": "path_shadowing", "relatedUri": conflict.as_uri()}
            for conflict in conflicts
        ],
    }
    result = ls.get_authoritative_mutations().plan_rename(_mutation_position(ls, target.name), "helper")
    assert isinstance(result, RenameRefusal)
    assert result.code == "rejected"
    assert result.dropped_collisions == ("ignored_path",)
    assert result.dropped_sites == ()
    (collision,) = result.collisions
    assert isinstance(collision, RenameDestinationConflict)
    assert collision.cause == "path_shadowing"
    assert collision.relative_path == target.name
    assert collision.related_path == os.path.join("visible", "helper.m")


@pytest.mark.parametrize("operation", ["rename", "safeDelete"])
def test_matlab_refusal_admits_blocking_sites_and_counts_hidden_sites_separately(tmp_path: pathlib.Path, operation: str) -> None:
    """Blocking sites carry role and expression; hidden sites never leak details and still refuse the edit."""
    from serena.code_editor import LanguageServerCodeEditor

    ls, server, root = _setup_mutation_server(tmp_path)
    target = root / "demo.m"
    target.write_bytes(b"function demo()\nend\n")
    cast(Any, ls).is_ignored_path = lambda path, **_kwargs: pathlib.Path(path).parts[0] == "ignored"
    visible = root / "visible.m"
    hidden = root / "ignored" / "hidden.m"
    hidden.parent.mkdir()
    for path in (visible, hidden):
        path.write_bytes(b"demo();\n")

    def site(uri: pathlib.Path, role: str, col: int, expression: str | None = None) -> dict[str, Any]:
        record: dict[str, Any] = {
            "uri": uri.as_uri(),
            "range": {"start": {"line": 0, "character": col}, "end": {"line": 0, "character": col + 4}},
            "role": role,
        }
        if expression is not None:
            record["expression"] = expression
        return record

    sites = [
        site(visible, "identifier", 0),
        site(visible, "string_dispatch", 5, "feval('demo')"),
        site(visible, "run_script", 12, "run('demo.m')"),
        site(hidden, "identifier", 0),
        site(hidden, "string_dispatch", 5, "feval('secret')"),
    ]
    payload: dict[str, Any] = {
        "outcome": "refused",
        "code": "rejected",
        "reasonCode": "blocking_references",
        "scan": "complete",
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedCandidates": [],
        "blockingSites": sites,
    }
    if operation == "rename":
        payload["collisions"] = []
    server.send_request.return_value = payload
    planner = ls.get_authoritative_mutations()
    target_pos = _mutation_position(ls, target.name)
    result = planner.plan_rename(target_pos, "freshName") if operation == "rename" else planner.plan_safe_delete(target_pos)
    assert isinstance(result, RenameRefusal if operation == "rename" else SafeDeleteRefusal)
    assert result.reason == ("Some references cannot be updated automatically." if operation == "rename" else "Active references remain.")
    assert len(result.blocking_sites) == 3
    assert result.dropped_sites == ("ignored_path", "ignored_path")
    assert [s.role for s in result.blocking_sites] == ["identifier", "string_dispatch", "run_script"]
    assert [s.expression for s in result.blocking_sites] == [None, "feval('demo')", "run('demo.m')"]

    message = LanguageServerCodeEditor._format_mutation_refusal("demo", result)
    assert "Blocking references (5) hidden=2 by zero-based line and UTF-16 column" in message
    assert "[identifier] visible.m:0:0" in message
    assert "[string_dispatch] visible.m:0:5 feval('demo')" in message
    assert "[run_script] visible.m:0:12 run('demo.m')" in message
    assert "hidden.m" not in message and "ignored" not in message and "secret" not in message and "file://" not in message

    # rename renders at most five admitted site examples while retaining the full count
    if operation == "rename":
        many = [site(visible, "identifier", col) for col in range(6)]
        server.send_request.return_value = {**payload, "blockingSites": many}
        limited = planner.plan_rename(target_pos, "freshName")
        assert isinstance(limited, RenameRefusal)
        rendered = LanguageServerCodeEditor._format_mutation_refusal("demo", limited)
        assert "Blocking references (6) by zero-based line and UTF-16 column" in rendered
        assert rendered.count("[identifier] visible.m:0:") == 5


def test_matlab_refusal_rechecks_visibility_between_requests(tmp_path: pathlib.Path) -> None:
    """Apply the current project visibility rules to every consecutive refusal."""
    from serena.code_editor import LanguageServerCodeEditor

    ls, server, root = _setup_mutation_server(tmp_path)
    target = root / "foo.m"
    target.write_bytes(b"function foo()\nend\n")
    caller = root / "useSetup.m"
    caller.write_bytes(b"run('setup.m')\nfoo(1)\n")
    ignored = False
    cast(Any, ls).is_ignored_path = lambda path, **_kwargs: ignored and str(path).replace("\\", "/") == caller.name

    candidate_range = {"start": {"line": 0, "character": 4}, "end": {"line": 0, "character": 10}}
    blocker_range = {"start": {"line": 1, "character": 0}, "end": {"line": 1, "character": 3}}
    server.send_request.return_value = {
        "outcome": "refused",
        "code": "partial",
        "reasonCode": "references_incomplete",
        "scan": "partial",
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedCandidates": [
            {
                "uri": caller.as_uri(),
                "range": candidate_range,
                "expression": "setup.m",
                "causeCode": "script_target_unresolved",
            }
        ],
        "blockingSites": [{"uri": caller.as_uri(), "range": blocker_range, "role": "identifier"}],
    }
    planner = ls.get_authoritative_mutations()
    target_position = _mutation_position(ls, target.name)

    def request_refusal() -> SafeDeleteRefusal:
        result = planner.plan_safe_delete(target_position)
        assert isinstance(result, SafeDeleteRefusal)
        assert result.code == "partial"
        assert result.reason_code == "references_incomplete"
        assert result.scan == "partial"
        return result

    visible = request_refusal()
    (visible_candidate,) = visible.unresolved_candidates
    (visible_blocker,) = visible.blocking_sites
    expected_candidate_range = NavigationRange(start=NavigationPosition(line=0, character=4), end=NavigationPosition(line=0, character=10))
    expected_blocker_range = NavigationRange(start=NavigationPosition(line=1, character=0), end=NavigationPosition(line=1, character=3))
    assert visible_candidate.relative_path == caller.name
    assert visible_candidate.cause_code == "script_target_unresolved"
    assert visible_candidate.expression == "setup.m"
    assert visible_candidate.range == expected_candidate_range
    assert visible_blocker.relative_path == caller.name
    assert visible_blocker.range == expected_blocker_range

    ignored = True
    hidden = request_refusal()
    assert hidden.unresolved_candidates == ()
    assert hidden.blocking_sites == ()
    assert [(drop.kind, drop.reason) for drop in hidden.dropped_diagnostics] == [("unresolved_candidates", "ignored_path")]
    assert hidden.dropped_sites == ("ignored_path",)
    message = LanguageServerCodeEditor._format_mutation_refusal("foo", hidden)
    assert "Unresolved candidates (1) hidden=1" in message
    assert "Blocking references (1) hidden=1" in message
    assert caller.name not in message
    assert "setup.m" not in message

    ignored = False
    restored = request_refusal()
    (restored_candidate,) = restored.unresolved_candidates
    (restored_blocker,) = restored.blocking_sites
    assert restored_candidate.relative_path == caller.name
    assert restored_candidate.range == expected_candidate_range
    assert restored_blocker.relative_path == caller.name
    assert restored_blocker.range == expected_blocker_range


@pytest.mark.parametrize(
    "bad_sites",
    [
        [
            {
                "uri": "file:///demo.m",
                "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 4}},
                "role": "declaration",
            }
        ],
        [{"uri": "file:///demo.m", "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 4}}, "role": "unknown"}],
        [
            {
                "uri": "file:///demo.m",
                "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 4}},
                "role": "identifier",
                "expression": "demo",
            }
        ],
        [
            {
                "uri": "file:///demo.m",
                "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 4}},
                "role": "string_dispatch",
            }
        ],
        [
            {
                "uri": "file:///demo.m",
                "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 4}},
                "role": "run_script",
                "expression": "  ",
            }
        ],
    ],
)
def test_matlab_refusal_rejects_malformed_blocking_sites_before_admission(tmp_path: pathlib.Path, bad_sites: list[dict[str, Any]]) -> None:
    """Malformed blocking sites fail closed even when the file is ignored."""
    ls, server, root = _setup_mutation_server(tmp_path)
    target = root / "demo.m"
    target.write_bytes(b"function demo()\nend\n")
    ignored = root / "ignored" / "caller.m"
    ignored.parent.mkdir()
    ignored.write_bytes(b"demo();\n")
    cast(Any, ls).is_ignored_path = lambda path, **_kwargs: pathlib.Path(path).parts[0] == "ignored"
    for bad in bad_sites:
        bad["uri"] = ignored.as_uri()
    server.send_request.return_value = {
        "outcome": "refused",
        "code": "rejected",
        "reasonCode": "blocking_references",
        "scan": "complete",
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedCandidates": [],
        "blockingSites": bad_sites,
        "collisions": [],
    }
    with pytest.raises(SolidLSPException, match="Invalid matlab/planMutation"):
        ls.get_authoritative_mutations().plan_rename(_mutation_position(ls, target.name), "freshName")


@pytest.mark.parametrize("operation", ["rename", "safeDelete"])
@pytest.mark.parametrize("file_name", ["viewer.mlapp", "analysis.mlx"])
def test_matlab_refusal_explains_uses_in_apps_and_live_scripts(tmp_path: pathlib.Path, operation: str, file_name: str) -> None:
    """The refusal names the app or live script and says where its use can be changed."""
    from serena.code_editor import LanguageServerCodeEditor

    ls, server, root = _setup_mutation_server(tmp_path)
    target = root / "demo.m"
    target.write_bytes(b"function demo()\nend\n")
    packaged = root / file_name
    packaged.write_bytes(b"package")
    payload: dict[str, Any] = {
        "outcome": "refused",
        "code": "rejected",
        "reasonCode": "blocking_references",
        "scan": "complete",
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedCandidates": [],
        "blockingSites": [
            {
                "uri": packaged.as_uri(),
                "range": {"start": {"line": 3, "character": 4}, "end": {"line": 3, "character": 8}},
                "role": "identifier",
            }
        ],
    }
    if operation == "rename":
        payload["collisions"] = []
    server.send_request.return_value = payload
    planner = ls.get_authoritative_mutations()
    position = _mutation_position(ls, target.name)
    result = planner.plan_rename(position, "freshName") if operation == "rename" else planner.plan_safe_delete(position)
    assert isinstance(result, RenameRefusal | SafeDeleteRefusal)

    message = LanguageServerCodeEditor._format_mutation_refusal("demo", result)
    assert f"[identifier] {file_name}:3:4" in message
    assert "must be changed in MATLAB" in message


def test_matlab_rename_refusal_rejects_retired_literal_collisions_and_expressions(tmp_path: pathlib.Path) -> None:
    """Retired v41 literal collision kinds and collision expressions are protocol errors."""
    ls, server, root = _setup_mutation_server(tmp_path)
    target = root / "demo.m"
    target.write_bytes(b"function demo()\nend\n")
    base = {
        "outcome": "refused",
        "code": "rejected",
        "reasonCode": "rename_collision",
        "scan": "complete",
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedCandidates": [],
        "blockingSites": [],
    }
    for collision in (
        {
            "uri": target.as_uri(),
            "kind": "string_dispatch_reference",
            "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 4}},
            "expression": "feval('demo')",
        },
        {
            "uri": target.as_uri(),
            "kind": "run_script_reference",
            "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 4}},
            "expression": "run('demo.m')",
        },
        {"uri": target.as_uri(), "kind": "builtin_shadowing", "expression": "demo"},
        {
            "uri": target.as_uri(),
            "kind": "site_conflict",
            "cause": "step10_builtin_capture",
            "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 4}},
            "expression": "demo",
        },
    ):
        server.send_request.return_value = {**base, "collisions": [collision]}
        with pytest.raises(SolidLSPException, match="Invalid matlab/planMutation"):
            ls.get_authoritative_mutations().plan_rename(_mutation_position(ls, target.name), "freshName")


@pytest.mark.parametrize(
    "causes", [(), ("destination_exists", "destination_exists"), ("filesystem_shadowing", "destination_exists"), ("unknown",)]
)
def test_rename_resource_conflict_rejects_invalid_causes(causes: tuple[str, ...]) -> None:
    """Resource conflict values require a non-empty unique ordered subset of filesystem causes."""
    with pytest.raises(ValueError, match="unique ordered causes"):
        RenameResourceConflict(relative_path="freshName.m", causes=causes, message="Conflict.")


def test_rename_resource_conflict_rejects_invalid_fields() -> None:
    """Resource conflict values reject blank paths/messages, wrong kinds, and non-tuple causes."""
    with pytest.raises(ValueError, match="non-blank path and message"):
        RenameResourceConflict(relative_path="   ", causes=("destination_exists",), message="Conflict.")
    with pytest.raises(ValueError, match="non-blank path and message"):
        RenameResourceConflict(relative_path="freshName.m", causes=("destination_exists",), message=" ")
    with pytest.raises(ValueError, match="kind 'resource_conflict'"):
        RenameResourceConflict(relative_path="freshName.m", causes=("destination_exists",), message="Conflict.", kind="other")
    with pytest.raises(ValueError, match="unique ordered causes"):
        RenameResourceConflict(relative_path="freshName.m", causes=cast(Any, ["destination_exists"]), message="Conflict.")


def test_rename_binding_conflict_rejects_invalid_fields() -> None:
    """Binding conflict values require a valid kind, binding kind, non-blank path/message and range."""
    valid = {
        "relative_path": "demo.m",
        "binding_kind": "local_function",
        "range": NavigationRange(start=NavigationPosition(line=5, character=9), end=NavigationPosition(line=5, character=14)),
        "message": "A local function uses this name.",
    }
    conflict = RenameBindingConflict(**valid)
    assert conflict.kind == "binding_conflict"
    for binding_kind in (
        "variable",
        "explicit_import",
        "primary_function",
        "local_function",
        "nested_function",
        "class_name",
        "method",
        "property",
        "event",
        "enumeration_member",
    ):
        assert RenameBindingConflict(**{**valid, "binding_kind": binding_kind}).binding_kind == binding_kind

    with pytest.raises(ValueError, match="kind 'binding_conflict'"):
        RenameBindingConflict(**valid, kind="other")
    for bad_binding_kind in ("unknown", "local", "", None):
        with pytest.raises(ValueError, match="binding_kind in"):
            RenameBindingConflict(**{**valid, "binding_kind": bad_binding_kind})
    with pytest.raises(ValueError, match="non-blank relative path"):
        RenameBindingConflict(**{**valid, "relative_path": "  "})
    with pytest.raises(ValueError, match="non-blank message"):
        RenameBindingConflict(**{**valid, "message": " "})
    with pytest.raises(ValueError, match="NavigationRange"):
        RenameBindingConflict(**{**valid, "range": None})
    with pytest.raises(ValueError, match="cannot follow end"):
        NavigationRange(start=NavigationPosition(line=5, character=14), end=NavigationPosition(line=5, character=9))


def test_rename_site_and_destination_conflicts_validate_fields_and_class_precedence(tmp_path: pathlib.Path) -> None:
    """Site and destination conflicts are closed types; pre-R2026a class precedence is valid at both."""
    from serena.code_editor import LanguageServerCodeEditor

    valid_site = {
        "relative_path": "demo.m",
        "cause": "pre_r2026a_class_precedence",
        "range": NavigationRange(start=NavigationPosition(line=4, character=8), end=NavigationPosition(line=4, character=13)),
        "message": "A class folder takes precedence in this MATLAB release.",
        "related_path": os.path.join("lib", "@OldStyleCls", "OldStyleCls.m"),
    }
    site = RenameSiteConflict(**valid_site)
    assert site.kind == "site_conflict"
    for cause in get_args(RenameSiteConflictCause):
        assert RenameSiteConflict(**{**valid_site, "cause": cause}).cause == cause
    with pytest.raises(ValueError, match="kind 'site_conflict'"):
        RenameSiteConflict(**valid_site, kind="destination_conflict")
    with pytest.raises(ValueError, match="known cause"):
        RenameSiteConflict(**{**valid_site, "cause": "builtin_shadowing"})
    with pytest.raises(ValueError, match="NavigationRange"):
        RenameSiteConflict(**{**valid_site, "range": None})
    with pytest.raises(ValueError, match="non-blank relative path"):
        RenameSiteConflict(**{**valid_site, "relative_path": " "})
    with pytest.raises(ValueError, match="non-blank message"):
        RenameSiteConflict(**{**valid_site, "message": ""})

    valid_dest = {
        "relative_path": "OldStyleCls.m",
        "cause": "pre_r2026a_class_precedence",
        "message": "A class folder takes precedence in this MATLAB release.",
    }
    dest = RenameDestinationConflict(**valid_dest)
    assert dest.kind == "destination_conflict"
    assert dest.related_path is None
    for cause in get_args(RenameDestinationConflictCause):
        assert RenameDestinationConflict(**{**valid_dest, "cause": cause}).cause == cause
    with pytest.raises(ValueError, match="kind 'destination_conflict'"):
        RenameDestinationConflict(**valid_dest, kind="site_conflict")
    with pytest.raises(ValueError, match="known cause"):
        RenameDestinationConflict(**{**valid_dest, "cause": "step10_path_capture"})
    with pytest.raises(ValueError, match="non-blank message"):
        RenameDestinationConflict(**{**valid_dest, "message": " "})

    ls, server, root = _setup_mutation_server(tmp_path)
    target = root / "demo.m"
    target.write_bytes(b"function demo()\nend\n")
    hidden = root / "ignored" / "caller.m"
    hidden.parent.mkdir()
    hidden.write_bytes(b"OldStyleCls();\n")
    cast(Any, ls).is_ignored_path = lambda path, **_kwargs: pathlib.Path(path).parts[0] == "ignored"
    class_folder = root / "lib" / "@OldStyleCls" / "OldStyleCls.m"
    class_folder.parent.mkdir(parents=True)
    class_folder.write_bytes(b"classdef OldStyleCls\nend\n")

    def rng(col: int) -> dict[str, Any]:
        return {"start": {"line": 4, "character": col}, "end": {"line": 4, "character": col + 5}}

    records = [
        {
            "kind": "site_conflict",
            "cause": "pre_r2026a_class_precedence",
            "uri": target.as_uri(),
            "range": rng(8),
            "relatedUri": class_folder.as_uri(),
        },
        *({"kind": "site_conflict", "cause": "step2_import_hijack", "uri": target.as_uri(), "range": rng(16 + 6 * i)} for i in range(5)),
        {
            "kind": "destination_conflict",
            "cause": "pre_r2026a_class_precedence",
            "uri": target.as_uri(),
            "relatedUri": class_folder.as_uri(),
        },
        {"kind": "site_conflict", "cause": "step2_import_hijack", "uri": hidden.as_uri(), "range": rng(0)},
    ]
    server.send_request.return_value = {
        "outcome": "refused",
        "code": "rejected",
        "reasonCode": "rename_collision",
        "scan": "complete",
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedCandidates": [],
        "blockingSites": [],
        "collisions": records,
    }
    result = ls.get_authoritative_mutations().plan_rename(_mutation_position(ls, target.name), "OldStyleCls")
    assert isinstance(result, RenameRefusal)
    assert result.dropped_collisions == ("ignored_path",)
    assert len(result.collisions) == 7
    assert isinstance(result.collisions[0], RenameSiteConflict)
    assert isinstance(result.collisions[-1], RenameDestinationConflict)

    rendered = LanguageServerCodeEditor._format_mutation_refusal("demo", result)
    lines = rendered.splitlines()
    assert lines[1] == "Collisions (8) hidden=1 by zero-based line and UTF-16 column"
    assert len(lines[2:]) == 5
    related_disp = os.path.join("lib", "@OldStyleCls", "OldStyleCls.m")
    assert (
        lines[2]
        == f"[pre_r2026a_class_precedence] demo.m:4:8 (also {related_disp}) A class folder takes precedence in this MATLAB release."
    )
    assert "ignored" not in rendered and "file://" not in rendered


def test_matlab_rename_binding_conflicts_reject_retired_and_malformed_records_before_admission(tmp_path: pathlib.Path) -> None:
    """Retired v43/v44/v45/v46/v47 kinds and malformed binding_conflict records fail even inside ignored folders."""
    ls, server, root = _setup_mutation_server(tmp_path)
    target = root / "demo.m"
    target.write_bytes(b"function demo()\nend\n")
    ignored = root / "ignored" / "taken.m"
    ignored.parent.mkdir()
    ignored.write_bytes(b"function taken()\nend\n")
    cast(Any, ls).is_ignored_path = lambda path, **_kwargs: pathlib.Path(path).parts[0] == "ignored"
    base: dict[str, Any] = {
        "outcome": "refused",
        "code": "rejected",
        "reasonCode": "rename_collision",
        "scan": "complete",
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedCandidates": [],
        "blockingSites": [],
    }
    valid_range = {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 14}}
    malformed: list[dict[str, Any]] = [
        {"uri": ignored.as_uri(), "kind": "primary_function_collision", "range": valid_range},
        {"uri": ignored.as_uri(), "kind": "local_function_collision"},
        {"uri": ignored.as_uri(), "kind": "nested_function_collision"},
        {"uri": ignored.as_uri(), "kind": "import_collision"},
        {"uri": ignored.as_uri(), "kind": "local_scope_collision", "range": valid_range},
        {"uri": ignored.as_uri(), "kind": "step2_exact_import_conflict"},
        {"uri": ignored.as_uri(), "kind": "step2_exact_import_variable_conflict", "range": valid_range},
        {"uri": ignored.as_uri(), "kind": "step2_exact_import_nested_fn_conflict", "range": valid_range},
        {"uri": ignored.as_uri(), "kind": "class_member_collision", "range": valid_range},
        {"uri": ignored.as_uri(), "kind": "constructor_name_collision", "range": valid_range},
        {"uri": ignored.as_uri(), "kind": "accessor_collision", "range": valid_range},
        {"uri": ignored.as_uri(), "kind": "builtin_shadowing"},
        {"uri": ignored.as_uri(), "kind": "path_shadowing", "relatedUri": target.as_uri()},
        {"uri": ignored.as_uri(), "kind": "shadows_bare_reference", "range": valid_range},
        {"uri": ignored.as_uri(), "kind": "step1_variable_capture", "range": valid_range},
        {"uri": ignored.as_uri(), "kind": "site_conflict", "cause": "shadows_bare_reference"},
        {"uri": ignored.as_uri(), "kind": "site_conflict", "cause": "builtin_shadowing", "range": valid_range},
        {"uri": ignored.as_uri(), "kind": "site_conflict", "cause": "unknown", "range": valid_range},
        {
            "kind": "site_conflict",
            "uri": ignored.as_uri(),
            "cause": "step2_import_hijack",
            "range": valid_range,
            "message": "Extra",
        },
        {"kind": "destination_conflict", "uri": ignored.as_uri(), "cause": "path_shadowing", "range": valid_range},
        {"kind": "destination_conflict", "uri": ignored.as_uri(), "cause": "step10_path_capture"},
        {"kind": "destination_conflict", "uri": ignored.as_uri(), "cause": "unknown"},
        {"kind": "function_conflict", "uri": ignored.as_uri(), "functionKind": "local", "range": valid_range},
        {"kind": "binding_conflict", "uri": ignored.as_uri(), "bindingKind": "local_function"},
        {"kind": "binding_conflict", "uri": ignored.as_uri(), "range": valid_range},
        {"kind": "binding_conflict", "uri": ignored.as_uri(), "bindingKind": "unknown", "range": valid_range},
        {"kind": "binding_conflict", "uri": ignored.as_uri(), "bindingKind": "local", "range": valid_range},
        {
            "kind": "binding_conflict",
            "uri": ignored.as_uri(),
            "bindingKind": "local_function",
            "functionKind": "local",
            "range": valid_range,
        },
        {"kind": "binding_conflict", "uri": ignored.as_uri(), "bindingKind": "local_function", "range": valid_range, "message": "Extra"},
        {
            "kind": "binding_conflict",
            "uri": ignored.as_uri(),
            "bindingKind": "local_function",
            "range": {"start": {"line": 0, "character": 14}, "end": {"line": 0, "character": 9}},
        },
    ]
    for collision in malformed:
        server.send_request.return_value = {**base, "collisions": [collision]}
        with pytest.raises(SolidLSPException, match="Invalid matlab/planMutation response"):
            ls.get_authoritative_mutations().plan_rename(_mutation_position(ls, target.name), "taken")


def test_matlab_rename_binding_conflicts_admit_each_path_once(tmp_path: pathlib.Path) -> None:
    """Binding conflicts admit one path per record and only add coordinate headings when a shown example is ranged."""
    from serena.code_editor import LanguageServerCodeEditor

    ls, server, root = _setup_mutation_server(tmp_path)
    target = root / "demo.m"
    target.write_bytes(b"function demo()\nend\n")
    ignored = root / "ignored" / "taken.m"
    ignored.parent.mkdir()
    ignored.write_bytes(b"function taken()\nend\n")
    cast(Any, ls).is_ignored_path = lambda path, **_kwargs: pathlib.Path(path).parts[0] == "ignored"
    for index in range(5):
        (root / f"+pkg{index}").mkdir()

    admitted_cases = [
        ("variable", 0, 14, 18, "A variable or parameter uses this name."),
        ("explicit_import", 1, 15, 20, "An explicit import uses this name."),
        ("primary_function", 0, 9, 13, "The name conflicts with the primary function."),
        ("local_function", 5, 9, 14, "A local function uses this name."),
        ("nested_function", 4, 13, 18, "A nested function uses this name."),
    ]
    records: list[dict[str, Any]] = [
        {
            "kind": "binding_conflict",
            "bindingKind": binding_kind,
            "uri": target.as_uri(),
            "range": {"start": {"line": line, "character": char}, "end": {"line": line, "character": end_char}},
        }
        for binding_kind, line, char, end_char, _message in admitted_cases
    ]
    records.append(
        {
            "kind": "binding_conflict",
            "bindingKind": "explicit_import",
            "uri": ignored.as_uri(),
            "range": {"start": {"line": 0, "character": 15}, "end": {"line": 0, "character": 20}},
        }
    )
    server.send_request.return_value = {
        "outcome": "refused",
        "code": "rejected",
        "reasonCode": "rename_collision",
        "scan": "complete",
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedCandidates": [],
        "blockingSites": [],
        "collisions": records,
    }
    result = ls.get_authoritative_mutations().plan_rename(_mutation_position(ls, target.name), "taken")
    assert isinstance(result, RenameRefusal)
    assert result.dropped_collisions == ("ignored_path",)
    assert len(result.collisions) == len(admitted_cases)
    for collision, (binding_kind, line, char, end_char, message) in zip(result.collisions, admitted_cases, strict=True):
        assert isinstance(collision, RenameBindingConflict)
        assert collision.kind == "binding_conflict"
        assert collision.binding_kind == binding_kind
        assert collision.relative_path == "demo.m"
        assert collision.range == NavigationRange(
            start=NavigationPosition(line=line, character=char),
            end=NavigationPosition(line=line, character=end_char),
        )
        assert collision.message == message == MatlabMutationRefusal._BINDING_EXPLANATIONS[binding_kind]

    rendered = LanguageServerCodeEditor._format_mutation_refusal("helper", result)
    assert rendered == (
        "Cannot safely rename helper (rejected). The proposed name conflicts with existing code.\n"
        "Collisions (6) hidden=1 by zero-based line and UTF-16 column\n"
        "[variable] demo.m:0:14 A variable or parameter uses this name.\n"
        "[explicit_import] demo.m:1:15 An explicit import uses this name.\n"
        "[primary_function] demo.m:0:9 The name conflicts with the primary function.\n"
        "[local_function] demo.m:5:9 A local function uses this name.\n"
        "[nested_function] demo.m:4:13 A nested function uses this name."
    )
    assert "ignored" not in rendered

    # a ranged record outside the first five displayed examples does not add the coordinate heading
    resource_records = [
        {"kind": "resource_conflict", "uri": (root / f"+pkg{index}").as_uri(), "causes": ["destination_exists"]} for index in range(5)
    ]
    server.send_request.return_value = {**server.send_request.return_value, "collisions": [*resource_records, records[0]]}
    limited = ls.get_authoritative_mutations().plan_rename(_mutation_position(ls, target.name), "taken")
    assert isinstance(limited, RenameRefusal)
    limited_message = LanguageServerCodeEditor._format_mutation_refusal("helper", limited)
    assert "Collisions (6)\n" in limited_message
    assert "zero-based line" not in limited_message
    assert "demo.m:5:9" not in limited_message


def test_matlab_rename_class_binding_conflicts_render_exact_ranges_and_hidden_counts(tmp_path: pathlib.Path) -> None:
    """Class binding kinds render at declaration coordinates and count excluded class files once as hidden."""
    from serena.code_editor import LanguageServerCodeEditor

    ls, server, root = _setup_mutation_server(tmp_path)
    target = root / "@Tray" / "Tray.m"
    target.parent.mkdir()
    target.write_bytes(b"classdef Tray\nend\n")
    ignored = root / "@Tray" / "holdItem.m"
    ignored.write_bytes(b"function holdItem(obj)\nend\n")
    cast(Any, ls).is_ignored_path = lambda path, **_kwargs: pathlib.Path(path).name == "holdItem.m"

    server.send_request.return_value = {
        "outcome": "refused",
        "code": "rejected",
        "reasonCode": "rename_collision",
        "scan": "complete",
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedCandidates": [],
        "blockingSites": [],
        "collisions": [
            {
                "kind": "binding_conflict",
                "bindingKind": "method",
                "uri": ignored.as_uri(),
                "range": {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 17}},
            }
        ],
    }
    target_rel = target.relative_to(root).as_posix()
    hidden_result = ls.get_authoritative_mutations().plan_rename(_mutation_position(ls, target_rel), "holdItem")
    assert isinstance(hidden_result, RenameRefusal)
    assert hidden_result.collisions == ()
    assert hidden_result.dropped_collisions == ("ignored_path",)
    assert LanguageServerCodeEditor._format_mutation_refusal("work", hidden_result) == (
        "Cannot safely rename work (rejected). The proposed name conflicts with existing code.\nCollisions (1) hidden=1"
    )

    class_cases = [
        ("class_name", 0, 9, 13, "The name conflicts with the class name."),
        ("method", 2, 19, 28, "A method uses this name."),
        ("property", 3, 8, 14, "A property uses this name."),
        ("event", 5, 4, 13, "An event uses this name."),
        ("enumeration_member", 7, 4, 13, "An enumeration member uses this name."),
    ]
    server.send_request.return_value = {
        **server.send_request.return_value,
        "collisions": [
            {
                "kind": "binding_conflict",
                "bindingKind": kind,
                "uri": target.as_uri(),
                "range": {"start": {"line": line, "character": start}, "end": {"line": line, "character": end}},
            }
            for kind, line, start, end, _ in class_cases
        ],
    }
    result = ls.get_authoritative_mutations().plan_rename(_mutation_position(ls, target_rel), "Tray")
    assert isinstance(result, RenameRefusal)
    assert result.dropped_collisions == ()
    rendered = LanguageServerCodeEditor._format_mutation_refusal("work", result)
    tray_disp = str(pathlib.Path(target_rel))
    assert rendered == "\n".join(
        [
            "Cannot safely rename work (rejected). The proposed name conflicts with existing code.",
            "Collisions (5) by zero-based line and UTF-16 column",
            *(f"[{kind}] {tray_disp}:{line}:{start} {message}" for kind, line, start, _end, message in class_cases),
        ]
    )


def test_matlab_rename_exact_import_mixed_hidden_import_counts_once(tmp_path: pathlib.Path) -> None:
    """Case 241 with demo.m excluded keeps four total collisions, hides one import, and shows three side.m findings."""
    from serena.code_editor import LanguageServerCodeEditor

    ls, server, root = _setup_mutation_server(tmp_path)
    for rel_path, source in {
        "+pkg/oldFn.m": "function oldFn()\nend\n",
        "+other/taken.m": "function taken()\nend\n",
        "demo.m": "function demo()\n    import other.taken\n    import pkg.oldFn\n    oldFn(); taken(); taken();\nend\n",
        "side.m": "function side(taken)\n    import pkg.oldFn\n    oldFn(); oldFn();\nend\n",
    }.items():
        path = root / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
    cast(Any, ls).is_ignored_path = lambda path, **_kwargs: pathlib.Path(path).name == "demo.m"

    def collision(kind: str, rel_path: str, line: int, start_col: int, end_col: int, binding_kind: str | None = None) -> dict[str, Any]:
        record: dict[str, Any] = {
            "kind": "site_conflict" if kind.startswith("step") else kind,
            "uri": (root / rel_path).as_uri(),
            "range": {"start": {"line": line, "character": start_col}, "end": {"line": line, "character": end_col}},
        }
        if kind.startswith("step"):
            record["cause"] = kind
        if binding_kind is not None:
            record["bindingKind"] = binding_kind
        return record

    server.send_request.return_value = {
        "outcome": "refused",
        "code": "rejected",
        "reasonCode": "rename_collision",
        "scan": "complete",
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedCandidates": [],
        "blockingSites": [],
        "collisions": [
            collision("binding_conflict", "demo.m", 1, 17, 22, "explicit_import"),
            collision("binding_conflict", "side.m", 0, 14, 19, "variable"),
            collision("step1_variable_capture", "side.m", 2, 4, 9),
            collision("step1_variable_capture", "side.m", 2, 13, 18),
        ],
    }
    result = ls.get_authoritative_mutations().plan_rename(_mutation_position(ls, "side.m"), "taken")
    assert isinstance(result, RenameRefusal)
    assert result.dropped_collisions == ("ignored_path",)
    assert len(result.collisions) == 3

    rendered = LanguageServerCodeEditor._format_mutation_refusal("oldFn", result)
    assert rendered == (
        "Cannot safely rename oldFn (rejected). The proposed name conflicts with existing code.\n"
        "Collisions (4) hidden=1 by zero-based line and UTF-16 column\n"
        "[variable] side.m:0:14 A variable or parameter uses this name.\n"
        "[step1_variable_capture] side.m:2:4 A variable would take precedence.\n"
        "[step1_variable_capture] side.m:2:13 A variable would take precedence."
    )
    assert "demo.m" not in rendered and "explicit_import" not in rendered and "file://" not in rendered


def test_matlab_rename_resource_conflicts_reject_malformed_records_before_admission(tmp_path: pathlib.Path) -> None:
    """Standalone v42 filesystem kinds and malformed resource records fail even inside ignored folders."""
    ls, server, root = _setup_mutation_server(tmp_path)
    target = root / "demo.m"
    target.write_bytes(b"function demo()\nend\n")
    ignored = root / "ignored" / "freshName.m"
    ignored.parent.mkdir()
    ignored.write_bytes(b"function freshName()\nend\n")
    cast(Any, ls).is_ignored_path = lambda path, **_kwargs: pathlib.Path(path).parts[0] == "ignored"
    base: dict[str, Any] = {
        "outcome": "refused",
        "code": "rejected",
        "reasonCode": "rename_collision",
        "scan": "complete",
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedCandidates": [],
        "blockingSites": [],
    }
    malformed: list[dict[str, Any]] = [
        {"uri": ignored.as_uri(), "kind": "destination_exists"},
        {"uri": ignored.as_uri(), "kind": "filesystem_shadowing"},
        {"kind": "resource_conflict", "uri": ignored.as_uri(), "causes": []},
        {"kind": "resource_conflict", "uri": ignored.as_uri(), "causes": ["destination_exists", "destination_exists"]},
        {"kind": "resource_conflict", "uri": ignored.as_uri(), "causes": ["filesystem_shadowing", "destination_exists"]},
        {"kind": "resource_conflict", "uri": ignored.as_uri(), "causes": ["unknown"]},
        {"kind": "resource_conflict", "uri": ignored.as_uri(), "causes": "destination_exists"},
        {
            "kind": "resource_conflict",
            "uri": ignored.as_uri(),
            "causes": ["destination_exists"],
            "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 4}},
        },
        {"kind": "resource_conflict", "uri": ignored.as_uri(), "causes": ["destination_exists"], "relatedUri": target.as_uri()},
        {"kind": "resource_conflict", "uri": ignored.as_uri(), "causes": ["destination_exists"], "message": "Unexpected"},
    ]
    for collision in malformed:
        server.send_request.return_value = {**base, "collisions": [collision]}
        with pytest.raises(SolidLSPException, match="Invalid matlab/planMutation response"):
            ls.get_authoritative_mutations().plan_rename(_mutation_position(ls, target.name), "freshName")


def test_matlab_rename_resource_conflicts_admit_each_path_once_and_limit_visible_examples(tmp_path: pathlib.Path) -> None:
    """Hidden two-cause resources count once, ordinary collisions keep locations, and hidden records never use visible slots."""
    from serena.code_editor import LanguageServerCodeEditor

    ls, server, root = _setup_mutation_server(tmp_path)
    target = root / "demo.m"
    target.write_bytes(b"function demo()\nend\n")
    cast(Any, ls).is_ignored_path = lambda path, **_kwargs: pathlib.Path(path).parts[0] == "ignored"
    hidden = root / "ignored" / "freshName.m"
    hidden.parent.mkdir()
    hidden.write_bytes(b"function freshName()\nend\n")
    for index in range(6):
        (root / f"+pkg{index}").mkdir()
    (root / "competitor.m").write_bytes(b"function competitor()\nend\n")

    explanations = {
        ("destination_exists",): "The destination already exists.",
        ("filesystem_shadowing",): "The destination conflicts with an existing file or folder.",
        ("destination_exists", "filesystem_shadowing"): "The destination exists and shadows the proposed name.",
    }
    records: list[dict[str, Any]] = [
        {"kind": "resource_conflict", "uri": hidden.as_uri(), "causes": ["destination_exists", "filesystem_shadowing"]}
    ]
    for index, causes in enumerate(explanations):
        records.append({"kind": "resource_conflict", "uri": (root / f"+pkg{index}").as_uri(), "causes": list(causes)})
    records.append(
        {
            "uri": (root / "competitor.m").as_uri(),
            "kind": "site_conflict",
            "cause": "step6_private_function_capture",
            "range": {"start": {"line": 3, "character": 9}, "end": {"line": 3, "character": 18}},
            "relatedUri": (root / "+pkg5").as_uri(),
        }
    )
    records.extend(
        {"kind": "resource_conflict", "uri": (root / f"+pkg{index}").as_uri(), "causes": ["destination_exists"]} for index in range(3, 6)
    )
    server.send_request.return_value = {
        "outcome": "refused",
        "code": "rejected",
        "reasonCode": "rename_collision",
        "scan": "complete",
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedCandidates": [],
        "blockingSites": [],
        "collisions": records,
    }
    result = ls.get_authoritative_mutations().plan_rename(_mutation_position(ls, target.name), "freshName")
    assert isinstance(result, RenameRefusal)
    assert result.dropped_collisions == ("ignored_path",)
    assert len(result.collisions) == 7
    for collision, causes in zip(result.collisions[:3], explanations, strict=True):
        assert isinstance(collision, RenameResourceConflict)
        assert collision.kind == "resource_conflict"
        assert collision.causes == causes
        assert collision.message == explanations[causes]
    ordinary = result.collisions[3]
    assert isinstance(ordinary, RenameSiteConflict)
    assert ordinary.cause == "step6_private_function_capture"
    assert ordinary.range.start.line == 3
    assert ordinary.related_path == "+pkg5"

    rendered = LanguageServerCodeEditor._format_mutation_refusal("demo", result)
    assert "Collisions (8) hidden=1 by zero-based line and UTF-16 column" in rendered
    lines = rendered.splitlines()[2:]
    assert len(lines) == 5
    assert lines[0] == "[destination_exists] +pkg0 The destination already exists."
    assert lines[1] == "[filesystem_shadowing] +pkg1 The destination conflicts with an existing file or folder."
    assert lines[2] == "[destination_exists, filesystem_shadowing] +pkg2 The destination exists and shadows the proposed name."
    assert lines[3] == "[step6_private_function_capture] competitor.m:3:9 (also +pkg5) A private function would take precedence."
    assert lines[4] == "[destination_exists] +pkg3 The destination already exists."
    assert "freshName" not in rendered and "file://" not in rendered


def test_matlab_refusal_requires_a_known_candidate_cause(tmp_path: pathlib.Path) -> None:
    """The client can explain a partial scan only with a recognized cause."""
    ls, server, root = _setup_mutation_server(tmp_path)
    target = root / "demo.m"
    target.write_bytes(b"function demo()\nend\n")
    caller = root / "caller.m"
    caller.write_bytes(b"demo();\n")
    candidate = {
        "uri": caller.as_uri(),
        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 4}},
        "expression": "demo",
    }
    refusal = {
        "outcome": "refused",
        "code": "partial",
        "reasonCode": "references_incomplete",
        "scan": "partial",
        "failedFiles": [],
        "skippedFiles": [],
        "blockingSites": [],
    }
    planner = ls.get_authoritative_mutations()
    position = _mutation_position(ls, target.name)
    server.send_request.return_value = {**refusal, "unresolvedCandidates": [{**candidate, "causeCode": "unverified_reference"}]}
    result = planner.plan_safe_delete(position)
    assert isinstance(result, SafeDeleteRefusal)
    assert result.scan == "partial"
    (retained,) = result.unresolved_candidates
    assert retained.relative_path == caller.name and retained.expression == "demo"
    assert retained.cause_code == "unverified_reference"
    assert retained.reason == "MATLAB could not verify the reference."

    for details in (
        {"causeCode": "unknown"},
        {"causeCode": "script_execution"},
        {"cause": "unverified_reference"},
        {"reason": "Unknown binding"},
    ):
        server.send_request.return_value = {**refusal, "unresolvedCandidates": [{**candidate, **details}]}
        with pytest.raises(SolidLSPException, match="Invalid matlab/planMutation"):
            planner.plan_safe_delete(position)


def test_matlab_plan_rename_surfaces_collisions_and_rejects_malformed_payloads(tmp_path: pathlib.Path) -> None:
    ls, server, root = _setup_mutation_server(tmp_path)
    old_file = root / "oldFn.m"
    old_file.write_text("function oldFn()\nend\n", encoding="utf-8")

    # retain the collision and its source location
    refusal = {
        "outcome": "refused",
        "code": "rejected",
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedCandidates": [],
        "reasonCode": "rename_collision",
        "scan": "complete",
        "blockingSites": [],
        "collisions": [
            {
                "uri": old_file.as_uri(),
                "range": {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 14}},
                "kind": "site_conflict",
                "cause": "step10_builtin_capture",
            },
            {
                "uri": old_file.as_uri(),
                "kind": "destination_conflict",
                "cause": "builtin_shadowing",
            },
        ],
    }
    server.send_request.return_value = refusal
    result = ls.get_authoritative_mutations().plan_rename(_mutation_position(ls, "oldFn.m"), "disp")
    assert isinstance(result, RenameRefusal)
    assert result.code == "rejected"
    assert result.reason_code == "rename_collision"
    assert result.scan == "complete"
    site_collision, dest_collision = result.collisions
    assert isinstance(site_collision, RenameSiteConflict)
    assert site_collision.kind == "site_conflict"
    assert site_collision.cause == "step10_builtin_capture"
    assert site_collision.relative_path == old_file.name
    assert site_collision.range.start == NavigationPosition(line=0, character=9)
    assert isinstance(dest_collision, RenameDestinationConflict)
    assert dest_collision.kind == "destination_conflict"
    assert dest_collision.cause == "builtin_shadowing"
    assert dest_collision.relative_path == old_file.name

    # reject contradictory plans and incomplete refusals
    valid_token = {"planId": "p1", "editDigest": "a" * 64, "resources": {"files": {}, "directories": []}}
    valid_edit = {
        "documentChanges": [
            {
                "kind": "rename",
                "oldUri": old_file.as_uri(),
                "newUri": (root / "newFn.m").as_uri(),
            }
        ]
    }
    valid_text_edit = {
        "range": {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 14}},
        "newText": "newFn",
    }
    bad_payloads: list[object] = [
        None,
        {"outcome": "bogus"},
        {"outcome": "planned", "workspaceEdit": valid_edit, "planToken": {**valid_token, "openedForPlanningUris": []}},
        {"outcome": "planned", "workspaceEdit": valid_edit, "planToken": valid_token, "code": "partial"},
        {"outcome": "planned", "workspaceEdit": valid_edit, "planToken": valid_token, "unresolvedCandidates": [{}]},
        # plans with forbidden diagnostic fields
        {"outcome": "planned", "reason": "nope", "workspaceEdit": valid_edit, "planToken": valid_token},
        {
            "outcome": "planned",
            "collisions": refusal["collisions"],
            "workspaceEdit": valid_edit,
            "planToken": valid_token,
        },
        # incompatible edits or missing plan token
        {
            "outcome": "planned",
            "workspaceEdit": {"changes": {}, "documentChanges": valid_edit["documentChanges"]},
            "planToken": valid_token,
        },
        {
            "outcome": "planned",
            "workspaceEdit": {"changes": None, "documentChanges": valid_edit["documentChanges"]},
            "planToken": valid_token,
        },
        {
            "outcome": "planned",
            "workspaceEdit": {"documentChanges": [{"kind": "delete", "uri": old_file.as_uri()}]},
            "planToken": valid_token,
        },
        {"outcome": "planned", "workspaceEdit": valid_edit},
        # Medium #2: mixed RenameFile + TextDocumentEdit entry MUST be rejected
        {
            "outcome": "planned",
            "workspaceEdit": {
                "documentChanges": [
                    {
                        "kind": "rename",
                        "oldUri": old_file.as_uri(),
                        "newUri": (root / "newFn.m").as_uri(),
                        "textDocument": {"uri": old_file.as_uri(), "version": None},
                        "edits": [valid_text_edit],
                    }
                ]
            },
            "planToken": valid_token,
        },
        # Medium #3: omitted/mistyped textDocument.version, explicit kind: None, RenameFile options: None
        {
            "outcome": "planned",
            "workspaceEdit": {"documentChanges": [{"textDocument": {"uri": old_file.as_uri()}, "edits": [valid_text_edit]}]},
            "planToken": valid_token,
        },
        {
            "outcome": "planned",
            "workspaceEdit": {
                "documentChanges": [{"textDocument": {"uri": old_file.as_uri(), "version": "1"}, "edits": [valid_text_edit]}]
            },
            "planToken": valid_token,
        },
        {
            "outcome": "planned",
            "workspaceEdit": {
                "documentChanges": [{"textDocument": {"uri": old_file.as_uri(), "version": True}, "edits": [valid_text_edit]}]
            },
            "planToken": valid_token,
        },
        {
            "outcome": "planned",
            "workspaceEdit": {
                "documentChanges": [{"kind": None, "textDocument": {"uri": old_file.as_uri(), "version": None}, "edits": [valid_text_edit]}]
            },
            "planToken": valid_token,
        },
        {
            "outcome": "planned",
            "workspaceEdit": {
                "documentChanges": [{"kind": "rename", "oldUri": old_file.as_uri(), "newUri": (root / "newFn.m").as_uri(), "options": None}]
            },
            "planToken": valid_token,
        },
        {**refusal, "workspaceEdit": valid_edit},
        {**refusal, "planToken": valid_token},
        {**refusal, "summary": None},
        {**refusal, "summary": "unexpected"},
        {**refusal, "code": "complete"},
        {**refusal, "reasonCode": "unknown"},
        {**refusal, "scan": "unknown"},
        {**refusal, "reason": "Unexpected free text"},
        {**refusal, "collisions": [{"uri": old_file.as_uri(), "kind": "unknown"}]},
        {**refusal, "collisions": [{"uri": old_file.as_uri(), "kind": "builtin_shadowing", "message": "Unexpected free text"}]},
        {**refusal, "failedFiles": None},
        {**refusal, "skippedFiles": None},
        {**refusal, "unresolvedCandidates": None},
        {**refusal, "unresolvedCandidates": [{}]},
        {**refusal, "collisions": None},
        {k: v for k, v in refusal.items() if k != "collisions"},
        {k: v for k, v in refusal.items() if k != "blockingSites"},
        {**refusal, "collisions": [{"uri": old_file.as_uri(), "kind": "string_dispatch_reference"}]},
    ]
    for bad_payload in bad_payloads:
        server.send_request.return_value = bad_payload
        with pytest.raises(SolidLSPException, match="Invalid matlab/planMutation response"):
            ls.get_authoritative_mutations().plan_rename(_mutation_position(ls, "oldFn.m"), "newFn")


def _setup_definition_with_status_server(
    tmp_path: pathlib.Path,
    *,
    index_workspace: bool = True,
) -> tuple[MatlabLanguageServer, Mock, pathlib.Path]:
    language_server, server, _handlers = _start_mock_matlab_server(
        tmp_path,
        _valid_protocol_capabilities(),
        custom_settings={"index_workspace": index_workspace},
    )
    root = tmp_path / "repo"

    @contextmanager
    def open_file(_relative_path: str):
        yield Mock()

    ls_any = cast(Any, language_server)
    ls_any.open_file = open_file
    ls_any.is_ignored_path = Mock(side_effect=lambda rel_path, **_kwargs: str(rel_path).replace("\\", "/").startswith("ignored/"))
    return language_server, server, root


def test_matlab_definition_with_status_parses_all_statuses_and_validates_invariants(tmp_path: pathlib.Path) -> None:
    ls, server, root = _setup_definition_with_status_server(tmp_path, index_workspace=False)
    target_file = root / "validate.m"
    target_file.write_bytes(b"classdef validate\n    methods (Static)\n        function finiteRealScalar(x)\n        end\n    end\nend\n")
    caller_file = root / "caller.m"
    caller_file.write_bytes(b"validate.finiteRealScalar(1);\n")
    ignored_file = root / "ignored" / "hidden.m"
    ignored_file.parent.mkdir(parents=True, exist_ok=True)
    ignored_file.write_bytes(b"function hidden()\nend\n")

    # 1. Resolved in-repo location (works even when index_workspace=False!)
    server.send_request.return_value = {
        "status": "resolved",
        "declarationIds": ["e0"],
        "files": [
            {
                "revision": _v6_closed_source(target_file),
                "entities": [
                    _v6_symbol_entity(
                        "e0",
                        target_file,
                        "finiteRealScalar",
                        kind=6,
                        rng={"start": {"line": 2, "character": 8}, "end": {"line": 3, "character": 11}},
                        sel_rng={"start": {"line": 2, "character": 17}, "end": {"line": 2, "character": 33}},
                    )
                ],
            }
        ],
    }
    res = ls.request_definition_with_status("caller.m", 0, 12)
    assert res.status == "resolved"
    assert len(res.locations) == 1
    assert res.locations[0]["relativePath"] == "validate.m"
    assert res.locations[0]["range"]["start"]["line"] == 2

    # 2. External MATLAB/toolbox target (file-backed and metadata-backed through both projections)
    outside_toolbox = tmp_path / "toolbox" / "TestCase.m"
    outside_toolbox.parent.mkdir(parents=True, exist_ok=True)
    outside_toolbox.write_bytes(b"classdef TestCase\nend\n")
    server.send_request.return_value = {
        "status": "external",
        "externalTarget": {
            "origin": "file",
            "qualifiedName": "matlab.unittest.TestCase",
            "uri": outside_toolbox.as_uri(),
            "kind": "class",
        },
        "reason": "Superclass matlab.unittest.TestCase is declared outside the workspace.",
        "files": [],
    }
    ext_res = ls.request_definition_with_status("caller.m", 0, 12)
    assert ext_res.status == "external"
    assert ext_res.locations == []
    assert ext_res.external_target is not None
    assert ext_res.external_target.origin == "file"
    assert ext_res.external_target.qualified_name == "matlab.unittest.TestCase"
    assert ext_res.external_target.kind == "class"
    assert ext_res.external_target.uri == outside_toolbox.as_uri()
    assert ext_res.external_target.fs_path is None

    ext_sym_res = ls.request_defining_symbol_with_status("caller.m", 0, 12)
    assert ext_sym_res.status == "external"
    assert ext_sym_res.external_target == ext_res.external_target

    server.send_request.return_value = {
        "status": "external",
        "externalTarget": {
            "origin": "metadata",
            "qualifiedName": "MetaOnly",
            "kind": "class",
        },
        "reason": "Class MetaOnly is an external MATLAB class.",
        "files": [],
    }
    meta_res = ls.request_definition_with_status("caller.m", 0, 12)
    meta_sym_res = ls.request_defining_symbol_with_status("caller.m", 0, 12)
    for proj in (meta_res, meta_sym_res):
        assert proj.status == "external"
        assert proj.external_target is not None
        assert proj.external_target.origin == "metadata"
        assert proj.external_target.qualified_name == "MetaOnly"
        assert proj.external_target.kind == "class"
        assert proj.external_target.uri is None
        assert proj.external_target.fs_path is None

    # 3. Unsupported dynamic receiver
    server.send_request.return_value = {
        "status": "unsupported",
        "reason": "Receiver 'u' has no statically known class type.",
        "files": [],
    }
    unsup_res = ls.request_definition_with_status("caller.m", 0, 12)
    assert unsup_res.status == "unsupported"
    assert unsup_res.locations == []
    assert "statically known" in (unsup_res.reason or "")

    # 4. Ambiguous wildcard/superclass resolution (local + metadata external + label candidates through both projections)
    server.send_request.return_value = {
        "status": "ambiguous",
        "ambiguityCodes": ["wildcard_import"],
        "candidates": [
            {"kind": "local", "label": "pkgA.compute", "entityId": "e0"},
            {
                "kind": "external",
                "label": "MetaOnly",
                "externalTarget": {"origin": "metadata", "qualifiedName": "MetaOnly", "kind": "class"},
            },
            {"kind": "label", "label": "pkgB.compute"},
            {"kind": "local", "label": "hidden", "entityId": "e1"},
        ],
        "files": [
            {"revision": _v6_closed_source(target_file), "entities": [_v6_symbol_entity("e0", target_file, "compute")]},
            {"revision": _v6_closed_source(ignored_file), "entities": [_v6_symbol_entity("e1", ignored_file, "hidden")]},
        ],
    }
    amb_res = ls.request_definition_with_status("caller.m", 0, 12)
    amb_sym_res = ls.request_defining_symbol_with_status("caller.m", 0, 12)
    for proj in (amb_res, amb_sym_res):
        assert proj.status == "ambiguous"
        assert [c.label for c in proj.candidates] == ["pkgA.compute", "MetaOnly", "pkgB.compute"]
        assert proj.candidates[0].uri == target_file.as_uri()
        assert proj.candidates[0].range is not None and proj.candidates[0].range["start"]["line"] == 0
        assert proj.candidates[1].uri is None
        assert proj.candidates[1].external_target is not None
        assert proj.candidates[1].external_target.origin == "metadata"
        assert proj.candidates[1].external_target.qualified_name == "MetaOnly"
        assert proj.candidates[1].external_target.kind == "class"
        assert proj.candidates[2].uri is None and proj.candidates[2].range is None and proj.candidates[2].external_target is None
        assert len(proj.dropped_locations) == 1
        dropped = proj.dropped_locations[0]
        assert dropped.uri == "" and dropped.path is None and dropped.reason == "ignored_path"

    server.send_request.return_value = {
        "status": "ambiguous",
        "ambiguityCodes": ["import_scope"],
        "candidates": [],
        "files": [],
    }
    for proj in (ls.request_definition_with_status("caller.m", 0, 12), ls.request_defining_symbol_with_status("caller.m", 0, 12)):
        assert proj.status == "ambiguous"
        assert proj.reason == "The imports in this scope do not identify one declaration."
        assert proj.candidates == []
        assert proj.dropped_locations == []

    # 5. Resolved payload whose entity URI is outside repository is refused by project admission (ValueError, never not_found)
    outside_file = tmp_path / "outside_toolbox.m"
    outside_file.write_bytes(b"function outside_toolbox()\nend\n")
    server.send_request.return_value = {
        "status": "resolved",
        "declarationIds": ["e0"],
        "files": [{"revision": _v6_closed_source(outside_file), "entities": [_v6_symbol_entity("e0", outside_file, "outside_toolbox")]}],
    }
    with pytest.raises(ValueError, match="outside_repository"):
        ls.request_definition_with_status("caller.m", 0, 12)

    # 6. Malformed payloads (including former v5 locations-only shape) MUST raise SolidLSPException
    bad_payloads: list[Any] = [
        None,
        [],
        # Former v5 location-only response shape MUST be rejected under exact v6
        {
            "status": "resolved",
            "locations": [
                {"uri": target_file.as_uri(), "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}}}
            ],
        },
        {"status": "bogus", "files": []},
        {"status": "resolved", "declarationIds": [], "files": []},
        {"status": "external", "reason": "missing externalTarget", "files": []},
        # Reject an untagged externalTarget
        {
            "status": "external",
            "reason": "untagged v8 target",
            "externalTarget": {"qualifiedName": "foo", "kind": "class"},
            "files": [],
        },
        {
            "status": "external",
            "externalTarget": {"origin": "metadata", "qualifiedName": "foo", "kind": "class"},
            "files": [],
        },
        {"status": "unsupported", "files": []},
        {
            "status": "ambiguous",
            "reason": "legacy free text",
            "ambiguityCodes": ["wildcard_import"],
            "candidates": [],
            "files": [],
        },
        {"status": "ambiguous", "ambiguityCodes": [], "candidates": [], "files": []},
        {"status": "ambiguous", "ambiguityCodes": ["wildcard_import", "wildcard_import"], "candidates": [], "files": []},
        {"status": "ambiguous", "ambiguityCodes": ["wildcard_import", "import_scope"], "candidates": [], "files": []},
        {"status": "ambiguous", "ambiguityCodes": ["unknown"], "candidates": [], "files": []},
        {
            "status": "not_found",
            "files": [{"revision": _v6_closed_source(target_file), "entities": [_v6_symbol_entity("e0", target_file, "x")]}],
        },
        {
            "status": "not_found",
            "files": [],
            "externalTarget": {"origin": "builtin", "qualifiedName": "plot", "kind": "builtin"},
        },
        {"status": "unsupported", "reason": "Dynamic receiver", "files": [], "candidates": []},
    ]
    for bad in bad_payloads:
        server.send_request.return_value = bad
        with pytest.raises(SolidLSPException, match="Invalid matlab/definitionWithStatus response"):
            ls.request_definition_with_status("caller.m", 0, 12)


def test_matlab_definition_error_formatting(tmp_path: pathlib.Path) -> None:
    from serena.repl.api.lsp_api import LspApi
    from serena.symbol import DefiningLanguageServerSymbolResult
    from solidlsp.ls import DefinitionCandidate, ExternalDefinitionTarget

    ext_msg = LspApi._format_unresolved_declaration_error(
        DefiningLanguageServerSymbolResult(
            symbol=None,
            status="external",
            external_target=ExternalDefinitionTarget(
                qualified_name="matlab.unittest.TestCase",
                fs_path="C:/MATLAB/toolbox/TestCase.m",
                kind="class",
            ),
            reason="External class",
        ),
        "tests/TestA.m",
        0,
        22,
    )
    assert "matlab.unittest.TestCase" in ext_msg
    assert "outside the repository" in ext_msg
    assert "TestCase.m" in ext_msg

    meta_msg = LspApi._format_unresolved_declaration_error(
        DefiningLanguageServerSymbolResult(
            symbol=None,
            status="external",
            external_target=ExternalDefinitionTarget(
                qualified_name="MetaOnly",
                origin="metadata",
                kind="class",
            ),
            reason="External metadata class",
        ),
        "caller.m",
        2,
        8,
    )
    assert "MetaOnly" in meta_msg
    assert "metadata" in meta_msg
    assert "file://" not in meta_msg

    unsup_msg = LspApi._format_unresolved_declaration_error(
        DefiningLanguageServerSymbolResult(symbol=None, status="unsupported", reason="Dynamic receiver u.step"),
        "caller.m",
        3,
        6,
    )
    assert "(unsupported)" in unsup_msg and "Dynamic receiver" in unsup_msg

    from solidlsp.navigation import DroppedReferenceLocation

    amb_msg = LspApi._format_unresolved_declaration_error(
        DefiningLanguageServerSymbolResult(
            symbol=None,
            status="ambiguous",
            reason="More than one wildcard import matches this name.",
            candidates=[DefinitionCandidate(label="pkgA.Widget")],
            dropped_locations=[DroppedReferenceLocation(uri="", reason="ignored_path")],
        ),
        "main.m",
        4,
        9,
    )
    assert "(ambiguous)" in amb_msg
    assert "The visible candidate is `pkgA.Widget`." in amb_msg
    assert "Project rules hide one other candidate." in amb_msg
    assert "pkgB" not in amb_msg

    not_found_msg = LspApi._format_unresolved_declaration_error(
        DefiningLanguageServerSymbolResult(symbol=None, status="not_found"),
        "caller.m",
        1,
        2,
    )
    assert "No symbol declaration found at the location of the regex match." in not_found_msg

    # Verify raw-symbol cache version bumped for Wave 7 SymbolKind.Event invalidation
    from unittest.mock import patch

    from solidlsp.ls_config import LanguageServerId

    _ls, _server, root = _setup_definition_with_status_server(tmp_path)
    with (
        patch.object(MatlabLanguageServer.DependencyProvider, "create_launch_command", return_value=["node", "dummy.js"]),
        patch.object(MatlabLanguageServer.DependencyProvider, "create_launch_command_env", return_value={}),
        patch.object(MatlabLanguageServer.DependencyProvider, "get_matlab_path", return_value="C:/MATLAB"),
    ):
        real_init_ls = MatlabLanguageServer(
            LanguageServerConfig(ls_id=LanguageServerId.MATLAB),
            str(root),
            SolidLSPSettings(),
        )
    assert real_init_ls._ls_specific_raw_document_symbols_cache_version == 3
    assert real_init_ls._raw_document_symbols_cache_version() == (2, 3)
    assert real_init_ls._document_symbols_cache_version() == (6, (2, 3))


def test_pyrefly_request_defining_symbol_no_recursion_and_normalizes_init() -> None:
    """Regression test for Finding #1: PyreflyLanguageServer.request_defining_symbol must not recurse."""
    from solidlsp.language_servers.pyrefly_server import PyreflyLanguageServer
    from solidlsp.ls import DefinitionLocationsResult
    from solidlsp.lsp_protocol_handler.lsp_types import SymbolKind

    pyrefly = object.__new__(PyreflyLanguageServer)
    pyrefly_any = cast(Any, pyrefly)
    pyrefly_any.server_started = True

    cls_sym: dict[str, Any] = {
        "name": "User",
        "kind": SymbolKind.Class,
        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 3, "character": 0}},
        "selectionRange": {"start": {"line": 0, "character": 6}, "end": {"line": 0, "character": 10}},
        "location": {
            "uri": "file:///repo/models.py",
            "relativePath": "models.py",
            "absolutePath": "/repo/models.py",
            "range": {"start": {"line": 0, "character": 6}, "end": {"line": 0, "character": 10}},
        },
        "children": [],
        "parent": None,
    }
    init_sym: dict[str, Any] = {
        "name": "__init__",
        "kind": SymbolKind.Method,
        "range": {"start": {"line": 1, "character": 4}, "end": {"line": 2, "character": 12}},
        "selectionRange": {"start": {"line": 1, "character": 8}, "end": {"line": 1, "character": 16}},
        "location": {
            "uri": "file:///repo/models.py",
            "relativePath": "models.py",
            "absolutePath": "/repo/models.py",
            "range": {"start": {"line": 1, "character": 8}, "end": {"line": 1, "character": 16}},
        },
        "children": [],
        "parent": cls_sym,
    }
    cls_sym["children"] = [init_sym]

    pyrefly_any.request_definition_with_status = Mock(
        return_value=DefinitionLocationsResult(
            locations=[init_sym["location"]],
            status="resolved",
        )
    )
    pyrefly_any._request_symbol_at_location = Mock(return_value=init_sym)

    # Both legacy and status entry points MUST succeed without RecursionError and normalize __init__ -> User!
    sym = pyrefly.request_defining_symbol("caller.py", 5, 10)
    assert sym is not None and sym["name"] == "User"

    status_res = pyrefly.request_defining_symbol_with_status("caller.py", 5, 10)
    assert status_res.status == "resolved"
    assert status_res.symbol is not None and status_res.symbol["name"] == "User"


def test_matlab_definition_symlink_or_junction_escape_rejected(tmp_path: pathlib.Path) -> None:
    """In-repo symlink/junction escaping workspace root is refused by project admission."""
    import subprocess

    ls, server, root = _setup_definition_with_status_server(tmp_path)
    (root / "caller.m").write_bytes(b"secret();\n")
    ext_dir = tmp_path / "outside_toolbox"
    ext_dir.mkdir()
    ext_file = ext_dir / "secret.m"
    ext_file.write_bytes(b"function secret()\nend\n")

    link_dir = root / "linked_ext"
    created = False
    try:
        link_dir.symlink_to(ext_dir, target_is_directory=True)
        created = True
    except OSError:
        if os.name == "nt":
            proc = subprocess.run(["cmd", "/c", "mklink", "/J", str(link_dir), str(ext_dir)], capture_output=True, check=False)
            created = proc.returncode == 0
    if not created:
        pytest.skip("Neither symlinks nor Windows junctions can be created in this environment")

    escaped_path = link_dir / "secret.m"
    server.send_request.return_value = {
        "status": "resolved",
        "declarationIds": ["e0"],
        "files": [{"revision": _v6_closed_source(escaped_path), "entities": [_v6_symbol_entity("e0", escaped_path, "secret")]}],
    }

    with pytest.raises(ValueError, match="outside_repository"):
        ls.request_definition_with_status("caller.m", 0, 4)


def test_lsp_api_find_declaration_converts_non_bmp_column_to_utf16() -> None:
    """Regression test for Finding #16: LspApi.find_declaration converts code-point col -> UTF-16 col."""
    from serena.repl.api.lsp_api import LspApi
    from serena.symbol import DefiningLanguageServerSymbolResult

    api = object.__new__(LspApi)
    api_any = cast(Any, api)
    mock_project = Mock()
    api_any._get_project = Mock(return_value=mock_project)

    # Line has astral emoji `😀` (1 Python code point, 2 UTF-16 code units) before `foo()`
    file_text = 'x = "😀"; foo();\n'
    mock_editor = Mock()
    mock_editor.read_file = Mock(return_value=file_text)
    api_any._create_ls_code_editor = Mock(return_value=mock_editor)

    captured: dict[str, Any] = {}

    def fake_find_decl(*, relative_file_path: str, line: int, column: int, include_body: bool):
        captured["line"] = line
        captured["column"] = column
        return DefiningLanguageServerSymbolResult(symbol=None, status="not_found")

    mock_retriever = Mock()
    mock_retriever.find_declaration_with_status = fake_find_decl
    api_any._create_symbol_retriever = Mock(return_value=mock_retriever)

    with pytest.raises(ValueError, match="No symbol declaration found"):
        api.find_declaration("emoji.m", r"(foo)\(\)")

    # Python code-point index of `foo` is 9 (`x = "😀"; ` = 9 code points), UTF-16 offset is 10!
    assert captured == {"line": 0, "column": 10}


def _field_position(ls: MatlabLanguageServer, path: str, line: int = 0, character: int = 0) -> BoundPositionTarget:
    source, _ = ls.get_authoritative_navigation().capture_source_view(path)
    return BoundPositionTarget(source=source, position=NavigationPosition(line=line, character=character))


def test_field_path_index_workspace_and_started_guards(tmp_path: pathlib.Path) -> None:
    ls_no_idx, mock_no_idx, _ = _start_mock_matlab_server(
        tmp_path,
        _valid_protocol_capabilities(textDocumentSync=1),
        custom_settings={"index_workspace": False},
    )
    assert ls_no_idx._is_index_workspace_enabled() is False
    (pathlib.Path(ls_no_idx.repository_root_path) / "foo.m").write_bytes(b"cfg.a = 1;")
    cast(Any, ls_no_idx).is_ignored_path = Mock(return_value=False)
    target = _field_position(ls_no_idx, "foo.m")
    res_no_idx = ls_no_idx.request_field_path_usages_with_status(target)
    assert res_no_idx.status == "unsupported"
    assert res_no_idx.producer_status == "unsupported"
    assert res_no_idx.reader_status == "unsupported"
    assert res_no_idx.existence_check_status == "unsupported"
    assert "index_workspace" in (res_no_idx.coverage.unsupported_reason or "")
    mock_no_idx.send_request.assert_not_called()

    # Pre-start server_started=False must raise SolidLSPException before index_workspace short-circuits
    ls_no_idx.server_started = False
    with pytest.raises(SolidLSPException, match="Language Server not started"):
        ls_no_idx.request_field_path_usages_with_status(target)


def _field_producer_response(tmp_path: pathlib.Path) -> tuple[MatlabLanguageServer, BoundPositionTarget, pathlib.Path, dict[str, Any]]:
    """Set up a field read and a producer in a separate file with UTF-16 coordinates."""
    ls, server, _ = _start_mock_matlab_server(tmp_path, _valid_protocol_capabilities(textDocumentSync=1))
    cast(Any, ls).is_ignored_path = Mock(return_value=False)
    root = pathlib.Path(ls.repository_root_path)
    selector = root / "read.m"
    selector.write_bytes(b"x = c.a;\n")
    target = _field_position(ls, selector.name, 0, 6)
    producer = root / "make.m"
    producer.write_bytes('function c = make()\r\n"\U0001f600"; c.a = 1;\r\nend\r\n'.encode("utf-8-sig"))
    sources = [_make_closed_source_record(selector), _make_closed_source_record(producer)]
    location = {"start": {"line": 1, "character": 8}, "end": {"line": 1, "character": 9}}
    response: dict[str, Any] = {
        "outcome": "analyzed",
        "workspaceScope": "closed_world_indexed_workspace",
        "unresolvedCandidateCount": 0,
        "coverageCauses": [],
        "sources": sources,
        "query": {
            "sourceId": 0,
            "range": {"start": {"line": 0, "character": 6}, "end": {"line": 0, "character": 7}},
            "rootVariable": "c",
            "segments": ["a"],
            "enclosingScope": "read",
            "origins": ["make:c"],
        },
        "siteContexts": [
            {
                "sourceId": 1,
                "expression": "c.a = 1",
                "enclosingScope": "make",
                "syntaxKind": "dotted_write",
                "conditional": False,
            }
        ],
        "producers": [{"contextId": 0, "range": location, "matchRole": "exact", "originLabel": "make:c"}],
        "readers": [],
        "existenceChecks": [],
        "unresolvedCandidates": [],
        "failedFiles": [],
        "skippedFiles": [],
    }
    server.send_request.return_value = response
    return ls, target, producer, response


@pytest.mark.parametrize(
    "case",
    [
        "missing_table",
        "missing_producer",
        "extra_source",
        "duplicate_record",
        "duplicate_alias",
        "invalid_authority",
        "invalid_escape",
        "raw_tab",
        "encoded_backslash",
        "nonzero_query_source",
        "wrong_target",
        "mixed_record",
        "bad_digest",
        "excess_column",
        "split_surrogate",
        "stale_producer",
    ],
)
def test_field_path_requires_verified_locations(tmp_path: pathlib.Path, case: str) -> None:
    """Check source coverage, local drift and exact UTF-16 coordinates on a cross-file producer."""
    from solidlsp.ls_exceptions import StaleSymbolSourceError

    ls, target, producer, response = _field_producer_response(tmp_path)
    sources = response["sources"]
    location = response["producers"][0]["range"]
    assert ls.request_field_path_usages_with_status(target).producers[0].range == location

    # vary one property of a previously accepted result
    if case == "missing_table":
        del response["sources"]
    elif case == "missing_producer":
        sources.pop()
    elif case == "extra_source":
        unrelated = producer.with_name("other.m")
        unrelated.write_bytes(b"x = 1;\n")
        sources.append(_make_closed_source_record(unrelated))
    elif case == "duplicate_record":
        sources.append(sources[1].copy())
    elif case == "duplicate_alias":
        sources.append({**sources[1], "uri": producer.as_uri().replace("/make.m", "/%6Dake.m")})
    elif case == "nonzero_query_source":
        sources.reverse()
        response["query"]["sourceId"] = 1
        response["siteContexts"][0]["sourceId"] = 0
    elif case in ("invalid_authority", "invalid_escape"):
        sources[1]["uri"] = producer.as_uri().replace("make.m", "%ZZ.m") if case == "invalid_escape" else "file://[broken/x.m"
    elif case in ("raw_tab", "encoded_backslash"):
        suffix = "/ma\tke.m" if case == "raw_tab" else "%5Cmake.m"
        sources[1]["uri"] = producer.as_uri().replace("/make.m", suffix)
    elif case == "wrong_target":
        sources[0]["rawByteSha256"] = "0" * 64
    elif case == "mixed_record":
        sources[1]["openVersion"] = 0
    elif case == "bad_digest":
        sources[1]["rawByteSha256"] = "x" * 64
    elif case == "excess_column":
        location["end"]["character"] = 999
    elif case == "split_surrogate":
        location["start"]["character"] = 2
    elif case == "stale_producer":
        producer.write_bytes(producer.read_bytes().replace(b"c.a", b"c.b"))
        with pytest.raises(StaleSymbolSourceError):
            ls.request_field_path_usages_with_status(target)
        return

    with pytest.raises(SolidLSPException, match="Invalid matlab/fieldPathUsagesWithStatus response"):
        ls.request_field_path_usages_with_status(target)


@pytest.mark.parametrize("case", ["replaced_query", "duplicate_file"])
def test_field_workspace_alias_cannot_change_source_identity(tmp_path: pathlib.Path, case: str) -> None:
    """Check the submitted revision and unique source identities after workspace root resolution."""
    import subprocess

    ls, target, producer, response = _field_producer_response(tmp_path)
    alias = tmp_path / "alias"
    try:
        alias.symlink_to(producer.parent, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            pytest.skip("Cannot create a workspace alias")
        subprocess.run(["cmd", "/c", "mklink", "/J", str(alias), str(producer.parent)], check=True, capture_output=True)

    if case == "replaced_query":
        replacement = alias / "read.m"
        replacement.write_bytes(b"x = c.b;\n")
        response["sources"][0] = _make_closed_source_record(replacement)
    else:
        second = alias / producer.name
        response["sources"].append(_make_closed_source_record(second))
        contexts = response["siteContexts"]
        contexts.append({**contexts[0], "sourceId": 2})
        items = response["producers"]
        items.append({**items[0], "contextId": 1})

    with pytest.raises(SolidLSPException, match="Invalid matlab/fieldPathUsagesWithStatus response"):
        ls.request_field_path_usages_with_status(target)


@pytest.mark.parametrize("deleted", ["query", "producer"])
def test_field_result_rejects_deleted_closed_source(tmp_path: pathlib.Path, deleted: str) -> None:
    """A deleted source invalidates the answer even if the other sources still match."""
    from solidlsp.ls_exceptions import StaleSymbolSourceError

    ls, target, producer, _ = _field_producer_response(tmp_path)
    path = pathlib.Path(target.source.absolute_path) if deleted == "query" else producer
    path.unlink()

    with pytest.raises(StaleSymbolSourceError):
        ls.request_field_path_usages_with_status(target)


def test_filtered_field_query_precedes_dependent_source_reads(tmp_path: pathlib.Path) -> None:
    """An excluded query returns a policy refusal even when another source changed."""
    ls, target, producer, payload = _field_producer_response(tmp_path)
    outside = tmp_path / "outside.m"
    outside.write_bytes(b"x = c.a;")
    payload["sources"][0] = _make_closed_source_record(outside)
    producer.write_bytes(b"c.a = 2;")

    result = ls.request_field_path_usages_with_status(target, include_snippets=True)
    assert result.status == "unsupported"
    assert result.dropped_locations[0].reason == "outside_repository"


def test_closed_field_record_expires_at_did_open(tmp_path: pathlib.Path) -> None:
    """A local buffer becomes authoritative at didOpen, including at version zero."""
    from solidlsp.ls import LSPFileBuffer
    from solidlsp.ls_exceptions import StaleSymbolSourceError

    ls, target, producer, _ = _field_producer_response(tmp_path)
    buffer = LSPFileBuffer(
        abs_path=producer,
        uri=producer.as_uri(),
        encoding="utf-8",
        version=0,
        language_id="matlab",
        ref_count=1,
        language_server=ls,
        open_in_ls=False,
    )
    ls.open_file_buffers = {producer.as_uri(): buffer}
    assert ls.request_field_path_usages_with_status(target).status == "complete"

    buffer.ensure_open_in_ls()
    with pytest.raises(StaleSymbolSourceError):
        ls.request_field_path_usages_with_status(target)


def test_field_path_snippet_uses_the_verified_buffer(tmp_path: pathlib.Path) -> None:
    """Use the open text even when the on-disk line differs and reject subsequent changes."""
    import hashlib

    from solidlsp.ls import LSPFileBuffer
    from solidlsp.ls_exceptions import StaleSymbolSourceError

    ls, target, producer, response = _field_producer_response(tmp_path)
    line = '"\U0001f600"; c.a = 1;'
    text = f"\ufefffunction c = make()\r\n{line}\r\nend\r\n"
    producer.write_bytes(b"function c = make()\nc.b = 99;\nend\n")
    buffer = LSPFileBuffer(
        abs_path=producer,
        uri=producer.as_uri(),
        encoding="utf-8",
        version=5,
        language_id="matlab",
        ref_count=1,
        language_server=ls,
        open_in_ls=False,
    )
    buffer.contents = text
    buffer.ensure_open_in_ls()
    ls.open_file_buffers = {producer.as_uri(): buffer}
    response["sources"][1] = {
        "uri": producer.as_uri(),
        "lifecycleState": "open",
        "openVersion": buffer.version,
        "textUtf8Sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }

    result = ls.request_field_path_usages_with_status(target, include_snippets=True)
    assert result.producers[0].snippet == line
    assert result.producers[0].origin_label == "make:c"

    # a live document can outlast its file
    producer.unlink()
    still_open = ls.request_field_path_usages_with_status(target, include_snippets=True)
    assert still_open.status == "complete"
    assert still_open.producers[0].snippet == line

    buffer.contents = text.replace("c.a", "c.b")
    with pytest.raises(StaleSymbolSourceError):
        ls.request_field_path_usages_with_status(target)
    assert result.producers[0].snippet == line

    buffer.contents = text
    buffer.version += 1
    with pytest.raises(StaleSymbolSourceError):
        ls.request_field_path_usages_with_status(target)


def test_filtered_field_coverage_survives_copy(tmp_path: pathlib.Path) -> None:
    """Copying a filtered result preserves the warning and the affected category."""
    from dataclasses import replace
    from unittest.mock import MagicMock

    from serena.repl.api.lsp_api import LspFieldPathUsages, LspFieldPathUsagesRenderer

    # exclude the only confirmed producer from an otherwise complete analysis
    ls, target, producer, _ = _field_producer_response(tmp_path)
    cast(Any, ls).is_ignored_path = Mock(side_effect=lambda path, **_kwargs: path == producer.name)
    result = ls.request_field_path_usages_with_status(target)

    # inspect and render a copy as a REPL caller
    copied = replace(result, coverage=replace(result.coverage))
    assert copied.status == copied.producer_status == "partial"
    assert copied.reader_status == copied.existence_check_status == "complete"
    assert copied.coverage.filtered_occurrence_count == 1
    assert [(item.dimension, item.count) for item in copied.coverage.filtered] == [("producer", 1)]
    answer = LspFieldPathUsages(copied, LspFieldPathUsagesRenderer(MagicMock(), 150)).represent()
    assert answer.startswith("WARNING:") and "filtered_sites=1" in answer


def test_field_path_distinguishes_omitted_candidates_from_filtered_sites(tmp_path: pathlib.Path) -> None:
    """An omitted dynamic read and a filtered producer affect separate counts."""
    ls, target, producer, response = _field_producer_response(tmp_path)

    # provide a separate, verified source with 41 dynamic reads
    reads = producer.with_name("dynamic.m")
    expressions = [f"c.(k{i})" for i in range(41)]
    reads.write_text("".join(f"{expr};\n" for expr in expressions), encoding="utf-8")
    response["sources"].append(_make_closed_source_record(reads))
    response["coverageCauses"] = [{"kind": "unresolved_candidates", "affects": ["reader"]}]
    response["unresolvedCandidateCount"] = len(expressions)
    response["unresolvedCandidates"] = [
        {
            "sourceId": 2,
            "range": {"start": {"line": i, "character": 0}, "end": {"line": i, "character": len(expr)}},
            "expression": expr,
            "category": "reader",
            "kind": "dynamic_field_access",
        }
        for i, expr in enumerate(expressions[:40])
    ]

    # exclude a known producer without changing the server's findings
    cast(Any, ls).is_ignored_path = Mock(side_effect=lambda path, **_kwargs: path == producer.name)
    result = ls.request_field_path_usages_with_status(target)
    assert result.producer_status == result.reader_status == "partial"
    assert result.existence_check_status == "complete"
    assert result.coverage.causes == (FieldCoverageCause(kind="unresolved_candidates", affects=("reader",)),)
    assert result.coverage.filtered_occurrence_count == 1
    assert result.unresolved_candidate_count == 41
    assert result.unresolved_candidates_received == 40
    assert result.unresolved_candidates_omitted == 1
    assert result.unresolved_candidates_filtered == 0
    assert [candidate.expression for candidate in result.unresolved_candidates] == expressions[:40]


def test_field_path_response_validation_and_containment(tmp_path: pathlib.Path) -> None:
    ls, mock_server, _ = _start_mock_matlab_server(
        tmp_path,
        _valid_protocol_capabilities(textDocumentSync=1),
        ignored_paths=["ignored/**"],
    )
    repo_root = pathlib.Path(ls.repository_root_path)
    src_file = repo_root / "cfg.m"
    src_file.write_text("function c = cfg()\nc.a = 1;\nend\n", encoding="utf-8")
    ignored_dir = repo_root / "ignored"
    ignored_dir.mkdir()
    ignored_file = ignored_dir / "hidden.m"
    ignored_file.write_text("function f(c)\nx = c.a;\nend\n", encoding="utf-8")
    outside_file = tmp_path / "outside.m"
    outside_file.write_text("function g(c)\ny = c.a;\nend\n", encoding="utf-8")

    src_uri = src_file.resolve().as_uri()

    ls_any = cast(Any, ls)
    ls_any.is_ignored_path = Mock(side_effect=lambda rel_path, **_kwargs: str(rel_path).replace("\\", "/").startswith("ignored/"))
    target = _field_position(ls, "cfg.m", 1, 2)

    valid_range = {"start": {"line": 1, "character": 2}, "end": {"line": 1, "character": 3}}
    src_record = _make_closed_source_record(src_file)
    base_payload: dict[str, Any] = {
        "outcome": "analyzed",
        "workspaceScope": "closed_world_indexed_workspace",
        "unresolvedCandidateCount": 0,
        "coverageCauses": [],
        "sources": [src_record],
        "query": {
            "sourceId": 0,
            "range": valid_range,
            "rootVariable": "c",
            "segments": ["a"],
            "enclosingScope": "cfg",
            "origins": ["cfg:c"],
        },
        "siteContexts": [
            {
                "sourceId": 0,
                "expression": "c.a = 1",
                "enclosingScope": "cfg",
                "syntaxKind": "dotted_write",
                "conditional": False,
            }
        ],
        "producers": [{"contextId": 0, "range": valid_range, "matchRole": "exact"}],
        "readers": [],
        "existenceChecks": [],
        "unresolvedCandidates": [],
        "failedFiles": [],
        "skippedFiles": [],
    }

    # 1. Valid complete payload converts URIs to relative paths
    mock_server.send_request.return_value = base_payload
    res = ls.request_field_path_usages_with_status(target)
    assert res.status == "complete"
    assert res.query is not None
    assert res.query.relative_path == "cfg.m"
    assert res.query.segments == ("a",)
    assert res.query.display_path == "a"
    assert len(res.producers) == 1
    assert res.producers[0].context.relative_path == "cfg.m"
    assert res.dropped_locations == []

    # 2. Dropped reader occurrence (outside repo / ignored) downgrades ONLY readers + overall to partial;
    #    producers and existence_checks remain complete!
    outside_record = _make_closed_source_record(outside_file)
    payload_with_drops = {
        **base_payload,
        "sources": [src_record, outside_record, _make_closed_source_record(ignored_file)],
        "siteContexts": [
            *base_payload["siteContexts"],
            {
                "sourceId": 1,
                "expression": "c.a",
                "enclosingScope": "g",
                "syntaxKind": "dotted_read",
                "conditional": False,
            },
            {
                "sourceId": 2,
                "expression": "c.a",
                "enclosingScope": "f",
                "syntaxKind": "dotted_read",
                "conditional": False,
            },
        ],
        "readers": [
            {"contextId": 1, "range": valid_range, "matchRole": "exact"},
            {"contextId": 2, "range": valid_range, "matchRole": "exact"},
        ],
    }
    # an excluded location still needs a record but its local contents do not participate in verification
    mock_server.send_request.return_value = {**payload_with_drops, "sources": [src_record, outside_record]}
    with pytest.raises(SolidLSPException, match="Invalid matlab/fieldPathUsagesWithStatus response"):
        ls.request_field_path_usages_with_status(target)
    ignored_file.write_bytes(b"changed after indexing")
    mock_server.send_request.return_value = payload_with_drops
    res_dropped = ls.request_field_path_usages_with_status(target)
    assert res_dropped.status == "partial"
    assert res_dropped.producer_status == "complete"
    assert res_dropped.existence_check_status == "complete"
    assert res_dropped.reader_status == "partial"
    assert res_dropped.readers == []
    assert len(res_dropped.dropped_locations) == 2
    assert res_dropped.coverage.filtered_occurrence_count == 2
    assert res_dropped.unresolved_candidate_count == 0

    # 3. Dropped query location -> unsupported with dropped_locations populated
    payload_outside_query = {
        **base_payload,
        "sources": [outside_record, src_record],
        "siteContexts": [{**base_payload["siteContexts"][0], "sourceId": 1}],
    }
    mock_server.send_request.return_value = payload_outside_query
    res_q_drop = ls.request_field_path_usages_with_status(target)
    assert res_q_drop.status == "unsupported"
    assert len(res_q_drop.dropped_locations) == 1
    assert res_q_drop.dropped_locations[0].reason == "outside_repository"

    # retain the server total even if the only candidate is excluded
    reader_cause = {"kind": "unresolved_candidates", "affects": ["reader"]}
    payload_partial_cand_drop: dict[str, Any] = {
        **base_payload,
        "sources": [src_record, outside_record],
        "unresolvedCandidateCount": 1,
        "coverageCauses": [reader_cause],
        "unresolvedCandidates": [
            {
                "sourceId": 1,
                "range": valid_range,
                "expression": "privateConfig.(k)",
                "category": "reader",
                "kind": "dynamic_field_access",
            }
        ],
    }
    mock_server.send_request.return_value = payload_partial_cand_drop
    res_p_drop = ls.request_field_path_usages_with_status(target)
    assert res_p_drop.status == "partial"
    assert res_p_drop.producer_status == "complete"
    assert res_p_drop.existence_check_status == "complete"
    assert res_p_drop.reader_status == "partial"
    assert res_p_drop.unresolved_candidates == []
    assert len(res_p_drop.dropped_locations) == 1
    assert res_p_drop.unresolved_candidate_count == 1
    assert res_p_drop.unresolved_candidates_received == 1
    assert res_p_drop.unresolved_candidates_filtered == 1
    assert res_p_drop.unresolved_candidates_omitted == 0
    assert res_p_drop.coverage.filtered_occurrence_count == 0
    assert res_p_drop.coverage.causes == (FieldCoverageCause(kind="unresolved_candidates", affects=("reader",)),)
    assert "privateConfig" not in repr(res_p_drop)

    # workspace causes apply to all three categories independently of source admission
    all_categories = ["producer", "reader", "existence_check"]
    for kind in ("workspace_discovery", "release_unavailable"):
        mock_server.send_request.return_value = {
            **payload_partial_cand_drop,
            "coverageCauses": [reader_cause, {"kind": kind, "affects": all_categories}],
        }
        mixed = ls.request_field_path_usages_with_status(target)
        assert mixed.producer_status == mixed.reader_status == mixed.existence_check_status == "partial"
        assert mixed.unresolved_candidates_filtered == 1
        assert {(cause.kind, cause.affects) for cause in mixed.coverage.causes} == {
            ("unresolved_candidates", ("reader",)),
            (kind, tuple(all_categories)),
        }

    # upstream uncertainty also affects downstream readers and checks
    mock_server.send_request.return_value = {
        **payload_partial_cand_drop,
        "coverageCauses": [{"kind": "unresolved_candidates", "affects": all_categories}],
        "unresolvedCandidates": [{**payload_partial_cand_drop["unresolvedCandidates"][0], "category": "producer"}],
    }
    propagated = ls.request_field_path_usages_with_status(target)
    assert propagated.coverage.causes[0].affects == ("producer", "reader", "existence_check")
    assert propagated.reader_status == propagated.existence_check_status == "partial"

    # retain workspace diagnostics even when the selection is unsupported
    unsupported = {
        "outcome": "unsupported",
        "reason": "Not a field.",
        "failedFiles": [src_uri],
        "skippedFiles": [],
    }
    mock_server.send_request.return_value = unsupported
    unsupported_result = ls.request_field_path_usages_with_status(target)
    assert unsupported_result.status == "unsupported"
    assert unsupported_result.coverage.unsupported_reason == "Not a field."
    assert unsupported_result.failed_files == ["cfg.m"]
    assert (
        unsupported_result.producer_status == unsupported_result.reader_status == unsupported_result.existence_check_status == "unsupported"
    )

    # 4. Strict schema validation rejects contradictory / malformed payloads (#20)
    bad_payloads: list[object] = [
        "not-a-dict",
        {**unsupported, "sources": [src_record]},
        {**base_payload, "outcome": "bogus"},
        {**base_payload, "workspaceScope": "open_world"},
        {**base_payload, "reason": "Unexpected reason."},
        {**base_payload, "failedFiles": ["a.m"]},
        {**base_payload, "failedFiles": None},
        {k: v for k, v in base_payload.items() if k != "skippedFiles"},
        {key: value for key, value in base_payload.items() if key != "outcome"},
        {**base_payload, "readers": None},
        {**base_payload, "readers": {"items": []}},
        {key: value for key, value in base_payload.items() if key != "coverageCauses"},
        {key: value for key, value in base_payload.items() if key != "unresolvedCandidateCount"},
        {**base_payload, "unresolvedCandidateCount": False},
        {**payload_partial_cand_drop, "unresolvedCandidateCount": 2},
        {**payload_partial_cand_drop, "coverageCauses": [reader_cause, reader_cause]},
        {**payload_partial_cand_drop, "coverageCauses": [{"kind": "unknown", "affects": ["reader"]}]},
        {**payload_partial_cand_drop, "coverageCauses": [{**reader_cause, "affects": []}]},
        {**payload_partial_cand_drop, "coverageCauses": [{**reader_cause, "affects": ["reader", "reader"]}]},
        {**payload_partial_cand_drop, "coverageCauses": [{**reader_cause, "affects": ["consumed"]}]},
        {**payload_partial_cand_drop, "coverageCauses": [{**reader_cause, "expression": "c.(k)"}]},
        {**payload_partial_cand_drop, "failedFiles": ["a.m"]},
        {**payload_partial_cand_drop, "skippedFiles": ["b.m"]},
        {**payload_partial_cand_drop, "coverageCauses": [reader_cause, {"kind": "workspace_discovery", "affects": ["reader"]}]},
        {key: value for key, value in unsupported.items() if key != "reason"},
        {**unsupported, "reason": ""},
        {**unsupported, "producers": base_payload["producers"]},
        {**base_payload, "query": {**base_payload["query"], "segments": []}},
        {**base_payload, "query": {**base_payload["query"], "segments": [""]}},
        {**base_payload, "query": {**base_payload["query"], "uri": src_uri}},
        {**base_payload, "siteContexts": [{**base_payload["siteContexts"][0], "conditional": 1}]},
        {**base_payload, "siteContexts": [{**base_payload["siteContexts"][0], "syntaxKind": "bogus_syntax"}]},
        {**base_payload, "producers": [{**base_payload["producers"][0], "originLabel": None}]},
        {**base_payload, "producers": [{**base_payload["producers"][0], "matchRole": "bogus_role"}]},
        {
            **base_payload,
            "unresolvedCandidateCount": 2,
            "coverageCauses": [reader_cause],
            "unresolvedCandidates": [
                {
                    "sourceId": 0,
                    "range": valid_range,
                    "expression": "c.(k)",
                    "category": "reader",
                    "kind": "dynamic_field_access",
                },
                {
                    "sourceId": 0,
                    "range": valid_range,
                    "expression": "c.(k)",
                    "category": "reader",
                    "kind": "dynamic_field_access",
                },
            ],
        },
        {
            **base_payload,
            "unresolvedCandidateCount": 1,
            "coverageCauses": [reader_cause],
            "unresolvedCandidates": [
                {
                    "sourceId": 0,
                    "range": valid_range,
                    "expression": "c.(k)",
                    "category": "reader",
                    "kind": "dynamic_field_access",
                    "reason": "legacy wire prose forbidden in v56",
                }
            ],
        },
        {
            **base_payload,
            "unresolvedCandidateCount": 1,
            "coverageCauses": [reader_cause],
            "unresolvedCandidates": [
                {
                    "sourceId": 0,
                    "range": valid_range,
                    "expression": "c.(k)",
                    "category": "reader",
                    "kind": "not_a_v1_kind",
                }
            ],
        },
        {**base_payload, "outcome": ["unhashable_list"]},
        {**base_payload, "siteContexts": [{**base_payload["siteContexts"][0], "syntaxKind": ["bad"]}]},
        {**base_payload, "producers": [{**base_payload["producers"][0], "matchRole": {"bad": 1}}]},
        {
            **base_payload,
            "unresolvedCandidateCount": 1,
            "coverageCauses": [reader_cause],
            "unresolvedCandidates": [
                {
                    "sourceId": 0,
                    "range": valid_range,
                    "expression": "c.(k)",
                    "category": ["reader"],
                    "kind": "dynamic_field_access",
                }
            ],
        },
        {
            **base_payload,
            "unresolvedCandidateCount": 1,
            "coverageCauses": [reader_cause],
            "unresolvedCandidates": [
                {
                    "sourceId": 0,
                    "range": valid_range,
                    "expression": "c.(k)",
                    "category": "reader",
                    "kind": {"bad": 1},
                }
            ],
        },
    ]
    for invalid_id in (False, 0.0, "0", None, -1, 1):
        bad_payloads.extend(
            [
                {**base_payload, "query": {**base_payload["query"], "sourceId": invalid_id}},
                {**base_payload, "siteContexts": [{**base_payload["siteContexts"][0], "sourceId": invalid_id}]},
                {**base_payload, "producers": [{**base_payload["producers"][0], "contextId": invalid_id}]},
            ]
        )
    for bad in bad_payloads:
        mock_server.send_request.return_value = bad
        with pytest.raises(SolidLSPException, match="Invalid matlab/fieldPathUsagesWithStatus response"):
            ls.request_field_path_usages_with_status(target)


@pytest.mark.parametrize("index_workspace", [False, True])
def test_outgoing_calls_single_rpc_and_local_rejection(tmp_path: pathlib.Path, index_workspace: bool) -> None:
    import hashlib

    import pathspec

    from solidlsp.ls_types import SymbolKind
    from solidlsp.navigation import ScriptTarget

    ls, server, _ = _start_mock_matlab_server(
        tmp_path,
        _valid_protocol_capabilities(textDocumentSync=1),
        custom_settings={"index_workspace": index_workspace},
        ignored_paths=["ignored/**"],
    )
    ls.ls_id = LanguageServerId.MATLAB
    ls.language_id = "matlab"
    ls._ignore_spec = pathspec.PathSpec.from_lines(pathspec.patterns.GitWildMatchPattern, ls.config.ignored_paths)
    ls._encoding = "utf-8"
    ls._abs_workspace_folders_additional = []
    repo_root = pathlib.Path(ls.repository_root_path)
    fn_file = repo_root / "foo.m"
    fn_text = "function foo()\nend\n"
    fn_file.write_text(fn_text, encoding="utf-8")
    script_file = repo_root / "run_demo.m"
    script_text = "x = 1;\n"
    script_file.write_text(script_text, encoding="utf-8")
    ignored_dir = repo_root / "ignored"
    ignored_dir.mkdir(exist_ok=True)
    (ignored_dir / "secret.m").write_text("x = 1;\n", encoding="utf-8")

    nav = ls.get_authoritative_navigation()

    # 1. Named target emits exactly one matlab/resolveOutgoingCalls RPC with exact payload
    fn_sha = hashlib.sha256(fn_file.read_bytes()).hexdigest()
    server.send_request.reset_mock()
    server.send_request.return_value = {
        "outcome": "analyzed",
        "callerId": "e1",
        "callerKind": "function",
        "issues": [],
        "callees": [],
        "sites": [],
        "files": [
            {
                "revision": {"uri": fn_file.as_uri(), "lifecycleState": "closed", "rawByteSha256": fn_sha},
                "entities": [
                    {
                        "id": "e1",
                        "entityKind": "symbol",
                        "name": "foo",
                        "namePath": "foo",
                        "containerName": "",
                        "symbolKind": int(SymbolKind.Function),
                        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 1, "character": 3}},
                        "selectionRange": {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 12}},
                    }
                ],
            }
        ],
    }
    named_target = nav.bind_name_target("foo.m", "/foo")
    res_named = nav.resolve_outgoing_calls(named_target)
    assert res_named.status == "complete"
    assert res_named.caller is not None and res_named.caller.name == "foo"
    assert [c.args[0] for c in server.send_request.call_args_list] == ["matlab/resolveOutgoingCalls"]
    assert server.send_request.call_args.args[1] == {
        "target": {
            "kind": "name",
            "source": {"uri": fn_file.as_uri(), "lifecycleState": "closed", "rawByteSha256": fn_sha},
            "selector": {"kind": "namePath", "segments": [{"name": "foo"}], "matchMode": "exact"},
        }
    }

    # 2. Bound ScriptTarget sends its already-captured snapshot without refreshing
    snapshot, _view = nav.capture_source_view("run_demo.m")
    script_sha = hashlib.sha256(script_file.read_bytes()).hexdigest()
    server.send_request.reset_mock()
    server.send_request.return_value = {
        "outcome": "analyzed",
        "callerId": "e_script",
        "callerKind": "script",
        "issues": [],
        "callees": [],
        "sites": [],
        "files": [
            {
                "revision": {"uri": script_file.as_uri(), "lifecycleState": "closed", "rawByteSha256": script_sha},
                "entities": [
                    {
                        "id": "e_script",
                        "entityKind": "file",
                        "name": "run_demo",
                        "namePath": "run_demo",
                        "containerName": "",
                        "symbolKind": int(SymbolKind.File),
                        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 6}},
                        "selectionRange": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 6}},
                    }
                ],
            }
        ],
    }
    res_script = nav.resolve_outgoing_calls(ScriptTarget(source=snapshot))
    assert res_script.status == "complete"
    assert res_script.caller_kind == "script"
    assert [c.args[0] for c in server.send_request.call_args_list] == ["matlab/resolveOutgoingCalls"]
    assert server.send_request.call_args.args[1] == {
        "target": {
            "kind": "script",
            "source": {"uri": script_file.as_uri(), "lifecycleState": "closed", "rawByteSha256": script_sha},
        }
    }

    # 3. Ignored local path is rejected before transport with zero RPCs
    server.send_request.reset_mock()
    with pytest.raises(ValueError, match="ignored"):
        nav.bind_name_target("ignored/secret.m", "/secret")
    server.send_request.assert_not_called()

    # 4. ScriptTarget whose uri disagrees with admitted relative_path is rejected before transport with zero RPCs
    from solidlsp.symbol_source import DiskSourceEvidence, SymbolSourceSnapshot

    crafted_snap = SymbolSourceSnapshot(
        uri=(ignored_dir / "secret.m").as_uri(),
        absolute_path=str(script_file),
        relative_path="run_demo.m",
        evidence=DiskSourceEvidence(raw_byte_sha256=script_sha),
    )
    with pytest.raises(ValueError, match="does not match admitted relative_path"):
        nav.resolve_outgoing_calls(ScriptTarget(source=crafted_snap))
    server.send_request.assert_not_called()


def test_outgoing_calls_decoding_validation_and_stale_source(tmp_path: pathlib.Path) -> None:
    import hashlib

    import pathspec

    from solidlsp.ls_exceptions import StaleSymbolSourceError
    from solidlsp.ls_types import SymbolKind
    from solidlsp.navigation import ScriptTarget

    ls, server, _ = _start_mock_matlab_server(tmp_path, _valid_protocol_capabilities(textDocumentSync=1))
    ls.ls_id = LanguageServerId.MATLAB
    ls.language_id = "matlab"
    ls._ignore_spec = pathspec.PathSpec.from_lines(pathspec.patterns.GitWildMatchPattern, ls.config.ignored_paths)
    ls._encoding = "utf-8"
    ls._abs_workspace_folders_additional = []
    repo_root = pathlib.Path(ls.repository_root_path)
    caller_file = repo_root / "caller.m"
    caller_text = "function caller()\n    s = '\U0001f680'; helper();\nend\n"
    caller_file.write_text(caller_text, encoding="utf-8")
    helper_file = repo_root / "helper.m"
    helper_file.write_text("function helper()\nend\n", encoding="utf-8")
    other_file = repo_root / "other.m"
    other_file.write_text("function other()\nend\n", encoding="utf-8")
    outside_file = tmp_path / "outside.m"
    outside_file.write_text("function ext()\nend\n", encoding="utf-8")

    caller_sha = hashlib.sha256(caller_file.read_bytes()).hexdigest()
    helper_sha = hashlib.sha256(helper_file.read_bytes()).hexdigest()
    other_sha = hashlib.sha256(other_file.read_bytes()).hexdigest()

    nav = ls.get_authoritative_navigation()
    named_target = nav.bind_name_target("caller.m", "/caller")

    caller_ent = {
        "id": "e_caller",
        "entityKind": "symbol",
        "name": "caller",
        "namePath": "caller",
        "containerName": "",
        "symbolKind": int(SymbolKind.Function),
        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 2, "character": 3}},
        "selectionRange": {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 15}},
    }
    helper_ent = {
        "id": "e_helper",
        "entityKind": "symbol",
        "name": "helper",
        "namePath": "helper",
        "containerName": "",
        "symbolKind": int(SymbolKind.Function),
        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 1, "character": 3}},
        "selectionRange": {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 15}},
    }
    other_ent = {
        "id": "e_other",
        "entityKind": "symbol",
        "name": "other",
        "namePath": "other",
        "containerName": "",
        "symbolKind": int(SymbolKind.Function),
        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 1, "character": 3}},
        "selectionRange": {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 14}},
    }
    caller_group = {
        "revision": {"uri": caller_file.as_uri(), "lifecycleState": "closed", "rawByteSha256": caller_sha},
        "entities": [caller_ent],
    }
    helper_group = {
        "revision": {"uri": helper_file.as_uri(), "lifecycleState": "closed", "rawByteSha256": helper_sha},
        "entities": [helper_ent],
    }
    other_group = {
        "revision": {"uri": other_file.as_uri(), "lifecycleState": "closed", "rawByteSha256": other_sha},
        "entities": [other_ent],
    }
    valid_callee = {"kind": "entity", "entityId": "e_helper", "targetKind": "function"}
    valid_site = {
        "range": {"start": {"line": 1, "character": 14}, "end": {"line": 1, "character": 20}},
        "expression": "helper",
        "edges": [
            {
                "calleeId": 0,
                "edgeKind": "direct_call",
                "isVirtualDispatch": False,
            }
        ],
    }
    base_ok: dict[str, Any] = {
        "outcome": "analyzed",
        "callerId": "e_caller",
        "callerKind": "function",
        "issues": [],
        "callees": [valid_callee],
        "sites": [valid_site],
        "files": [caller_group, helper_group],
    }
    valid_issue = {"issue": "not_found", "reason": "Not found.", "candidates": []}
    valid_unresolved_site = {
        "range": {"start": {"line": 1, "character": 14}, "end": {"line": 1, "character": 20}},
        "expression": "missing",
        "issueId": 0,
    }
    issue_base = {
        **base_ok,
        "callees": [],
        "issues": [valid_issue],
        "sites": [valid_unresolved_site],
        "files": [caller_group],
    }

    bad_payloads: list[tuple[str, Any]] = [
        ("null_response", None),
        ("extra_top_key", {**base_ok, "extra": 1}),
        ("null_field", {**base_ok, "prototypeId": None}),
        (
            "duplicate_entity_id",
            {**base_ok, "files": [{**caller_group, "entities": [caller_ent, caller_ent]}, helper_group]},
        ),
        (
            "dangling_callee_entity_id",
            {
                **base_ok,
                "issues": [],
                "callees": [{"kind": "entity", "entityId": "e_missing", "targetKind": "function"}],
            },
        ),
        (
            "missing_callees_table",
            {k: v for k, v in base_ok.items() if k != "callees"},
        ),
        (
            "missing_issues_table",
            {k: v for k, v in base_ok.items() if k != "issues"},
        ),
        ("unreferenced_issue_row", {**base_ok, "issues": [valid_issue]}),
        ("out_of_bounds_issue_id", {**issue_base, "sites": [{**valid_unresolved_site, "issueId": 1}]}),
        ("bool_issue_id", {**issue_base, "sites": [{**valid_unresolved_site, "issueId": False}]}),
        (
            "non_first_use_issue_order",
            {
                **issue_base,
                "issues": [valid_issue, {"issue": "unsupported", "reason": "Unsupported.", "candidates": []}],
                "sites": [{**valid_unresolved_site, "issueId": 1}, valid_unresolved_site],
            },
        ),
        ("legacy_v51_resolved_site", {**base_ok, "sites": [{**valid_site, "kind": "resolved"}]}),
        (
            "legacy_v51_unresolved_site",
            {
                **issue_base,
                "issues": [],
                "sites": [
                    {
                        "range": valid_unresolved_site["range"],
                        "expression": "missing",
                        "kind": "unresolved",
                        **valid_issue,
                    }
                ],
            },
        ),
        (
            "mixed_v53_site_form",
            {**issue_base, "sites": [{**valid_unresolved_site, "edges": []}]},
        ),
        (
            "out_of_bounds_callee_id",
            {
                **base_ok,
                "sites": [{**valid_site, "edges": [{"calleeId": 1, "edgeKind": "direct_call", "isVirtualDispatch": False}]}],
            },
        ),
        (
            "bool_callee_id",
            {
                **base_ok,
                "sites": [{**valid_site, "edges": [{"calleeId": False, "edgeKind": "direct_call", "isVirtualDispatch": False}]}],
            },
        ),
        (
            "unreferenced_callee_row",
            {
                **base_ok,
                "issues": [],
                "callees": [
                    valid_callee,
                    {"kind": "external", "externalTarget": {"origin": "builtin", "qualifiedName": "nargin", "kind": "builtin"}},
                ],
            },
        ),
        (
            "non_first_use_callee_order",
            {
                **base_ok,
                "issues": [],
                "callees": [
                    valid_callee,
                    {"kind": "external", "externalTarget": {"origin": "builtin", "qualifiedName": "nargin", "kind": "builtin"}},
                ],
                "sites": [
                    {
                        **valid_site,
                        "edges": [{"calleeId": 1, "edgeKind": "direct_call", "isVirtualDispatch": False}],
                    },
                    {
                        **valid_site,
                        "edges": [{"calleeId": 0, "edgeKind": "function_handle", "isVirtualDispatch": False}],
                    },
                ],
            },
        ),
        (
            "duplicate_local_callee_identity",
            {
                **base_ok,
                "issues": [],
                "callees": [valid_callee, {"kind": "entity", "entityId": "e_helper", "targetKind": "function"}],
            },
        ),
        (
            "duplicate_external_callee_identity",
            {
                **base_ok,
                "issues": [],
                "callees": [
                    valid_callee,
                    {
                        "kind": "external",
                        "externalTarget": {"origin": "file", "qualifiedName": "ext", "uri": outside_file.as_uri(), "kind": "function"},
                    },
                    {
                        "kind": "external",
                        "externalTarget": {
                            "origin": "file",
                            "qualifiedName": "ext",
                            "uri": outside_file.as_uri().replace("/outside.m", "/./outside.m"),
                            "kind": "function",
                        },
                    },
                ],
                "sites": [
                    valid_site,
                    {
                        **valid_site,
                        "edges": [{"calleeId": 1, "edgeKind": "direct_call", "isVirtualDispatch": False}],
                    },
                ],
            },
        ),
        (
            "legacy_v38_inline_edge",
            {
                **base_ok,
                "sites": [
                    {
                        **valid_site,
                        "edges": [
                            {
                                "target": {"kind": "entity", "entityId": "e_helper"},
                                "targetKind": "function",
                                "edgeKind": "direct_call",
                                "isVirtualDispatch": False,
                            }
                        ],
                    }
                ],
            },
        ),
        (
            "mixed_inline_and_indexed_edge",
            {
                **base_ok,
                "sites": [
                    {
                        **valid_site,
                        "edges": [
                            {
                                "calleeId": 0,
                                "target": {"kind": "entity", "entityId": "e_helper"},
                                "edgeKind": "direct_call",
                                "isVirtualDispatch": False,
                            }
                        ],
                    }
                ],
            },
        ),
        (
            "unused_file",
            {
                **base_ok,
                "files": [
                    *base_ok["files"],
                    {"revision": other_group["revision"], "entities": []},
                ],
            },
        ),
        ("empty_edge_list", {**base_ok, "sites": [{**valid_site, "edges": []}]}),
        (
            "foreign_caller_uri",
            {
                "outcome": "analyzed",
                "callerId": "e_other",
                "callerKind": "function",
                "issues": [],
                "callees": [],
                "sites": [],
                "files": [other_group],
            },
        ),
        (
            "invalid_prototype_self_link",
            {
                **base_ok,
                "prototypeId": "e_caller",
            },
        ),
        (
            "invalid_prototype_role",
            {
                "outcome": "analyzed",
                "callerId": "e_caller",
                "callerKind": "method",
                "prototypeId": "e_other",
                "issues": [],
                "callees": [],
                "sites": [],
                "files": [caller_group, other_group],
            },
        ),
        (
            "invalid_utf16_mid_surrogate",
            {
                **base_ok,
                "sites": [
                    {
                        **valid_site,
                        "range": {"start": {"line": 1, "character": 10}, "end": {"line": 1, "character": 20}},
                    }
                ],
            },
        ),
        ("unknown_outcome", {**base_ok, "outcome": "partial"}),
        ("analyzed_with_reason", {**base_ok, "reason": "Unexpected summary."}),
        ("unsupported_with_sites", {"outcome": "unsupported", "reason": "Unsupported caller.", "sites": [valid_site]}),
        ("unsupported_without_explanation", {"outcome": "unsupported", "reason": " "}),
        (
            "named_request_returns_script_caller",
            {
                "outcome": "analyzed",
                "callerId": "e_script",
                "callerKind": "script",
                "issues": [],
                "callees": [],
                "sites": [],
                "files": [
                    {
                        **caller_group,
                        "entities": [
                            {
                                "id": "e_script",
                                "entityKind": "file",
                                "name": "caller",
                                "namePath": "caller",
                                "containerName": "",
                                "symbolKind": int(SymbolKind.File),
                                "range": {"start": {"line": 0, "character": 0}, "end": {"line": 2, "character": 3}},
                                "selectionRange": {"start": {"line": 0, "character": 0}, "end": {"line": 2, "character": 3}},
                            }
                        ],
                    }
                ],
            },
        ),
        (
            "local_symbol_edge_with_script_target_kind",
            {
                **base_ok,
                "issues": [],
                "callees": [{"kind": "entity", "entityId": "e_helper", "targetKind": "script"}],
            },
        ),
        (
            "local_symbol_edge_with_builtin_target_kind",
            {
                **base_ok,
                "issues": [],
                "callees": [{"kind": "entity", "entityId": "e_helper", "targetKind": "builtin"}],
            },
        ),
        (
            "workspace_file_presented_as_external",
            {
                "outcome": "analyzed",
                "callerId": "e_caller",
                "callerKind": "function",
                "issues": [],
                "callees": [
                    {
                        "kind": "external",
                        "externalTarget": {
                            "origin": "file",
                            "qualifiedName": "helper",
                            "uri": helper_file.as_uri(),
                            "kind": "function",
                        },
                    }
                ],
                "sites": [valid_site],
                "files": [caller_group],
            },
        ),
        (
            "external_legacy_fspath_rejected",
            {
                "outcome": "analyzed",
                "callerId": "e_caller",
                "callerKind": "function",
                "issues": [],
                "callees": [
                    {
                        "kind": "external",
                        "externalTarget": {
                            "origin": "file",
                            "qualifiedName": "ext",
                            "uri": outside_file.as_uri(),
                            "fsPath": str(outside_file),
                            "kind": "function",
                        },
                    }
                ],
                "sites": [valid_site],
                "files": [caller_group],
            },
        ),
        (
            "external_relative_uri_rejected",
            {
                "outcome": "analyzed",
                "callerId": "e_caller",
                "callerKind": "function",
                "issues": [],
                "callees": [
                    {
                        "kind": "external",
                        "externalTarget": {
                            "origin": "file",
                            "qualifiedName": "setup",
                            "uri": "file://setup.m",
                            "kind": "script",
                        },
                    }
                ],
                "sites": [valid_site],
                "files": [caller_group],
            },
        ),
    ]

    expected_fragments = {
        "null_response": "expected object",
        "extra_top_key": "invalid outcome or analyzed fields",
        "null_field": "prototypeId",
        "duplicate_entity_id": "duplicate entity id",
        "dangling_callee_entity_id": "not found in files",
        "missing_callees_table": "invalid outcome or analyzed fields",
        "missing_issues_table": "invalid outcome or analyzed fields",
        "unreferenced_issue_row": "every issue row",
        "out_of_bounds_issue_id": "issueId out of bounds",
        "bool_issue_id": "issueId out of bounds",
        "non_first_use_issue_order": "issueIds must be assigned in first-use order",
        "legacy_v51_resolved_site": "resolved keys",
        "legacy_v51_unresolved_site": "exactly one of 'edges' or 'issueId'",
        "mixed_v53_site_form": "resolved keys",
        "out_of_bounds_callee_id": "calleeId out of bounds",
        "bool_callee_id": "calleeId out of bounds",
        "unreferenced_callee_row": "at least one referring edge",
        "non_first_use_callee_order": "first-use order",
        "duplicate_local_callee_identity": "duplicates local callee entity",
        "duplicate_external_callee_identity": "duplicates an earlier external callee identity",
        "legacy_v38_inline_edge": "has invalid keys",
        "mixed_inline_and_indexed_edge": "has invalid keys",
        "unused_file": "entities must not be empty",
        "empty_edge_list": "must be a non-empty list",
        "foreign_caller_uri": "does not match the requested file URI",
        "invalid_prototype_self_link": "must be distinct from callerId",
        "invalid_prototype_role": "does not reference a valid method prototype entity",
        "invalid_utf16_mid_surrogate": "surrogate",
        "unknown_outcome": "invalid outcome or analyzed fields",
        "analyzed_with_reason": "invalid outcome or analyzed fields",
        "unsupported_with_sites": "unsupported outcome requires only a non-blank reason",
        "unsupported_without_explanation": "unsupported outcome requires only a non-blank reason",
        "named_request_returns_script_caller": "must not resolve to callerKind 'script'",
        "local_symbol_edge_with_script_target_kind": "cannot have targetKind 'script'",
        "local_symbol_edge_with_builtin_target_kind": "cannot have targetKind 'builtin'",
        "workspace_file_presented_as_external": "configured workspace folder",
        "external_legacy_fspath_rejected": "do not match exact 'file' externalTarget keys",
        "external_relative_uri_rejected": "canonical file URI",
    }
    assert set(expected_fragments) == {name for name, _ in bad_payloads}

    for case_name, bad in bad_payloads:
        server.send_request.return_value = bad
        with pytest.raises(SolidLSPException, match=expected_fragments[case_name]) as exc_info:
            nav.resolve_outgoing_calls(named_target)
        assert not isinstance(exc_info.value, StaleSymbolSourceError), (
            f"{case_name} must raise SolidLSPException, not StaleSymbolSourceError"
        )

    # a replacement can match the current disk bytes and still differ from the submitted source
    caller_bytes = caller_file.read_bytes()
    replacement = caller_bytes + b"% changed\n"
    caller_file.write_bytes(replacement)
    server.send_request.return_value = {
        "outcome": "analyzed",
        "callerId": "e_caller",
        "callerKind": "function",
        "issues": [],
        "callees": [],
        "sites": [],
        "files": [
            {
                "revision": {
                    "uri": caller_file.as_uri(),
                    "lifecycleState": "closed",
                    "rawByteSha256": hashlib.sha256(replacement).hexdigest(),
                },
                "entities": [caller_ent],
            }
        ],
    }
    with pytest.raises(SolidLSPException, match="source evidence does not match the submitted revision"):
        nav.resolve_outgoing_calls(named_target)
    caller_file.write_bytes(caller_bytes)

    # Incorrect source evidence for a bound ScriptTarget (server returned wrong digest) -> SolidLSPException
    script_file = repo_root / "s.m"
    script_file.write_text("x = 1;\n", encoding="utf-8")
    snap, _ = nav.capture_source_view("s.m")
    server.send_request.return_value = {
        "outcome": "analyzed",
        "callerId": "e_s",
        "callerKind": "script",
        "issues": [],
        "callees": [],
        "sites": [],
        "files": [
            {
                "revision": {"uri": script_file.as_uri(), "lifecycleState": "closed", "rawByteSha256": "0" * 64},
                "entities": [
                    {
                        "id": "e_s",
                        "entityKind": "file",
                        "name": "s",
                        "namePath": "s",
                        "containerName": "",
                        "symbolKind": int(SymbolKind.File),
                        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 6}},
                        "selectionRange": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 6}},
                    }
                ],
            }
        ],
    }
    with pytest.raises(SolidLSPException) as exc_wrong_ev:
        nav.resolve_outgoing_calls(ScriptTarget(source=snap))
    assert not isinstance(exc_wrong_ev.value, StaleSymbolSourceError)

    # Local disk mismatch against valid server-returned digest -> StaleSymbolSourceError preserved!
    server.send_request.return_value = base_ok
    helper_file.write_text("function helper()\n    y = 99;\nend\n", encoding="utf-8")
    with pytest.raises(StaleSymbolSourceError):
        nav.resolve_outgoing_calls(named_target)


def test_outgoing_calls_admission_filtering_and_redaction(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import hashlib

    import pathspec

    from solidlsp.ls_types import SymbolKind
    from solidlsp.navigation import (
        BuiltinExternalTarget,
        ResolvedCallSite,
        UnresolvedCallSite,
    )
    from solidlsp.symbol_source import SymbolSourceVerifier

    ls, server, _ = _start_mock_matlab_server(
        tmp_path,
        _valid_protocol_capabilities(textDocumentSync=1),
        ignored_paths=["ignored/**"],
    )
    ls.ls_id = LanguageServerId.MATLAB
    ls.language_id = "matlab"
    ls._ignore_spec = pathspec.PathSpec.from_lines(pathspec.patterns.GitWildMatchPattern, ls.config.ignored_paths)
    ls._encoding = "utf-8"
    ls._abs_workspace_folders_additional = []
    repo_root = pathlib.Path(ls.repository_root_path)
    caller_file = repo_root / "caller.m"
    caller_file.write_text("function caller()\n    helper();\n    secret();\n    nargin;\nend\n", encoding="utf-8")
    helper_file = repo_root / "helper.m"
    helper_file.write_text("function helper()\nend\n", encoding="utf-8")
    ignored_dir = repo_root / "ignored"
    ignored_dir.mkdir(exist_ok=True)
    ignored_file = ignored_dir / "secret.m"
    ignored_file.write_text("function secret()\nend\n", encoding="utf-8")
    outside_file = tmp_path / "outside.m"
    outside_file.write_text("function ext()\nend\n", encoding="utf-8")

    caller_sha = hashlib.sha256(caller_file.read_bytes()).hexdigest()
    helper_sha = hashlib.sha256(helper_file.read_bytes()).hexdigest()
    ignored_sha = hashlib.sha256(ignored_file.read_bytes()).hexdigest()

    nav = ls.get_authoritative_navigation()
    named_target = nav.bind_name_target("caller.m", "/caller")

    caller_ent = {
        "id": "e_caller",
        "entityKind": "symbol",
        "name": "caller",
        "namePath": "caller",
        "containerName": "",
        "symbolKind": int(SymbolKind.Function),
        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 4, "character": 3}},
        "selectionRange": {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 15}},
    }
    helper_ent = {
        "id": "e_helper",
        "entityKind": "symbol",
        "name": "helper",
        "namePath": "helper",
        "containerName": "",
        "symbolKind": int(SymbolKind.Function),
        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 1, "character": 3}},
        "selectionRange": {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 15}},
    }
    ignored_ent = {
        "id": "e_secret",
        "entityKind": "symbol",
        "name": "secret",
        "namePath": "secret",
        "containerName": "",
        "symbolKind": int(SymbolKind.Function),
        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 1, "character": 3}},
        "selectionRange": {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 15}},
    }
    caller_group = {
        "revision": {"uri": caller_file.as_uri(), "lifecycleState": "closed", "rawByteSha256": caller_sha},
        "entities": [caller_ent],
    }

    # Count disk verifications to confirm each retained URI is verified once
    orig_read_verified = SymbolSourceVerifier.read_verified_source
    verified_uris: list[str] = []

    def counting_read_verified(snapshot, open_buf=None):
        verified_uris.append(snapshot.uri)
        return orig_read_verified(snapshot, open_buf)

    monkeypatch.setattr(SymbolSourceVerifier, "read_verified_source", staticmethod(counting_read_verified))

    # Multi-edge site (one valid + one ignored), single-edge ignored site -> filtered_target, plus pathless builtin
    server.send_request.return_value = {
        "outcome": "analyzed",
        "callerId": "e_caller",
        "callerKind": "function",
        "issues": [],
        "callees": [
            {"kind": "entity", "entityId": "e_helper", "targetKind": "function"},
            {"kind": "entity", "entityId": "e_secret", "targetKind": "function"},
            {
                "kind": "external",
                "externalTarget": {"origin": "builtin", "qualifiedName": "nargin", "kind": "builtin"},
            },
        ],
        "sites": [
            {
                "range": {"start": {"line": 1, "character": 4}, "end": {"line": 1, "character": 10}},
                "expression": "helper",
                "edges": [
                    {
                        "calleeId": 0,
                        "edgeKind": "direct_call",
                        "isVirtualDispatch": False,
                    },
                    {
                        "calleeId": 1,
                        "edgeKind": "direct_call",
                        "isVirtualDispatch": False,
                    },
                ],
            },
            {
                "range": {"start": {"line": 2, "character": 4}, "end": {"line": 2, "character": 10}},
                "expression": "secret",
                "edges": [
                    {
                        "calleeId": 1,
                        "edgeKind": "direct_call",
                        "isVirtualDispatch": False,
                    }
                ],
            },
            {
                "range": {"start": {"line": 3, "character": 4}, "end": {"line": 3, "character": 10}},
                "expression": "nargin",
                "edges": [
                    {
                        "calleeId": 2,
                        "edgeKind": "direct_call",
                        "isVirtualDispatch": False,
                    }
                ],
            },
        ],
        "files": [
            caller_group,
            {"revision": {"uri": helper_file.as_uri(), "lifecycleState": "closed", "rawByteSha256": helper_sha}, "entities": [helper_ent]},
            {
                "revision": {"uri": ignored_file.as_uri(), "lifecycleState": "closed", "rawByteSha256": ignored_sha},
                "entities": [ignored_ent],
            },
        ],
    }

    res = nav.resolve_outgoing_calls(named_target)
    assert res.status == "partial"
    assert [drop.reason for drop in res.dropped_locations] == ["ignored_path", "ignored_path"]
    assert len(res.sites) == 3
    # Site 0 keeps remaining edge (e_helper)
    assert isinstance(res.sites[0], ResolvedCallSite)
    assert len(res.sites[0].edges) == 1
    # Site 1 lost its last edge -> client-side filtered_target
    assert isinstance(res.sites[1], UnresolvedCallSite)
    assert res.sites[1].issue == "filtered_target"
    assert "secret.m" not in res.sites[1].reason and "ignored" not in res.sites[1].reason
    # Site 2 pathless confirmed builtin preserved
    assert isinstance(res.sites[2], ResolvedCallSite)
    builtin_callee = res.sites[2].edges[0].callee
    assert isinstance(builtin_callee, BuiltinExternalTarget) and builtin_callee.kind == "builtin"
    # Each retained URI verified once (never verifying ignored_file)
    assert sorted(verified_uris) == sorted([caller_file.as_uri(), helper_file.as_uri()])

    # keep the verified edge and report the lost edge even when every site resolves; trim the unused builtin row
    response = server.send_request.return_value
    second_helper_site = {
        **response["sites"][0],
        "range": {"start": {"line": 3, "character": 4}, "end": {"line": 3, "character": 10}},
        "edges": [{"calleeId": 0, "edgeKind": "function_handle", "isVirtualDispatch": False}],
    }
    server.send_request.return_value = {
        **response,
        "issues": [],
        "callees": response["callees"][:2],
        "sites": [response["sites"][0], second_helper_site],
    }
    one_site = nav.resolve_outgoing_calls(named_target)
    assert one_site.status == "partial"
    assert [drop.reason for drop in one_site.dropped_locations] == ["ignored_path"]
    assert len(one_site.sites) == 2
    retained, repeated = one_site.sites
    assert isinstance(retained, ResolvedCallSite) and len(retained.edges) == 1
    assert isinstance(repeated, ResolvedCallSite) and len(repeated.edges) == 1
    assert retained.edges[0].callee == res.sites[0].edges[0].callee
    assert retained.edges[0].callee is repeated.edges[0].callee

    # Ignored workspace file disguised as external is dropped without exposing path
    server.send_request.return_value = {
        "outcome": "analyzed",
        "callerId": "e_caller",
        "callerKind": "function",
        "issues": [],
        "callees": [
            {
                "kind": "external",
                "externalTarget": {
                    "origin": "file",
                    "qualifiedName": "secret",
                    "uri": ignored_file.as_uri(),
                    "kind": "function",
                },
            }
        ],
        "sites": [
            {
                "range": {"start": {"line": 2, "character": 4}, "end": {"line": 2, "character": 10}},
                "expression": "secret",
                "edges": [
                    {
                        "calleeId": 0,
                        "edgeKind": "direct_call",
                        "isVirtualDispatch": False,
                    }
                ],
            }
        ],
        "files": [caller_group],
    }
    res_ext_ignored = nav.resolve_outgoing_calls(named_target)
    assert res_ext_ignored.status == "partial"
    assert isinstance(res_ext_ignored.sites[0], UnresolvedCallSite)
    assert res_ext_ignored.sites[0].issue == "filtered_target"
    assert "secret.m" not in res_ext_ignored.sites[0].reason

    # Legitimate external outside-workspace target succeeds
    server.send_request.return_value = {
        "outcome": "analyzed",
        "callerId": "e_caller",
        "callerKind": "function",
        "issues": [],
        "callees": [
            {
                "kind": "external",
                "externalTarget": {
                    "origin": "file",
                    "qualifiedName": "ext",
                    "uri": outside_file.as_uri(),
                    "kind": "function",
                },
            }
        ],
        "sites": [
            {
                "range": {"start": {"line": 1, "character": 4}, "end": {"line": 1, "character": 10}},
                "expression": "ext",
                "edges": [
                    {
                        "calleeId": 0,
                        "edgeKind": "direct_call",
                        "isVirtualDispatch": False,
                    }
                ],
            }
        ],
        "files": [caller_group],
    }
    res_ext_ok = nav.resolve_outgoing_calls(named_target)
    assert res_ext_ok.status == "complete"
    assert isinstance(res_ext_ok.sites[0], ResolvedCallSite)


def test_matlab_symbol_query_protocol_admission_selectors_and_body_hydration(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify matlab/querySymbols selector grammar, session/index_workspace gating, strict forest
    and bidirectional childIds validation, partial-result preservation, scope-specific admission and
    depth-aware pruning, per-root depth-capped materialization, and revision-checked SymbolBody hydration.
    """
    import hashlib
    from unittest.mock import MagicMock

    import solidlsp.language_servers.matlab_language_server as mls_mod
    from solidlsp import ls_types
    from solidlsp.ls import (
        LSPFileBuffer,
        SymbolQuery,
        SymbolQueryAllSelector,
        SymbolQueryNamePathSelector,
        SymbolQueryPathSegment,
        SymbolQueryQualifiedNameSelector,
    )
    from solidlsp.ls_exceptions import StaleSymbolSourceError
    from solidlsp.lsp_protocol_handler.lsp_types import ErrorCodes, LSPErrorCodes
    from solidlsp.lsp_protocol_handler.server import LSPError

    indexed_root = tmp_path / "src"
    overlapping_sibling = tmp_path / "src-old"
    additional_root = tmp_path / "extra"
    ignored_dir = indexed_root / "ignored"
    widget_dir = indexed_root / "+pkg" / "@Widget"
    outside_dir = tmp_path.parent / "outside_query_symbols"
    for d in (indexed_root, overlapping_sibling, additional_root, ignored_dir, widget_dir, outside_dir):
        d.mkdir(parents=True, exist_ok=True)

    valid_file = indexed_root / "+aa" / "compile.m"
    valid_file.parent.mkdir(parents=True, exist_ok=True)
    # UTF-8 BOM + CRLF + non-BMP emoji in comment to exercise exact raw-byte SHA-256 & UTF-16 column conversion
    valid_raw_bytes = b"\xef\xbb\xbf" + "function compile()\r\n    % \U0001f680 rocket\r\nend\r\n".encode()
    valid_file.write_bytes(valid_raw_bytes)
    valid_sha = hashlib.sha256(valid_raw_bytes).hexdigest()

    widget_class_file = widget_dir / "Widget.m"
    widget_class_file.write_text("classdef Widget\n    methods\n        out = helper(obj)\n    end\nend\n", encoding="utf-8")
    widget_helper_file = widget_dir / "helper.m"
    widget_helper_file.write_text("function out = helper(obj)\n    out = obj;\nend\n", encoding="utf-8")

    sibling_file = overlapping_sibling / "shadow.m"
    sibling_file.write_text("function shadow()\nend\n", encoding="utf-8")
    additional_file = additional_root / "helper.m"
    additional_file.write_text("function helper()\nend\n", encoding="utf-8")
    ignored_file = ignored_dir / "skip.m"
    ignored_file.write_text("function skip()\nend\n", encoding="utf-8")
    symlink_file = indexed_root / "linked.m"
    symlink_file.write_text("function linked()\nend\n", encoding="utf-8")
    outside_file = outside_dir / "leak.m"
    outside_file.write_text("function leak()\nend\n", encoding="utf-8")

    ls = MatlabLanguageServer.__new__(MatlabLanguageServer)
    ls.repository_root_path = str(tmp_path)
    ls.server_started = True
    ls.open_file_buffers = {}
    ls.config = MagicMock()
    ls.config.is_project_trusted = False
    ls.config.encoding = "utf-8"
    ls._abs_workspace_folders_indexed = [str(indexed_root)]
    ls._abs_workspace_folders_additional = [str(additional_root)]
    ls._abs_workspace_folders_all = [str(indexed_root), str(additional_root)]
    ls.is_ignored_path = lambda rel, **kwargs: "ignored" in rel.replace("\\", "/").split("/")
    mock_server = MagicMock()
    ls.server = mock_server

    # 1. Selector grammar parsing
    assert ls.parse_symbol_query_selector("compile") == SymbolQueryNamePathSelector(
        segments=(SymbolQueryPathSegment(name="compile"),),
        match_mode="suffix",
    )
    assert ls.parse_symbol_query_selector("/Widget/helper[1]") == SymbolQueryNamePathSelector(
        segments=(SymbolQueryPathSegment(name="Widget"), SymbolQueryPathSegment(name="helper", overload_index=1)),
        match_mode="exact",
    )
    assert ls.parse_symbol_query_selector("aa.scenario.compile/buildResult") == SymbolQueryQualifiedNameSelector(
        qualified_path="aa.scenario.compile",
        local_segments=(SymbolQueryPathSegment(name="buildResult"),),
        match_mode="suffix",
    )
    assert ls.parse_symbol_query_selector("/pkg.Widget.get.Prop", substring_matching=True) == SymbolQueryQualifiedNameSelector(
        qualified_path="pkg.Widget.get.Prop",
        match_mode="anchored_substring",
    )
    for bad_pat in ("", "   ", "/", "//a", "a//b", "[0]", ".pkg.fn", "pkg..fn"):
        with pytest.raises(ValueError):
            ls.parse_symbol_query_selector(bad_pat)

    # 2. Protocol readiness & index_workspace gating (workspace/directory unsupported; file scope proceeds)
    ws_query = SymbolQuery(scope_kind="workspace", selector=ls.parse_symbol_query_selector("aa.compile"))
    dir_query = SymbolQuery(scope_kind="directory", scope_relative_path="src", selector=SymbolQueryAllSelector())
    file_query = SymbolQuery(scope_kind="file", scope_relative_path="src/+aa/compile.m", selector=SymbolQueryAllSelector(), view="physical")

    ls._protocol_session = None
    assert ls.supports_authoritative_symbol_query() is False
    with pytest.raises(SolidLSPException, match="protocol session is not ready"):
        ls.request_symbol_query(ws_query)

    proto_ver = MATLAB_ANALYSIS_PROTOCOL_VERSION
    ls._protocol_session = MatlabLanguageServer._MatlabAnalysisProtocolSession(version=proto_ver, index_workspace=False)
    assert ls.supports_authoritative_symbol_query() is True
    assert ls.request_symbol_query(ws_query).coverage.status == "unsupported"
    assert ls.request_symbol_query(dir_query).coverage.status == "unsupported"
    mock_server.send_request.assert_not_called()

    r0 = {"start": {"line": 0, "character": 0}, "end": {"line": 2, "character": 3}}
    r_sel = {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 16}}

    def make_sym(
        sym_id: str,
        name: str,
        *,
        kind: int = int(ls_types.SymbolKind.Function),
        name_path: str | None = None,
        qname: str | None = None,
        child_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        np = name_path or name
        d: dict[str, Any] = {
            "id": sym_id,
            "name": name,
            "kind": kind,
            "namePath": np,
            "containerName": "",
            "range": r0,
            "selectionRange": r_sel,
        }
        if qname is not None:
            d["qualifiedName"] = qname
        if child_ids is not None:
            d["childIds"] = child_ids
        return d

    def make_src(
        p: pathlib.Path,
        *,
        lifecycle_state: str = "closed",
        open_version: int | None = None,
        sha: str | None = None,
    ) -> dict[str, Any]:
        resolved_sha = sha if sha is not None else hashlib.sha256(p.read_bytes()).hexdigest()
        if lifecycle_state == "open":
            assert open_version is not None
            return {
                "uri": p.as_uri(),
                "lifecycleState": "open",
                "openVersion": open_version,
                "textUtf8Sha256": resolved_sha,
            }
        return {"uri": p.as_uri(), "lifecycleState": "closed", "rawByteSha256": resolved_sha}

    def make_file(
        p: pathlib.Path,
        symbols: list[dict[str, Any]],
        *,
        lifecycle_state: str = "closed",
        open_version: int | None = None,
        sha: str | None = None,
    ) -> dict[str, Any]:
        return {
            "revision": make_src(p, lifecycle_state=lifecycle_state, open_version=open_version, sha=sha),
            "symbols": symbols,
        }

    # File-scoped physical query succeeds even when index_workspace=False!
    mock_server.send_request.return_value = {
        "outcome": "analyzed",
        "limitations": [],
        "scopeKind": "file",
        "view": "physical",
        "matchedRootIds": ["s1"],
        "files": [make_file(valid_file, [make_sym("s1", "compile", qname="aa.compile")], sha=valid_sha)],
        "failedFiles": [],
        "skippedFiles": [],
    }
    file_res_disabled = ls.request_symbol_query(file_query)
    assert file_res_disabled.coverage.status == "complete"
    assert [rec.name for group in file_res_disabled.files for rec in group.symbols] == ["compile"]

    # allow coincident endpoints and enforce containment at both columns
    response = mock_server.send_request.return_value
    outer = {"start": {"line": 0, "character": 2}, "end": {"line": 2, "character": 3}}
    symbol = {**make_sym("s1", "compile"), "range": outer, "selectionRange": outer}
    mock_server.send_request.return_value = {**response, "files": [make_file(valid_file, [symbol], sha=valid_sha)]}
    selection = ls.request_symbol_query(file_query).files[0].symbols[0]
    assert selection.selection_range == selection.range == outer
    for endpoint, line, column in (("start", 0, 1), ("end", 2, 4)):
        symbol["selectionRange"] = {**outer, endpoint: {"line": line, "character": column}}
        with pytest.raises(SolidLSPException, match="selectionRange must lie within range"):
            ls.request_symbol_query(file_query)

    # 3. Revision-checked body hydration on BOM+CRLF file & StaleSymbolSourceError on drift
    from solidlsp.symbol_source import DiskSourceEvidence, SymbolSourceSnapshot

    mat_nodes = ls.materialize_symbol_query_result(file_res_disabled, include_body=True)
    assert len(mat_nodes) == 1
    assert mat_nodes[0]["body"].get_text() == "function compile()\n    % \U0001f680 rocket\nend"
    assert mat_nodes[0]["source_snapshot"] == SymbolSourceSnapshot(
        uri=valid_file.as_uri(),
        absolute_path=str(valid_file),
        relative_path=os.path.relpath(valid_file, tmp_path),
        evidence=DiskSourceEvidence(raw_byte_sha256=valid_sha),
    )

    # Mutate file on disk -> stale digest raises StaleSymbolSourceError
    valid_file.write_bytes(b"function compile()\n    x = 2;\nend\n")
    with pytest.raises(StaleSymbolSourceError, match="digest mismatch"):
        ls.materialize_symbol_query_result(file_res_disabled, include_body=True)
    valid_file.write_bytes(valid_raw_bytes)

    # Open buffer matching by normalized platform path verifies openVersion and UTF-8 digest
    open_text = "function compile()\n    x = 9;\nend\n"
    open_sha = hashlib.sha256(open_text.encode("utf-8")).hexdigest()
    fb = LSPFileBuffer(
        abs_path=valid_file,
        uri="file:///UPPER_VS_LOWER_MISMATCH_URI",
        encoding="utf-8",
        version=5,
        language_id="matlab",
        ref_count=1,
        language_server=ls,
        open_in_ls=False,
    )
    fb.contents = open_text
    fb.ensure_open_in_ls()
    ls.open_file_buffers = {"arbitrary_key": fb}
    mock_server.send_request.return_value = {
        "outcome": "analyzed",
        "limitations": [],
        "scopeKind": "file",
        "view": "physical",
        "matchedRootIds": ["s1"],
        "files": [
            make_file(valid_file, [make_sym("s1", "compile", qname="aa.compile")], lifecycle_state="open", open_version=5, sha=open_sha)
        ],
        "failedFiles": [],
        "skippedFiles": [],
    }
    open_res = ls.request_symbol_query(file_query)
    open_mat = ls.materialize_symbol_query_result(open_res, include_body=True)
    assert "x = 9;" in open_mat[0]["body"].get_text()
    fb.version = 6
    with pytest.raises(StaleSymbolSourceError, match="version mismatch"):
        ls.materialize_symbol_query_result(open_res, include_body=True)
    ls.open_file_buffers = {}

    # 4. Enable index_workspace; direct success; additional-root cleanly excluded without partial
    ls._protocol_session = MatlabLanguageServer._MatlabAnalysisProtocolSession(version=proto_ver, index_workspace=True)
    mock_server.send_request.side_effect = None
    mock_server.send_request.return_value = {
        "outcome": "analyzed",
        "limitations": [],
        "scopeKind": "workspace",
        "view": "logical",
        "matchedRootIds": ["s1", "s2"],
        "files": [
            make_file(valid_file, [make_sym("s1", "compile", qname="aa.compile")], sha=valid_sha),
            make_file(additional_file, [make_sym("s2", "helper")]),
        ],
        "failedFiles": [],
        "skippedFiles": [],
    }
    res_ok = ls.request_symbol_query(ws_query)
    assert res_ok.coverage.status == "complete"
    assert res_ok.coverage.dropped_locations == ()
    assert res_ok.matched_root_ids == ["s1"]
    assert len(res_ok.files) == 1
    assert [rec.qualified_name for rec in res_ok.files[0].symbols] == ["aa.compile"]

    # Explicit directory scope inside additional_root IS admitted!
    add_dir_query = SymbolQuery(scope_kind="directory", scope_relative_path="extra", selector=SymbolQueryAllSelector())
    mock_server.send_request.side_effect = None
    mock_server.send_request.return_value = {
        "outcome": "analyzed",
        "limitations": [],
        "scopeKind": "directory",
        "view": "logical",
        "matchedRootIds": ["s2"],
        "files": [make_file(additional_file, [make_sym("s2", "helper")])],
        "failedFiles": [],
        "skippedFiles": [],
    }
    res_add_dir = ls.request_symbol_query(add_dir_query)
    assert res_add_dir.coverage.status == "complete"
    assert [rec.name for group in res_add_dir.files for rec in group.symbols] == ["helper"]

    # 5. Outcome mapping: complete empty, partial with diagnostics, unsupported, single-send ContentModified,
    # direct/wrapped TimeoutError, and fail-closed propagation for other LSP errors (InvalidParams, RequestCancelled)
    mock_server.send_request.side_effect = None
    mock_server.send_request.return_value = {
        "outcome": "analyzed",
        "limitations": [],
        "scopeKind": "workspace",
        "view": "logical",
        "matchedRootIds": [],
        "files": [],
        "failedFiles": [],
        "skippedFiles": [],
    }
    res_empty = ls.request_symbol_query(ws_query)
    assert res_empty.coverage.status == "complete"
    assert res_empty.files == ()

    mock_server.send_request.return_value = {
        "outcome": "analyzed",
        "limitations": [],
        "scopeKind": "workspace",
        "view": "logical",
        "matchedRootIds": [],
        "files": [],
        "failedFiles": [valid_file.as_uri()],
        "skippedFiles": [],
    }
    res_partial_diag = ls.request_symbol_query(ws_query)
    assert res_partial_diag.coverage.status == "partial"
    assert len(res_partial_diag.coverage.failed_files) == 1

    mock_server.send_request.return_value = {
        "outcome": "unsupported",
        "code": "matlab_unavailable",
        "scopeKind": "workspace",
        "view": "logical",
    }
    res_unsup = ls.request_symbol_query(ws_query)
    assert res_unsup.coverage.status == "unsupported"
    assert res_unsup.coverage.unsupported_codes == ("matlab_unavailable",)

    cm_err = SolidLSPException("stale", cause=LSPError(LSPErrorCodes.ContentModified, "changed"))
    cm_query = SymbolQuery(scope_kind="workspace", selector=SymbolQueryAllSelector(), view="physical", depth=2)
    mock_server.send_request.reset_mock()
    mock_server.send_request.side_effect = cm_err
    res_cm = ls.request_symbol_query(cm_query)
    assert mock_server.send_request.call_count == 1
    assert res_cm.coverage.status == "partial"
    assert res_cm.scope_kind == "workspace"
    assert res_cm.view == "physical"
    assert res_cm.depth == 2
    assert res_cm.coverage.limitations == ("content_modified",)

    mock_server.send_request.side_effect = TimeoutError("timed out")
    res_timeout_direct = ls.request_symbol_query(ws_query)
    assert res_timeout_direct.coverage.status == "partial"
    assert res_timeout_direct.coverage.limitations == ("timeout",)

    mock_server.send_request.side_effect = SolidLSPException("wrapped timeout", cause=TimeoutError("timed out"))
    res_timeout_wrapped = ls.request_symbol_query(ws_query)
    assert res_timeout_wrapped.coverage.status == "partial"
    assert res_timeout_wrapped.coverage.limitations == ("timeout",)

    mock_server.send_request.side_effect = SolidLSPException("bad params", cause=LSPError(ErrorCodes.InvalidParams, "bad"))
    with pytest.raises(SolidLSPException):
        ls.request_symbol_query(ws_query)

    mock_server.send_request.side_effect = SolidLSPException("cancelled", cause=LSPError(LSPErrorCodes.RequestCancelled, "cancelled"))
    with pytest.raises(SolidLSPException):
        ls.request_symbol_query(ws_query)

    # 6. Strict fail-closed validation: dangling IDs, explicit null childIds, duplicates, cycles, diamonds, reachability & boundary invariant
    ws_depth1_query = SymbolQuery(scope_kind="workspace", selector=SymbolQueryAllSelector(), view="logical", depth=1)
    mock_server.send_request.side_effect = None
    malformed_cases: list[tuple[SymbolQuery, dict[str, Any], str]] = [
        (
            ws_query,
            {
                "outcome": "analyzed",
                "limitations": [],
                "scopeKind": "workspace",
                "view": "logical",
                "matchedRootIds": ["missing_id"],
                "files": [],
                "failedFiles": [],
                "skippedFiles": [],
            },
            "missing_id",
        ),
        (
            ws_depth1_query,
            {
                "outcome": "analyzed",
                "limitations": [],
                "scopeKind": "workspace",
                "view": "logical",
                "matchedRootIds": ["s1"],
                "files": [make_file(valid_file, [make_sym("s1", "compile", child_ids=["dangling"])])],
                "failedFiles": [],
                "skippedFiles": [],
            },
            "dangling childIds",
        ),
        (
            ws_depth1_query,
            {
                "outcome": "analyzed",
                "limitations": [],
                "scopeKind": "workspace",
                "view": "logical",
                "matchedRootIds": ["s1"],
                "files": [
                    make_file(
                        valid_file,
                        [
                            make_sym("s1", "compile", child_ids=["s2", "s2"]),
                            make_sym("s2", "inner"),
                        ],
                    )
                ],
                "failedFiles": [],
                "skippedFiles": [],
            },
            "duplicate IDs",
        ),
        (
            ws_query,
            {
                "outcome": "analyzed",
                "limitations": [],
                "scopeKind": "workspace",
                "view": "logical",
                "matchedRootIds": ["s1"],
                "files": [make_file(valid_file, [{**make_sym("s1", "compile"), "childIds": None}])],
                "failedFiles": [],
                "skippedFiles": [],
            },
            "must not contain null field values",
        ),
        (
            ws_depth1_query,
            {
                "outcome": "analyzed",
                "limitations": [],
                "scopeKind": "workspace",
                "view": "logical",
                "matchedRootIds": ["s1"],
                "files": [make_file(valid_file, [{**make_sym("s1", "compile"), "childIds": "not-a-list"}])],
                "failedFiles": [],
                "skippedFiles": [],
            },
            "must be a list",
        ),
        (
            ws_depth1_query,
            {
                "outcome": "analyzed",
                "limitations": [],
                "scopeKind": "workspace",
                "view": "logical",
                "matchedRootIds": ["s1"],
                "files": [make_file(valid_file, [make_sym("s1", "compile", child_ids=["s1"])])],
                "failedFiles": [],
                "skippedFiles": [],
            },
            "self-loop",
        ),
        (
            ws_depth1_query,
            {
                "outcome": "analyzed",
                "limitations": [],
                "scopeKind": "workspace",
                "view": "logical",
                "matchedRootIds": ["s1", "s2"],
                "files": [
                    make_file(
                        valid_file,
                        [
                            make_sym("s1", "a", child_ids=["s2"]),
                            make_sym("s2", "b", child_ids=["s1"]),
                        ],
                    )
                ],
                "failedFiles": [],
                "skippedFiles": [],
            },
            "cycle detected",
        ),
        (
            ws_depth1_query,
            {
                "outcome": "analyzed",
                "limitations": [],
                "scopeKind": "workspace",
                "view": "logical",
                "matchedRootIds": ["s1", "s2"],
                "files": [
                    make_file(
                        valid_file,
                        [
                            make_sym("s1", "a", child_ids=["s3"]),
                            make_sym("s2", "b", child_ids=["s3"]),
                            make_sym("s3", "c"),
                        ],
                    )
                ],
                "failedFiles": [],
                "skippedFiles": [],
            },
            "multiple parents",
        ),
        (
            ws_query,
            {
                "outcome": "analyzed",
                "limitations": [],
                "scopeKind": "workspace",
                "view": "logical",
                "matchedRootIds": ["s1"],
                "files": [
                    make_file(
                        valid_file,
                        [
                            make_sym("s1", "compile"),
                            make_sym("s_extra", "unreachable"),
                        ],
                    )
                ],
                "failedFiles": [],
                "skippedFiles": [],
            },
            "unreachable",
        ),
        (
            ws_query,
            {
                "outcome": "analyzed",
                "limitations": [],
                "scopeKind": "workspace",
                "view": "logical",
                "matchedRootIds": ["s1", "s2"],
                "files": [
                    make_file(
                        valid_file,
                        [
                            make_sym("s1", "compile", child_ids=["s2"]),
                            make_sym("s2", "inner"),
                        ],
                    )
                ],
                "failedFiles": [],
                "skippedFiles": [],
            },
            "must omit 'childIds'",
        ),
        (
            ws_depth1_query,
            {
                "outcome": "analyzed",
                "limitations": [],
                "scopeKind": "workspace",
                "view": "logical",
                "matchedRootIds": ["s1"],
                "files": [
                    make_file(
                        valid_file,
                        [
                            make_sym("s1", "compile", child_ids=["s2"]),
                            make_sym("s2", "inner", child_ids=[]),
                        ],
                    )
                ],
                "failedFiles": [],
                "skippedFiles": [],
            },
            "must omit 'childIds'",
        ),
        (
            ws_depth1_query,
            {
                "outcome": "analyzed",
                "limitations": [],
                "scopeKind": "workspace",
                "view": "logical",
                "matchedRootIds": ["s1"],
                "files": [make_file(valid_file, [make_sym("s1", "compile")])],
                "failedFiles": [],
                "skippedFiles": [],
            },
            "missing required 'childIds'",
        ),
    ]
    for q_case, bad_payload, err_match in malformed_cases:
        mock_server.send_request.return_value = bad_payload
        with pytest.raises(SolidLSPException, match=err_match):
            ls.request_symbol_query(q_case)

    # 7. Retain independent limitations and count rejected diagnostics alongside valid symbols.
    mock_server.send_request.return_value = {
        "outcome": "analyzed",
        "limitations": ["workspace_discovery"],
        "scopeKind": "workspace",
        "view": "logical",
        "matchedRootIds": ["s1", "s_ign"],
        "files": [
            make_file(valid_file, [make_sym("s1", "compile", qname="aa.compile")], sha=valid_sha),
            make_file(ignored_file, [make_sym("s_ign", "skip")]),
        ],
        "failedFiles": [
            (indexed_root / "broken.m").as_uri(),
            outside_file.as_uri(),
            (outside_dir / "other.m").as_uri(),
            (ignored_dir / "hidden.m").as_uri(),
        ],
        "skippedFiles": [],
    }
    res_partial = ls.request_symbol_query(ws_query)
    assert res_partial.coverage.status == "partial"
    assert res_partial.coverage.dropped_locations
    assert res_partial.coverage.limitations == ("workspace_discovery",)
    assert res_partial.coverage.failed_count == 4
    assert [rec.name for group in res_partial.files for rec in group.symbols] == ["compile"]
    assert res_partial.coverage.failed_files == (os.path.join("src", "broken.m"),)
    assert sorted(d.reason for d in res_partial.coverage.dropped_diagnostics) == [
        "ignored_path",
        "outside_repository",
        "outside_repository",
    ]

    # 8. Overlapping prefix folder, ignored path, and untrusted symlink drop records -> partial (never empty complete)
    mock_server.send_request.return_value = {
        "outcome": "analyzed",
        "limitations": [],
        "scopeKind": "workspace",
        "view": "logical",
        "matchedRootIds": ["s1", "s_bad"],
        "files": [
            make_file(valid_file, [make_sym("s1", "compile")]),
            make_file(sibling_file, [make_sym("s_bad", "shadow")]),
        ],
        "failedFiles": [],
        "skippedFiles": [],
    }
    res_overlap = ls.request_symbol_query(ws_query)
    assert res_overlap.coverage.status == "partial" and res_overlap.coverage.dropped_locations
    assert res_overlap.matched_root_ids == ["s1"]

    mock_server.send_request.return_value = {
        "outcome": "analyzed",
        "limitations": [],
        "scopeKind": "workspace",
        "view": "logical",
        "matchedRootIds": ["s_ign"],
        "files": [make_file(ignored_file, [make_sym("s_ign", "skip")])],
        "failedFiles": [],
        "skippedFiles": [],
    }
    res_ign = ls.request_symbol_query(ws_query)
    assert res_ign.coverage.status == "partial" and res_ign.coverage.dropped_locations and res_ign.files == ()

    monkeypatch.setattr(mls_mod, "is_symlink_or_junction", lambda p: str(p).endswith("linked.m"))
    mock_server.send_request.return_value = {
        "outcome": "analyzed",
        "limitations": [],
        "scopeKind": "workspace",
        "view": "logical",
        "matchedRootIds": ["s_link"],
        "files": [make_file(symlink_file, [make_sym("s_link", "linked")])],
        "failedFiles": [],
        "skippedFiles": [],
    }
    res_link = ls.request_symbol_query(ws_query)
    assert res_link.coverage.status == "partial" and res_link.coverage.dropped_locations and res_link.files == ()

    # 9. Admission pruning matrix:
    #    (a) Rejected child of admitted expanded parent -> parent keeps child_ids == () (not None)
    #    (b) Rejected parent, child not independently matched -> both pruned (no orphan files)
    #    (c) Rejected parent, independently matched admitted child -> child survives as root, status == partial
    #    (d) Projected-view completeness: unprojected peer does not affect depth=0 logical query completeness
    monkeypatch.setattr(mls_mod, "is_symlink_or_junction", lambda _p: False)
    mock_server.send_request.return_value = {
        "outcome": "analyzed",
        "limitations": [],
        "scopeKind": "workspace",
        "view": "logical",
        "matchedRootIds": ["cls"],
        "files": [
            make_file(widget_class_file, [make_sym("cls", "Widget", kind=int(ls_types.SymbolKind.Class), child_ids=["ign_child"])]),
            make_file(ignored_file, [make_sym("ign_child", "skip")]),
        ],
        "failedFiles": [],
        "skippedFiles": [],
    }
    res_dropped_child = ls.request_symbol_query(ws_depth1_query)
    assert res_dropped_child.coverage.status == "partial" and res_dropped_child.coverage.dropped_locations
    assert res_dropped_child.matched_root_ids == ["cls"]
    assert len(res_dropped_child.files) == 1
    assert len(res_dropped_child.files[0].symbols) == 1
    assert res_dropped_child.files[0].symbols[0].child_ids == ()
    assert [group.snapshot.uri for group in res_dropped_child.files] == [widget_class_file.as_uri()]

    mock_server.send_request.return_value = {
        "outcome": "analyzed",
        "limitations": [],
        "scopeKind": "workspace",
        "view": "logical",
        "matchedRootIds": ["ign_parent"],
        "files": [
            make_file(ignored_file, [make_sym("ign_parent", "IgnoredCls", kind=int(ls_types.SymbolKind.Class), child_ids=["ext_helper"])]),
            make_file(widget_helper_file, [make_sym("ext_helper", "helper", kind=int(ls_types.SymbolKind.Method))]),
        ],
        "failedFiles": [],
        "skippedFiles": [],
    }
    res_orphan = ls.request_symbol_query(ws_depth1_query)
    assert res_orphan.coverage.status == "partial" and res_orphan.coverage.dropped_locations
    assert res_orphan.matched_root_ids == []
    assert res_orphan.files == ()

    mock_server.send_request.return_value = {
        "outcome": "analyzed",
        "limitations": [],
        "scopeKind": "workspace",
        "view": "logical",
        "matchedRootIds": ["ign_parent", "ext_helper"],
        "files": [
            make_file(ignored_file, [make_sym("ign_parent", "IgnoredCls", kind=int(ls_types.SymbolKind.Class), child_ids=["ext_helper"])]),
            make_file(widget_helper_file, [make_sym("ext_helper", "helper", kind=int(ls_types.SymbolKind.Method), child_ids=[])]),
        ],
        "failedFiles": [],
        "skippedFiles": [],
    }
    res_surviving_child = ls.request_symbol_query(ws_depth1_query)
    assert res_surviving_child.coverage.status == "partial" and res_surviving_child.coverage.dropped_locations
    assert res_surviving_child.matched_root_ids == ["ext_helper"]
    assert len(res_surviving_child.files) == 1
    assert [s.id for s in res_surviving_child.files[0].symbols] == ["ext_helper"]
    assert res_surviving_child.files[0].symbols[0].child_ids == ()
    assert [group.snapshot.uri for group in res_surviving_child.files] == [widget_helper_file.as_uri()]

    # Projected-view completeness: depth=0 query returning only helper.m stays complete even when Widget.m is ignored
    orig_ignore = ls.is_ignored_path
    ls.is_ignored_path = lambda rel, **kwargs: rel.replace("\\", "/").endswith("Widget.m") or orig_ignore(rel, **kwargs)
    mock_server.send_request.return_value = {
        "outcome": "analyzed",
        "limitations": [],
        "scopeKind": "workspace",
        "view": "logical",
        "matchedRootIds": ["ext_helper"],
        "files": [
            make_file(
                widget_helper_file, [make_sym("ext_helper", "helper", kind=int(ls_types.SymbolKind.Method), qname="pkg.Widget.helper")]
            )
        ],
        "failedFiles": [],
        "skippedFiles": [],
    }
    res_projected_complete = ls.request_symbol_query(ws_query)
    assert res_projected_complete.coverage.status == "complete"
    assert res_projected_complete.coverage.dropped_locations == ()
    ls.is_ignored_path = orig_ignore

    # 10. Root-is-also-descendant at depth=1: materialization caps every root at depth 1 while preserving root count
    mock_server.send_request.return_value = {
        "outcome": "analyzed",
        "limitations": [],
        "scopeKind": "workspace",
        "view": "logical",
        "matchedRootIds": ["outer", "mid", "inner"],
        "files": [
            make_file(
                valid_file,
                [
                    make_sym("outer", "outer", name_path="outer", child_ids=["mid"]),
                    make_sym("mid", "mid", name_path="outer/mid", child_ids=["inner"]),
                    make_sym("inner", "inner", name_path="outer/mid/inner", child_ids=[]),
                ],
            )
        ],
        "failedFiles": [],
        "skippedFiles": [],
    }
    res_chain = ls.request_symbol_query(ws_depth1_query)
    assert res_chain.coverage.status == "complete"
    assert res_chain.depth == 1
    chain_mat = ls.materialize_symbol_query_result(res_chain, include_body=False)
    assert [n["name"] for n in chain_mat] == ["outer", "mid", "inner"]
    assert [c["name"] for c in chain_mat[0]["children"]] == ["mid"]
    assert chain_mat[0]["children"][0]["children"] == []
    assert chain_mat[0]["children"][0]["parent"] is chain_mat[0]
    assert [c["name"] for c in chain_mat[1]["children"]] == ["inner"]
    assert chain_mat[1]["children"][0]["children"] == []
    assert chain_mat[1]["children"][0]["parent"] is chain_mat[1]
    assert chain_mat[2]["children"] == []

    # 11. Materialization attaches parent ONLY for same-file lexical children, never for cross-file logical members
    mock_server.send_request.return_value = {
        "outcome": "analyzed",
        "limitations": [],
        "scopeKind": "file",
        "view": "logical",
        "matchedRootIds": ["cls"],
        "files": [
            make_file(
                widget_class_file,
                [
                    make_sym(
                        "cls",
                        "Widget",
                        kind=int(ls_types.SymbolKind.Class),
                        qname="pkg.Widget",
                        child_ids=["ext_helper"],
                    )
                ],
            ),
            make_file(
                widget_helper_file,
                [
                    make_sym(
                        "ext_helper",
                        "helper",
                        kind=int(ls_types.SymbolKind.Method),
                        qname="pkg.Widget.helper",
                    )
                ],
            ),
        ],
        "failedFiles": [],
        "skippedFiles": [],
    }
    widget_query = SymbolQuery(
        scope_kind="file",
        scope_relative_path="src/+pkg/@Widget/Widget.m",
        selector=SymbolQueryAllSelector(top_level_only=True),
        view="logical",
        depth=1,
    )
    widget_res = ls.request_symbol_query(widget_query)
    assert widget_res.coverage.status == "complete"
    assert [group.snapshot.uri for group in widget_res.files] == [widget_class_file.as_uri(), widget_helper_file.as_uri()]
    widget_mat = ls.materialize_symbol_query_result(widget_res, include_body=False)
    assert len(widget_mat) == 1
    assert len(widget_mat[0]["children"]) == 1
    ext_child = widget_mat[0]["children"][0]
    assert ext_child["name_path"] == "helper"
    assert "parent" not in ext_child
    assert ext_child["location"]["relativePath"].replace("\\", "/") == "src/+pkg/@Widget/helper.m"

    # 12. File-scoped logical query rejects a misplaced sibling ID in matchedRootIds -> prunes over-depth descendants & downgrades to partial
    mock_server.send_request.return_value = {
        "outcome": "analyzed",
        "limitations": [],
        "scopeKind": "file",
        "view": "logical",
        "matchedRootIds": ["cls", "ext_helper"],
        "files": [
            make_file(
                widget_class_file,
                [
                    make_sym(
                        "cls",
                        "Widget",
                        kind=int(ls_types.SymbolKind.Class),
                        qname="pkg.Widget",
                        child_ids=["ext_helper"],
                    )
                ],
            ),
            make_file(
                widget_helper_file,
                [
                    make_sym(
                        "ext_helper",
                        "helper",
                        kind=int(ls_types.SymbolKind.Method),
                        qname="pkg.Widget.helper",
                        child_ids=["nested_in_helper"],
                    ),
                    make_sym(
                        "nested_in_helper",
                        "nestedInHelper",
                        kind=int(ls_types.SymbolKind.Function),
                        name_path="helper/nestedInHelper",
                    ),
                ],
            ),
        ],
        "failedFiles": [],
        "skippedFiles": [],
    }
    bad_root_res = ls.request_symbol_query(widget_query)
    assert bad_root_res.coverage.status == "partial"
    assert bad_root_res.coverage.dropped_locations
    assert bad_root_res.matched_root_ids == ["cls"]
    assert [group.snapshot.uri for group in bad_root_res.files] == [widget_class_file.as_uri(), widget_helper_file.as_uri()]
    assert [s.id for s in bad_root_res.files[0].symbols] == ["cls"]
    assert [s.id for s in bad_root_res.files[1].symbols] == ["ext_helper"]
    assert bad_root_res.files[1].symbols[0].child_ids is None
    bad_root_mat = ls.materialize_symbol_query_result(bad_root_res, include_body=False)
    assert [n["name"] for n in bad_root_mat] == ["Widget"]
    assert [c["name"] for c in bad_root_mat[0]["children"]] == ["helper"]
    assert bad_root_mat[0]["children"][0]["children"] == []
    assert "parent" not in bad_root_mat[0]["children"][0]


@pytest.mark.parametrize(
    "case_id, source_record",
    [
        ("closed_missing_digest", {"lifecycleState": "closed"}),
        ("closed_null_digest", {"lifecycleState": "closed", "rawByteSha256": None}),
        ("closed_null_open_version", {"lifecycleState": "closed", "openVersion": None, "rawByteSha256": "VALID_SHA"}),
        ("open_missing_digest", {"lifecycleState": "open", "openVersion": 1}),
        ("open_null_digest", {"lifecycleState": "open", "openVersion": 1, "textUtf8Sha256": None}),
        ("open_missing_version", {"lifecycleState": "open", "textUtf8Sha256": "VALID_SHA"}),
        ("open_null_version", {"lifecycleState": "open", "openVersion": None, "textUtf8Sha256": "VALID_SHA"}),
    ],
)
def test_symbol_query_rejects_incomplete_source_revision(
    tmp_path: pathlib.Path,
    case_id: str,
    source_record: dict[str, Any],
) -> None:
    """Verify public request_symbol_query rejects incomplete and null-field source records."""
    import hashlib
    from unittest.mock import MagicMock

    from solidlsp import ls_types
    from solidlsp.ls import SymbolQuery, SymbolQueryAllSelector

    src_dir = tmp_path / "src"
    src_dir.mkdir(parents=True, exist_ok=True)
    target_file = src_dir / "demo.m"
    raw_bytes = b"function demo()\n    x = 1;\nend\n"
    target_file.write_bytes(raw_bytes)
    valid_sha = hashlib.sha256(raw_bytes).hexdigest()

    ls = MatlabLanguageServer.__new__(MatlabLanguageServer)
    ls.repository_root_path = str(tmp_path)
    ls.server_started = True
    ls.open_file_buffers = {}
    ls.config = MagicMock()
    ls.config.is_project_trusted = False
    ls.config.encoding = "utf-8"
    ls._abs_workspace_folders_indexed = [str(src_dir)]
    ls._abs_workspace_folders_additional = []
    ls._abs_workspace_folders_all = [str(src_dir)]
    ls.is_ignored_path = lambda _rel, **_kwargs: False
    ls._protocol_session = MatlabLanguageServer._MatlabAnalysisProtocolSession(
        version=MATLAB_ANALYSIS_PROTOCOL_VERSION,
        index_workspace=True,
    )
    mock_server = MagicMock()
    ls.server = mock_server

    record = {"uri": target_file.as_uri(), **source_record}
    for key, val in list(record.items()):
        if val == "VALID_SHA":
            record[key] = valid_sha

    mock_server.send_request.return_value = {
        "outcome": "analyzed",
        "limitations": [],
        "scopeKind": "file",
        "view": "physical",
        "matchedRootIds": ["s1"],
        "files": [
            {
                "revision": record,
                "symbols": [
                    {
                        "id": "s1",
                        "name": "demo",
                        "kind": int(ls_types.SymbolKind.Function),
                        "namePath": "demo",
                        "containerName": "",
                        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 2, "character": 3}},
                        "selectionRange": {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 13}},
                    }
                ],
            }
        ],
        "failedFiles": [],
        "skippedFiles": [],
    }

    query = SymbolQuery(scope_kind="file", scope_relative_path="src/demo.m", selector=SymbolQueryAllSelector(), view="physical")
    with pytest.raises(SolidLSPException, match="sources\\[0\\]"):
        ls.request_symbol_query(query)


def test_symbol_body_requires_exact_admitted_revision(tmp_path: pathlib.Path) -> None:
    """A result cannot borrow a snapshot through a matching path or a previous revision."""
    from dataclasses import replace

    from solidlsp.ls import CatalogSymbolRecord, SymbolQueryFile, SymbolQueryResult
    from solidlsp.ls_exceptions import StaleSymbolSourceError
    from solidlsp.symbol_source import DiskSourceEvidence, SymbolSourceSnapshot

    ls, _, root = _setup_refs_with_status_server(tmp_path)
    file = root / "main.m"
    file.write_bytes(b"function main()\nend\n")
    uri = file.as_uri()
    alias = uri.replace("main.m", "%6Dain.m")
    snapshot = SymbolSourceSnapshot(
        uri=uri,
        absolute_path=str(file),
        relative_path=file.name,
        evidence=DiskSourceEvidence(raw_byte_sha256=_make_closed_source_record(file)["rawByteSha256"]),
    )
    location: ls_types.Range = {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 13}}
    symbol = CatalogSymbolRecord(
        id="one",
        name="main",
        kind=ls_types.SymbolKind.Function,
        name_path="main",
        container_name="",
        range=location,
        selection_range=location,
    )
    with pytest.raises(ValueError, match="non-empty"):
        SymbolQueryFile(snapshot=snapshot, symbols=())

    result = SymbolQueryResult(
        scope_kind="file",
        view="physical",
        depth=0,
        matched_root_ids=["one"],
        files=(SymbolQueryFile(snapshot=snapshot, symbols=(symbol,)),),
    )
    with pytest.raises(StaleSymbolSourceError):
        ls.materialize_symbol_query_result(
            replace(
                result,
                files=(
                    SymbolQueryFile(
                        snapshot=replace(snapshot, uri=alias, evidence=DiskSourceEvidence(raw_byte_sha256="0" * 64)), symbols=(symbol,)
                    ),
                ),
            ),
            include_body=True,
        )
    with pytest.raises(StaleSymbolSourceError):
        ls.materialize_symbol_query_result(
            replace(result, files=(SymbolQueryFile(snapshot=replace(snapshot, absolute_path=str(root / "other.m")), symbols=(symbol,)),)),
            include_body=False,
        )

    stale = replace(snapshot, uri=alias, evidence=DiskSourceEvidence(raw_byte_sha256="0" * 64))
    other = replace(symbol, id="two")
    conflicting = replace(
        result,
        matched_root_ids=["one", "two"],
        files=(SymbolQueryFile(snapshot=snapshot, symbols=(symbol,)), SymbolQueryFile(snapshot=stale, symbols=(other,))),
    )
    for include_body in (False, True):
        with pytest.raises(StaleSymbolSourceError):
            ls.materialize_symbol_query_result(conflicting, include_body=include_body)

    # materialization must also reject inconsistent results supplied directly by callers
    duplicate = replace(snapshot, evidence=stale.evidence)
    for snapshots in ((duplicate, snapshot), (snapshot, duplicate)):
        with pytest.raises(StaleSymbolSourceError):
            ls.materialize_symbol_query_result(
                replace(result, files=tuple(SymbolQueryFile(snapshot=snap, symbols=(symbol,)) for snap in snapshots)),
                include_body=False,
            )

    wrong_file = root / "other.m"
    wrong_file.write_bytes(b"function test()\nend\n")
    misplaced = replace(
        snapshot,
        absolute_path=str(wrong_file),
        relative_path=wrong_file.name,
        evidence=DiskSourceEvidence(raw_byte_sha256=_make_closed_source_record(wrong_file)["rawByteSha256"]),
    )
    with pytest.raises(StaleSymbolSourceError):
        ls.materialize_symbol_query_result(
            replace(result, files=(SymbolQueryFile(snapshot=misplaced, symbols=(symbol,)),)), include_body=True
        )
    # ownership comes from the enclosing file group, never from a symbol-supplied path
    with pytest.raises(StaleSymbolSourceError):
        ls.materialize_symbol_query_result(
            replace(result, files=(SymbolQueryFile(snapshot=replace(snapshot, absolute_path=str(wrong_file)), symbols=(symbol,)),)),
            include_body=False,
        )


def test_symbol_query_rejects_duplicate_file_identities(tmp_path: pathlib.Path) -> None:
    """Reject aliases before returning even a metadata-only result, regardless of root order."""
    from solidlsp.ls import SymbolQuery, SymbolQueryAllSelector

    ls, server, root = _setup_refs_with_status_server(tmp_path)
    file = root / "main.m"
    file.write_bytes(b"function main()\nend\nfunction local()\nend\n")
    source = _make_closed_source_record(file)
    uri = file.as_uri()
    query = SymbolQuery(scope_kind="file", scope_relative_path=file.name, selector=SymbolQueryAllSelector(), view="physical")

    def symbol(name: str, line: int) -> dict[str, Any]:
        return {
            "id": name,
            "name": name,
            "namePath": name,
            "containerName": "",
            "kind": int(ls_types.SymbolKind.Function),
            "range": {"start": {"line": line, "character": 0}, "end": {"line": line + 1, "character": 3}},
            "selectionRange": {"start": {"line": line, "character": 9}, "end": {"line": line, "character": 9 + len(name)}},
        }

    reply = {
        "outcome": "analyzed",
        "limitations": [],
        "scopeKind": "file",
        "view": "physical",
        "matchedRootIds": ["main", "local"],
        "files": [{"revision": source, "symbols": [symbol("main", 0), symbol("local", 2)]}],
        "failedFiles": [],
        "skippedFiles": [],
    }
    server.send_request.return_value = reply
    result = ls.request_symbol_query(query)
    assert len(result.files) == 1
    nodes = ls.materialize_symbol_query_result(result, include_body=True)
    assert [node["name"] for node in nodes] == ["main", "local"]
    assert all(node["source_snapshot"] == result.files[0].snapshot for node in nodes)

    aliases = [uri.replace("main.m", "%6Dain.m")]
    if os.name == "nt":
        aliases.append(uri.replace("main.m", "MAIN.m"))
    for alias in aliases:
        for digest in ("0" * 64, source["rawByteSha256"]):
            for order in (["main", "local"], ["local", "main"]):
                server.send_request.return_value = {
                    **reply,
                    "matchedRootIds": order,
                    "files": [
                        {"revision": source, "symbols": [symbol("main", 0)]},
                        {"revision": {**source, "uri": alias, "rawByteSha256": digest}, "symbols": [symbol("local", 2)]},
                    ],
                }
                with pytest.raises(SolidLSPException, match="duplicate source"):
                    ls.request_symbol_query(query)


def test_symbol_query_enforces_exact_source_shapes_and_version_bounds(tmp_path: pathlib.Path) -> None:
    """Verify public request_symbol_query accepts exact open/closed shapes and int32 boundaries,
    while rejecting obsolete open rawByteSha256, mixed variants, extra keys, and invalid versions.
    """
    from unittest.mock import MagicMock

    from solidlsp import ls_types
    from solidlsp.ls import SymbolQuery, SymbolQueryAllSelector
    from solidlsp.symbol_source import DiskSourceEvidence, OpenSourceEvidence, SymbolSourceSnapshot

    src_dir = tmp_path / "src"
    src_dir.mkdir(parents=True, exist_ok=True)
    target_file = src_dir / "demo.m"
    target_file.write_bytes(b"function demo()\n    x = 1;\nend\n")
    closed_sha = "7972ec2a3b9e018414a8efbe97bf37611b9c27fc1f12a79d434203552c7cff63"
    open_sha = "e99513a5e843df0a264765d34b3e463cb27c018d9c7dff0517440e5114e3516f"

    ls = MatlabLanguageServer.__new__(MatlabLanguageServer)
    ls.repository_root_path = str(tmp_path)
    ls.server_started = True
    ls.open_file_buffers = {}
    ls.config = MagicMock()
    ls.config.is_project_trusted = False
    ls.config.encoding = "utf-8"
    ls._abs_workspace_folders_indexed = [str(src_dir)]
    ls._abs_workspace_folders_additional = []
    ls._abs_workspace_folders_all = [str(src_dir)]
    ls.is_ignored_path = lambda _rel, **_kwargs: False
    ls._protocol_session = MatlabLanguageServer._MatlabAnalysisProtocolSession(
        version=MATLAB_ANALYSIS_PROTOCOL_VERSION,
        index_workspace=True,
    )
    mock_server = MagicMock()
    ls.server = mock_server

    query = SymbolQuery(scope_kind="file", scope_relative_path="src/demo.m", selector=SymbolQueryAllSelector(), view="physical")

    def payload_with_source(source_record: dict[str, Any]) -> dict[str, Any]:
        return {
            "outcome": "analyzed",
            "limitations": [],
            "scopeKind": "file",
            "view": "physical",
            "matchedRootIds": ["s1"],
            "files": [
                {
                    "revision": {"uri": target_file.as_uri(), **source_record},
                    "symbols": [
                        {
                            "id": "s1",
                            "name": "demo",
                            "kind": int(ls_types.SymbolKind.Function),
                            "namePath": "demo",
                            "containerName": "",
                            "range": {"start": {"line": 0, "character": 0}, "end": {"line": 2, "character": 3}},
                            "selectionRange": {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 13}},
                        }
                    ],
                }
            ],
            "failedFiles": [],
            "skippedFiles": [],
        }

    # 1. Valid closed and open records (including zero and the int32 limits)
    mock_server.send_request.return_value = payload_with_source({"lifecycleState": "closed", "rawByteSha256": closed_sha})
    closed_res = ls.request_symbol_query(query)
    assert len(closed_res.files) == 1
    assert isinstance(closed_res.files[0].snapshot, SymbolSourceSnapshot)
    assert closed_res.files[0].snapshot.evidence == DiskSourceEvidence(raw_byte_sha256=closed_sha)

    for raw_ver, expected_ver in ((0, 0), (-2147483648, -2147483648), (2147483647, 2147483647)):
        mock_server.send_request.return_value = payload_with_source(
            {"lifecycleState": "open", "openVersion": raw_ver, "textUtf8Sha256": open_sha}
        )
        open_res = ls.request_symbol_query(query)
        assert len(open_res.files) == 1
        assert open_res.files[0].snapshot.evidence == OpenSourceEvidence(open_version=expected_ver, text_utf8_sha256=open_sha)
        assert type(open_res.files[0].snapshot.evidence.open_version) is int

    # reject invalid file identities in the owning revision
    invalid_names = ("%0Ademo.m", "demo.m?x", "demo.m#L1", "%2e%2e/demo.m", "%ZZdemo.m", "%2Fdemo.m")
    invalid_uris = [target_file.as_uri().replace("/demo.m", "/" + name) for name in invalid_names]
    invalid_uris.extend(["file:////demo.m", "file://%2fsrv/share/demo.m"])
    for invalid_uri in invalid_uris:
        malformed = payload_with_source({"lifecycleState": "closed", "rawByteSha256": closed_sha})
        malformed["files"][0]["revision"]["uri"] = invalid_uri
        mock_server.send_request.return_value = malformed
        with pytest.raises(SolidLSPException, match=r"sources\[0\]"):
            ls.request_symbol_query(query)

    # 2. Reject obsolete open rawByteSha256, mixed variants, forbidden keys, unknown keys, and bad version values
    invalid_records: list[tuple[str, dict[str, Any]]] = [
        ("open_obsolete_raw_byte_sha", {"lifecycleState": "open", "openVersion": 1, "rawByteSha256": open_sha}),
        (
            "open_mixed_digests",
            {"lifecycleState": "open", "openVersion": 1, "textUtf8Sha256": open_sha, "rawByteSha256": open_sha},
        ),
        ("open_extra_key", {"lifecycleState": "open", "openVersion": 1, "textUtf8Sha256": open_sha, "extra": True}),
        ("closed_text_digest", {"lifecycleState": "closed", "textUtf8Sha256": closed_sha}),
        (
            "closed_mixed_digests",
            {"lifecycleState": "closed", "rawByteSha256": closed_sha, "textUtf8Sha256": closed_sha},
        ),
        ("closed_with_open_version", {"lifecycleState": "closed", "openVersion": 0, "rawByteSha256": closed_sha}),
        ("closed_extra_key", {"lifecycleState": "closed", "rawByteSha256": closed_sha, "extra": 1}),
        ("open_bool_true", {"lifecycleState": "open", "openVersion": True, "textUtf8Sha256": open_sha}),
        ("open_bool_false", {"lifecycleState": "open", "openVersion": False, "textUtf8Sha256": open_sha}),
        ("open_float", {"lifecycleState": "open", "openVersion": 2.0, "textUtf8Sha256": open_sha}),
        ("open_fraction", {"lifecycleState": "open", "openVersion": 1.5, "textUtf8Sha256": open_sha}),
        ("open_string", {"lifecycleState": "open", "openVersion": "1", "textUtf8Sha256": open_sha}),
        ("open_inf", {"lifecycleState": "open", "openVersion": float("inf"), "textUtf8Sha256": open_sha}),
        ("open_nan", {"lifecycleState": "open", "openVersion": float("nan"), "textUtf8Sha256": open_sha}),
        ("open_underflow", {"lifecycleState": "open", "openVersion": -2147483649, "textUtf8Sha256": open_sha}),
        ("open_overflow", {"lifecycleState": "open", "openVersion": 2147483648, "textUtf8Sha256": open_sha}),
    ]
    for case_name, bad_rec in invalid_records:
        mock_server.send_request.return_value = payload_with_source(bad_rec)
        with pytest.raises(SolidLSPException, match="sources\\[0\\]"):
            ls.request_symbol_query(query), f"Expected rejection for {case_name}"


@pytest.mark.parametrize("index_workspace", [False, True])
@pytest.mark.parametrize("target_kind", ["name", "script"])
def test_outgoing_content_modified_is_terminal(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    index_workspace: bool,
    target_kind: str,
) -> None:
    """Verify matlab/resolveOutgoingCalls never client-retries ContentModified (-32801)."""
    from solidlsp import ls_process
    from solidlsp.ls_process import LanguageServerInterface, Request
    from solidlsp.ls_types import SymbolKind
    from solidlsp.lsp_protocol_handler.lsp_types import LSPErrorCodes
    from solidlsp.lsp_protocol_handler.server import LSPError
    from solidlsp.navigation import ScriptTarget

    monkeypatch.setattr(ls_process.time, "sleep", lambda _seconds: None)

    class _ScriptedMatlabLsp(LanguageServerInterface):
        def __init__(self, results: list[Request.Result]) -> None:
            super().__init__(LanguageServerId.MATLAB, lambda _line: logging.INFO)
            self._results = list(results)
            self.sent_methods: list[str] = []

        def is_running(self) -> bool:
            return True

        def _start(self) -> None:
            pass

        def _stop(self, timeout: float) -> None:
            pass

        def _send_payload(self, payload: dict) -> None:
            self.sent_methods.append(payload["method"])
            req = self._pending_requests[payload["id"]]
            res = self._results.pop(0)
            if res.is_error():
                req.on_error(res.error)
            else:
                req.on_result(res.payload)

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    src_file = repo_root / ("demo.m" if target_kind == "name" else "script_demo.m")
    src_file.write_text(
        "function demo()\nend\n" if target_kind == "name" else "x = 1;\n",
        encoding="utf-8",
    )

    cm_err = Request.Result(error=LSPError(LSPErrorCodes.ContentModified, "workspace changed"))
    trap_ok = Request.Result(
        payload={
            "outcome": "analyzed",
            "callerId": "e1",
            "callerKind": "function" if target_kind == "name" else "script",
            "issues": [],
            "callees": [],
            "sites": [],
            "files": [
                {
                    "revision": {"uri": src_file.as_uri(), "lifecycleState": "closed", "rawByteSha256": "0" * 64},
                    "entities": [
                        {
                            "id": "e1",
                            "entityKind": "symbol" if target_kind == "name" else "file",
                            "name": src_file.stem,
                            "namePath": src_file.stem,
                            "containerName": "",
                            "symbolKind": int(SymbolKind.Function if target_kind == "name" else SymbolKind.File),
                            "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 6}},
                            "selectionRange": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 6}},
                        }
                    ],
                }
            ],
        }
    )

    scripted = _ScriptedMatlabLsp([cm_err, trap_ok])

    ls = object.__new__(MatlabLanguageServer)
    ls.repository_root_path = str(repo_root)
    ls._abs_workspace_folders_all = [str(repo_root.resolve())]
    ls.config = LanguageServerConfig(ls_id=LanguageServerId.MATLAB, ignored_paths=[])
    ls._custom_settings = SolidLSPSettings.CustomLSSettings({"index_workspace": index_workspace})
    ls.server = scripted
    ls.server_started = True
    ls.open_file_buffers = {}
    ls._open_file_buffers_lock = threading.Lock()
    ls._has_waited_for_cross_file_references = True
    ls._protocol_session = MatlabLanguageServer._MatlabAnalysisProtocolSession(
        version=MATLAB_ANALYSIS_PROTOCOL_VERSION,
        index_workspace=index_workspace,
    )
    cast(Any, ls).is_ignored_path = Mock(return_value=False)

    # Wire retryOnContentModified through the exact SolidLanguageServer._create_initialize_params hook
    ls._create_initialize_params()
    nav = ls.get_authoritative_navigation()

    if target_kind == "name":
        req_target: Any = nav.bind_name_target("demo.m", "/demo")
    else:
        snap, _view = nav.capture_source_view("script_demo.m")
        req_target = ScriptTarget(source=snap)

    with pytest.raises(SolidLSPException) as exc_info:
        nav.resolve_outgoing_calls(req_target)

    assert isinstance(exc_info.value.cause, LSPError)
    assert exc_info.value.cause.code == LSPErrorCodes.ContentModified
    assert scripted.sent_methods == ["matlab/resolveOutgoingCalls"]


def test_struct_shape_index_workspace_max_depth_and_started_guards(tmp_path: pathlib.Path) -> None:
    """Verify server_started pre-check, max_depth validation, and index_workspace gating."""
    ls_ok, mock_ok, _ = _start_mock_matlab_server(
        tmp_path,
        _valid_protocol_capabilities(textDocumentSync=1),
    )
    assert ls_ok._is_index_workspace_enabled() is True
    assert ls_ok.supports_struct_shape_for_server() is True
    assert ls_ok._get_wait_time_for_cross_file_referencing() == 0.0

    (pathlib.Path(ls_ok.repository_root_path) / "foo.m").write_bytes(b"cfg.a = 1;")
    cast(Any, ls_ok).is_ignored_path = Mock(return_value=False)
    target = _field_position(ls_ok, "foo.m")

    # Strict max_depth validation
    bad_depths: tuple[Any, ...] = (1.5, True, False, 0, -1, 9, "4")
    for bad_depth in bad_depths:
        with pytest.raises(ValueError, match="max_depth"):
            ls_ok.request_struct_shape_with_status(target, max_depth=bad_depth, site_mode="sampled")

    # reject an invalid site selection before sending a request
    bad_modes: tuple[Any, ...] = (None, False, True, "all")
    for mode in bad_modes:
        with pytest.raises(ValueError, match="site_mode"):
            ls_ok.request_struct_shape_with_status(target, site_mode=mode)
    mock_ok.send_request.assert_not_called()

    # index_workspace=False disables struct shape cleanly (after server_started and max_depth checks)
    ls_no_idx, mock_no_idx, _ = _start_mock_matlab_server(
        tmp_path,
        _valid_protocol_capabilities(textDocumentSync=1),
        custom_settings={"index_workspace": False},
    )
    assert ls_no_idx.supports_struct_shape_for_server() is False
    with pytest.raises(ValueError, match="max_depth"):
        ls_no_idx.request_struct_shape_with_status(target, max_depth=0, site_mode="sampled")
    no_idx_res = ls_no_idx.request_struct_shape_with_status(target, site_mode="counts")
    assert no_idx_res.site_mode == "counts"
    assert no_idx_res.status == "unsupported"
    assert "index_workspace" in (no_idx_res.coverage.unsupported_reason or "")
    mock_no_idx.send_request.assert_not_called()

    ls_no_idx.server_started = False
    with pytest.raises(SolidLSPException, match="Language Server not started"):
        ls_no_idx.request_struct_shape_with_status(target, max_depth=0, site_mode="sampled")


def test_struct_shape_counts_and_sampled_response_contracts(tmp_path: pathlib.Path) -> None:
    """Bind the reply format to the requested mode, including fields with only one occurrence."""
    ls, server, _ = _start_mock_matlab_server(tmp_path)
    cast(Any, ls).is_ignored_path = Mock(return_value=False)
    file = pathlib.Path(ls.repository_root_path) / "cfg.m"
    file.write_bytes(b"cfg.value = 1;\n")
    source = _make_closed_source_record(file)
    target = _field_position(ls, file.name)
    position = {"line": 0, "character": 0}
    field = {
        "produced": "always",
        "omittedBySource": [{"sourceId": 0, "producers": 1}],
    }
    counts = {
        "outcome": "analyzed",
        "workspaceScope": "closed_world_indexed_workspace",
        "query": {
            "sourceId": 0,
            "range": {"start": position, "end": {"line": 0, "character": 3}},
            "rootVariable": "cfg",
            "segments": [],
            "enclosingScope": "cfg",
            "origins": ["cfg:cfg"],
        },
        "maxDepth": 4,
        "truncatedByDepth": False,
        "sources": [source],
        "fields": {"value": field},
        "coverageCauses": [],
        "unresolvedCandidateCount": 0,
        "unresolvedCandidates": [],
        "failedFiles": [],
        "skippedFiles": [],
    }
    server.send_request.return_value = counts
    result = ls.request_struct_shape_with_status(target, site_mode="counts")
    server.send_request.assert_called_once_with(
        "matlab/structShapeWithStatus",
        {"target": {"kind": "position", "source": source, "position": position}, "maxDepth": 4, "siteMode": "counts"},
    )
    value = result.fields["value"]
    assert result.site_mode == "counts" and result.status == "complete"
    assert (value.producer_count, value.reader_count, value.existence_check_count) == (1, 0, 0)
    assert value.producers == value.readers == value.existence_checks == []

    # reject a reply for the other mode and any mixture of the two formats
    with pytest.raises(SolidLSPException, match="Invalid matlab/structShapeWithStatus response"):
        ls.request_struct_shape_with_status(target, site_mode="sampled")
    for extra in ({"siteContexts": []}, {"siteMode": "counts"}):
        server.send_request.return_value = {**counts, **extra}
        with pytest.raises(SolidLSPException, match="Invalid matlab/structShapeWithStatus response"):
            ls.request_struct_shape_with_status(target, site_mode="counts")
    for invalid in ({"producers": []}, {"readers": []}, {"existenceChecks": []}, {"produced": "never"}):
        server.send_request.return_value = {**counts, "fields": {"value": {**field, **invalid}}}
        with pytest.raises(SolidLSPException, match="Invalid matlab/structShapeWithStatus response"):
            ls.request_struct_shape_with_status(target, site_mode="counts")


def test_struct_shape_response_validation_and_trust_aware_drops(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Check struct shape records, shared site contexts and category coverage after path filtering."""
    import copy

    import solidlsp.language_servers.matlab_language_server as mls_mod

    ls, mock_server, _ = _start_mock_matlab_server(
        tmp_path,
        _valid_protocol_capabilities(textDocumentSync=1),
        ignored_paths=["ignored/**"],
    )
    repo_root = pathlib.Path(ls.repository_root_path)
    cfg_file = repo_root / "cfg.m"
    use_file = repo_root / "use.m"
    linked_prod = repo_root / "linked_prod.m"
    linked_read = repo_root / "linked_read.m"
    ignored_dir = repo_root / "ignored"
    ignored_dir.mkdir(exist_ok=True)
    ignored_file = ignored_dir / "hidden.m"
    outside_file = tmp_path / "outside.m"
    for f in (cfg_file, linked_read, ignored_file, outside_file):
        f.write_text("cfg.channel.cfoMax = 1;\n", encoding="utf-8")
    use_file.write_text("out = cfg.channel.cfoMax;\n" * 3 + "ok = isfield(cfg.channel, 'cfoMax');\n", encoding="utf-8")
    linked_prod.write_text("cfg.channel.cfoMax = 1;\ncfg.channel.cfoMax = 2;\n", encoding="utf-8")
    candidate_file = repo_root / "dynamic.m"
    candidate_file.write_text("".join(f"s.(k{i});\n" for i in range(40)), encoding="utf-8")
    cfg_record = _make_closed_source_record(cfg_file)
    use_record = _make_closed_source_record(use_file)

    ls_any = cast(Any, ls)
    ls_any.is_ignored_path = Mock(side_effect=lambda rel_path, **_kwargs: str(rel_path).replace("\\", "/").startswith("ignored/"))
    target = _field_position(ls, "cfg.m", 0, 0)

    r0 = {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 10}}

    def make_context(source_id: int, syntax_kind: str = "dotted_write") -> dict[str, Any]:
        return {
            "sourceId": source_id,
            "expression": "cfg.channel.cfoMax",
            "enclosingScope": "cfg",
            "syntaxKind": syntax_kind,
            "conditional": False,
        }

    # an intermediate container can be present without direct occurrences
    base_payload: dict[str, Any] = {
        "outcome": "analyzed",
        "workspaceScope": "closed_world_indexed_workspace",
        "sources": [cfg_record, use_record],
        "siteContexts": [make_context(0), make_context(1, "dotted_read"), make_context(1, "isfield_literal")],
        "query": {
            "sourceId": 0,
            "range": r0,
            "rootVariable": "cfg",
            "segments": [],
            "enclosingScope": "cfg",
            "origins": ["cfg:cfg"],
        },
        "maxDepth": 4,
        "truncatedByDepth": False,
        "unresolvedCandidateCount": 0,
        "coverageCauses": [],
        "fields": {
            "channel": {
                "produced": "always",
                "consumed": "required",
                "children": {
                    "cfoMax": {
                        "produced": "always",
                        "consumed": "required",
                        "hasExistenceCheck": True,
                        "producers": [{"contextId": 0, "range": r0}],
                        "readers": [{"contextId": 1, "range": r0}],
                        "existenceChecks": [{"contextId": 2, "range": r0}],
                    }
                },
            }
        },
        "unresolvedCandidates": [],
        "failedFiles": [],
        "skippedFiles": [],
    }

    # 1. Valid complete response with intermediate container node passes
    mock_server.send_request.return_value = copy.deepcopy(base_payload)
    res_ok = ls.request_struct_shape_with_status(target, site_mode="sampled")
    assert res_ok.site_mode == "sampled"
    assert res_ok.status == "complete"
    assert res_ok.produced_status == "complete"
    assert res_ok.consumed_status == "complete"
    assert res_ok.field_count == 2
    assert res_ok.truncated_by_field_limit is False
    assert res_ok.unresolved_candidate_count == 0
    assert res_ok.query is not None and res_ok.query.segments == ()
    channel = res_ok.fields["channel"]
    assert (channel.name, channel.path, channel.producer_count) == ("channel", "channel", 0)
    child = channel.children["cfoMax"]
    assert (child.name, child.path) == ("cfoMax", "channel.cfoMax")
    assert child.producers[0].context.relative_path == "cfg.m"
    assert child.readers[0].context.syntax_kind == "dotted_read"
    assert child.existence_checks[0].context.syntax_kind == "isfield_literal"
    assert (child.producer_count, child.reader_count, child.existence_check_count) == (1, 1, 1)

    # a source with only omitted reads can precede a sampled source in the revision table
    with_omissions = copy.deepcopy(base_payload)
    helper = repo_root / "worker.m"
    helper.write_text("out = cfg.channel.cfoMax;\n", encoding="utf-8")
    with_omissions["sources"].insert(1, _make_closed_source_record(helper))
    for context in with_omissions["siteContexts"][1:]:
        context["sourceId"] = 2
    value = with_omissions["fields"]["channel"]["children"]["cfoMax"]
    value["readers"] = [
        {"contextId": 1, "range": {"start": {"line": i, "character": 6}, "end": {"line": i, "character": 24}}} for i in range(3)
    ]
    omission = {"sourceId": 1, "readers": 1}
    value["omittedBySource"] = [omission]
    mock_server.send_request.return_value = with_omissions
    counted = ls.request_struct_shape_with_status(target, site_mode="sampled")
    assert counted.status == "complete"
    counted_value = counted.fields["channel"].children["cfoMax"]
    assert counted_value.reader_count == 4
    assert [site.context.relative_path for site in counted_value.readers] == ["use.m"] * 3

    # keep paths relative to the selected struct
    subtree = copy.deepcopy(base_payload)
    subtree["query"]["segments"] = ["channel"]
    subtree["fields"] = subtree["fields"]["channel"]["children"]
    mock_server.send_request.return_value = subtree
    projected = ls.request_struct_shape_with_status(_field_position(ls, "cfg.m", 0, 4), site_mode="sampled")
    assert projected.query is not None and projected.query.segments == ("channel",)
    assert projected.field_count == 1
    assert projected.fields["cfoMax"].path == "cfoMax"

    # 2. Valid partial response with an unbound parameter
    unbound_payload = copy.deepcopy(base_payload)
    unbound_payload["coverageCauses"] = [{"kind": "unresolved_candidates", "affects": ["produced"]}]
    unbound_payload["unresolvedCandidateCount"] = 1
    unbound_payload["unresolvedCandidates"] = [
        {
            "sourceId": 0,
            "range": r0,
            "expression": "cfg",
            "category": "producer",
            "kind": "unbound_param",
        }
    ]
    mock_server.send_request.return_value = unbound_payload
    res_unbound = ls.request_struct_shape_with_status(target, site_mode="sampled")
    assert res_unbound.status == "partial"
    assert res_unbound.produced_status == "partial"
    assert res_unbound.consumed_status == "complete"
    assert res_unbound.unresolved_candidates[0].kind == "unbound_param"

    # incomplete specialization affects consumption even without unresolved examples
    mock_server.send_request.return_value = {
        **base_payload,
        "coverageCauses": [{"kind": "analysis_incomplete", "affects": ["consumed"]}],
    }
    result = ls.request_struct_shape_with_status(target, site_mode="sampled")
    assert result.status == result.consumed_status == "partial"
    assert result.produced_status == "complete"
    assert result.fields["channel"].status == "complete"
    assert result.unresolved_candidate_count == 0

    # unsupported selections retain the requested depth and file diagnostics
    unsupported = {
        "outcome": "unsupported",
        "reason": "No struct at the selection.",
        "failedFiles": [],
        "skippedFiles": [use_file.as_uri()],
    }
    mock_server.send_request.return_value = unsupported
    refused = ls.request_struct_shape_with_status(target, max_depth=6, site_mode="counts")
    assert refused.site_mode == "counts"
    assert refused.status == refused.produced_status == refused.consumed_status == "unsupported"
    assert refused.coverage.unsupported_reason == "No struct at the selection."
    assert refused.skipped_files == ["use.m"]
    assert refused.max_depth == 6

    # 3. Strict pre-drop invariant rejections
    def mut(fn: Any) -> dict[str, Any]:
        d = copy.deepcopy(base_payload)
        fn(d)
        return d

    bad_payloads: list[Any] = [
        None,
        "bad",
        mut(lambda d: d.update(outcome="bogus")),
        mut(lambda d: d.pop("siteContexts")),
        mut(lambda d: d.update(siteContexts=None)),
        mut(lambda d: d["siteContexts"].append(make_context(0, "dotted_read"))),
        mut(lambda d: d["siteContexts"][2].update(d["siteContexts"][1])),
        mut(lambda d: d["siteContexts"][0].pop("expression")),
        mut(lambda d: d["siteContexts"][0].update(range=r0)),
        mut(lambda d: d["siteContexts"][0].update(viaHelper=None)),
        mut(lambda d: d["siteContexts"][0].update(conditional=0)),
        mut(lambda d: d["siteContexts"][0].update(syntaxKind="unknown")),
        mut(lambda d: d["fields"]["channel"]["children"]["cfoMax"]["producers"][0].update(expression="cfg.channel.cfoMax")),
        mut(lambda d: d["fields"]["channel"]["children"]["cfoMax"]["producers"][0].pop("contextId")),
        mut(lambda d: d["fields"]["channel"]["children"]["cfoMax"]["producers"][0].pop("range")),
        mut(lambda d: d.pop("unresolvedCandidateCount")),
        mut(lambda d: d.update(coverageCauses=[{"kind": "field_limit", "affects": ["produced", "consumed"]}])),
        mut(lambda d: d.pop("coverageCauses")),
        mut(lambda d: d.update(unresolvedCandidateCount=False)),
        mut(lambda d: d.update(unresolvedCandidateCount=0.0)),
        mut(lambda d: d.update(unresolvedCandidateCount=-1)),
        {**unbound_payload, "unresolvedCandidateCount": 0},
        {**unbound_payload, "unresolvedCandidateCount": 2},
        {**unsupported, "unresolvedCandidates": unbound_payload["unresolvedCandidates"]},
        mut(lambda d: d.pop("sources")),
        mut(lambda d: d.update(sources=[cfg_record])),
        mut(
            lambda d: d["fields"]["channel"]["children"]["cfoMax"]["readers"][0].update(
                range={"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 999}}
            )
        ),
        mut(lambda d: d.update(workspaceScope="wrong")),
        # independently verify the causes for incomplete results
        mut(lambda d: d.update(reason="Unexpected reason.")),
        mut(lambda d: d.update(failedFiles=["a.m"])),
        mut(lambda d: d.update(skippedFiles=["a.m"])),
        mut(lambda d: d["fields"]["channel"]["children"]["cfoMax"].update(status="partial")),
        # partial results require causes for affected dimensions
        {**unbound_payload, "coverageCauses": []},
        {**unbound_payload, "coverageCauses": [{"kind": "unresolved_candidates", "affects": ["producer"]}]},
        {**unbound_payload, "coverageCauses": [{"kind": "analysis_incomplete", "affects": ["produced"]}]},
        # unsupported selections require a reason and diagnostic lists
        {key: value for key, value in unsupported.items() if key != "reason"},
        {key: value for key, value in unsupported.items() if key != "skippedFiles"},
        {**unsupported, "reason": ""},
        {**unsupported, "truncatedByDepth": True},
        # never / false existence check forbids counts & sites
        mut(lambda d: d["fields"]["channel"]["children"]["cfoMax"].update(produced="never")),
        mut(lambda d: d["fields"]["channel"]["children"]["cfoMax"].update(consumed="never")),
        mut(lambda d: d["fields"]["channel"]["children"]["cfoMax"].update(hasExistenceCheck=False)),
        # omitting a read requires a full sample of three
        mut(lambda d: d["fields"]["channel"]["children"]["cfoMax"].update(omittedBySource=[omission])),
        mut(lambda d: d.update(maxDepth=1)),
        mut(lambda d: d.update(maxDepth=True)),
        # reject redundant wire values even when they agree with the tree
        mut(lambda d: d.update(fieldCount=2)),
        mut(lambda d: d["fields"]["channel"].update(name="channel")),
        mut(lambda d: d["fields"]["channel"]["children"]["cfoMax"].update(path="channel.cfoMax")),
        mut(lambda d: d["query"].update(segments=[""])),
        mut(lambda d: d["query"].update(uri=cfg_file.as_uri())),
    ]
    for invalid_id in (False, 0.0, "0", None, -1, 3):
        payload = copy.deepcopy(base_payload)
        payload["fields"]["channel"]["children"]["cfoMax"]["producers"][0]["contextId"] = invalid_id
        bad_payloads.append(payload)

    # validate omission rows against the complete sample before project filtering
    for invalid_rows in (
        None,
        [],
        [omission, omission],
        [{**omission, "sourceId": False}],
        [{**omission, "sourceId": 3}],
        [{**omission, "readers": True}],
        [{**omission, "readers": 0}],
        [{**omission, "readers": -1}],
        [{**omission, "extra": 1}],
    ):
        # keep every source referenced by a site independently of the omission rows
        invalid = copy.deepcopy(base_payload)
        invalid["fields"]["channel"]["children"]["cfoMax"].update(readers=value["readers"], omittedBySource=invalid_rows)
        bad_payloads.append(invalid)

    # all contexts are referenced, but first use must follow table order
    unordered = copy.deepcopy(base_payload)
    unordered_child = unordered["fields"]["channel"]["children"]["cfoMax"]
    unordered_child["readers"][0]["contextId"] = 2
    unordered_child["existenceChecks"][0]["contextId"] = 1
    bad_payloads.append(unordered)

    for bad in bad_payloads:
        mock_server.send_request.return_value = bad
        with pytest.raises(SolidLSPException, match="Invalid matlab/structShapeWithStatus response"):
            ls.request_struct_shape_with_status(target, site_mode="sampled")

    # 4. Trust-aware symlink/junction & containment drops with category-scoped downgrades
    monkeypatch.setattr(
        mls_mod,
        "is_symlink_or_junction",
        lambda p: str(p).endswith(("linked_prod.m", "linked_read.m")),
    )

    # 4a. Untrusted project: symlinked producer site inside child -> downgrades child, parent, produced_status, overall status ONLY (consumed stays complete)
    import dataclasses

    ls.config = dataclasses.replace(ls.config, is_project_trusted=False)

    # two writes share a context but count as two excluded locations
    r1 = {"start": {"line": 1, "character": 0}, "end": {"line": 1, "character": 10}}
    prod_symlink_payload = copy.deepcopy(base_payload)
    prod_symlink_payload["sources"].insert(1, _make_closed_source_record(linked_prod))
    for context in prod_symlink_payload["siteContexts"]:
        context["sourceId"] += 1
    producer_field = prod_symlink_payload["fields"]["channel"]["children"]["cfoMax"]
    producer_field["producers"].append({"contextId": 0, "range": r1})
    mock_server.send_request.return_value = prod_symlink_payload
    res_pdrop = ls.request_struct_shape_with_status(target, site_mode="sampled")
    assert res_pdrop.status == "partial"
    assert res_pdrop.produced_status == "partial"
    assert res_pdrop.consumed_status == "complete"
    assert res_pdrop.fields["channel"].status == "partial"
    assert res_pdrop.fields["channel"].children["cfoMax"].status == "partial"
    assert res_pdrop.fields["channel"].children["cfoMax"].producers == []
    assert len(res_pdrop.dropped_locations) == 2
    assert res_pdrop.coverage.filtered_occurrence_count == 2
    assert res_pdrop.fields["channel"].children["cfoMax"].readers[0].context.relative_path == "use.m"

    # 4b. Untrusted project: symlinked reader site inside child -> downgrades child, parent, consumed_status, overall status ONLY (produced stays complete)
    read_symlink_payload = mut(lambda d: d["siteContexts"][2].update(sourceId=2))
    read_symlink_payload["sources"].insert(1, _make_closed_source_record(linked_read))
    mock_server.send_request.return_value = read_symlink_payload
    res_rdrop = ls.request_struct_shape_with_status(target, site_mode="sampled")
    assert res_rdrop.status == "partial"
    assert res_rdrop.produced_status == "complete"
    assert res_rdrop.consumed_status == "partial"
    assert res_rdrop.fields["channel"].status == "partial"
    assert res_rdrop.fields["channel"].children["cfoMax"].status == "partial"
    assert res_rdrop.fields["channel"].children["cfoMax"].readers == []

    # 4c. Trusted project: internal symlinked producer site is ACCEPTED without drops
    ls.config = dataclasses.replace(ls.config, is_project_trusted=True)
    mock_server.send_request.return_value = prod_symlink_payload
    res_trusted = ls.request_struct_shape_with_status(target, site_mode="sampled")
    assert res_trusted.status == "complete"
    assert res_trusted.produced_status == "complete"
    assert res_trusted.consumed_status == "complete"
    producers = res_trusted.fields["channel"].children["cfoMax"].producers
    assert [site.range for site in producers] == [r0, r1]
    assert producers[0].context is producers[1].context
    assert producers[0].context.relative_path == "linked_prod.m"
    assert res_trusted.dropped_locations == []

    # verify every occurrence even when a previous one used the same context
    invalid_second_site = copy.deepcopy(prod_symlink_payload)
    second = invalid_second_site["fields"]["channel"]["children"]["cfoMax"]["producers"][1]
    second["range"]["end"]["character"] = 999
    mock_server.send_request.return_value = invalid_second_site
    with pytest.raises(SolidLSPException, match="invalid UTF-16 position"):
        ls.request_struct_shape_with_status(target, site_mode="sampled")

    # 4d. Trusted project STILL drops outside-repository locations
    outside_payload = copy.deepcopy(prod_symlink_payload)
    outside_payload["sources"][1] = _make_closed_source_record(outside_file)
    mock_server.send_request.return_value = outside_payload
    res_outside = ls.request_struct_shape_with_status(target, site_mode="sampled")
    assert res_outside.status == "partial"
    assert res_outside.produced_status == "partial"
    assert res_outside.consumed_status == "complete"

    # count a filtered unresolved reader separately from excluded read sites
    ls.config = dataclasses.replace(ls.config, is_project_trusted=False)
    cand_drop_payload = mut(
        lambda d: d.update(
            coverageCauses=[{"kind": "unresolved_candidates", "affects": ["consumed"]}],
            unresolvedCandidateCount=1,
            unresolvedCandidates=[
                {
                    "sourceId": 2,
                    "range": r0,
                    "expression": "secretIgnoredExpr.(dynKey)",
                    "category": "reader",
                    "kind": "dynamic_field_access",
                }
            ],
        )
    )
    cand_drop_payload["sources"].append(_make_closed_source_record(ignored_file))
    mock_server.send_request.return_value = cand_drop_payload
    res_cdrop = ls.request_struct_shape_with_status(target, site_mode="sampled")
    assert res_cdrop.status == "partial"
    assert res_cdrop.produced_status == "complete"
    assert res_cdrop.consumed_status == "partial"
    assert res_cdrop.unresolved_candidates == []
    assert res_cdrop.unresolved_candidate_count == 1
    assert res_cdrop.unresolved_candidates_filtered == 1
    assert res_cdrop.unresolved_candidates_omitted == 0
    assert len(res_cdrop.dropped_locations) == 1

    # 4f. Dropped query returns unsupported
    query_drop_payload = copy.deepcopy(base_payload)
    query_drop_payload["sources"].insert(0, _make_closed_source_record(linked_prod))
    for context in query_drop_payload["siteContexts"]:
        context["sourceId"] += 1
    mock_server.send_request.return_value = query_drop_payload
    res_qdrop = ls.request_struct_shape_with_status(target, site_mode="sampled")
    assert res_qdrop.status == "unsupported"
    assert res_qdrop.unresolved_candidate_count == 0
    assert res_qdrop.truncated_by_field_limit is False
    assert "Query location was filtered out" in (res_qdrop.coverage.unsupported_reason or "")
    assert len(res_qdrop.dropped_locations) == 1

    # preserve an independent workspace cause when the example is excluded
    for kind in ("workspace_discovery", "release_unavailable"):
        mock_server.send_request.return_value = {
            **cand_drop_payload,
            "coverageCauses": [
                *cand_drop_payload["coverageCauses"],
                {"kind": kind, "affects": ["produced", "consumed"]},
            ],
        }
        mixed_shape = ls.request_struct_shape_with_status(target, site_mode="sampled")
        assert mixed_shape.status == "partial"
        assert mixed_shape.unresolved_candidates == []
        assert mixed_shape.unresolved_candidates_filtered == 1
        assert mixed_shape.coverage.filtered_occurrence_count == 0
        assert {(cause.kind, cause.affects) for cause in mixed_shape.coverage.causes} == {
            ("unresolved_candidates", ("consumed",)),
            (kind, ("produced", "consumed")),
        }
        assert "secretIgnoredExpr" not in repr(mixed_shape)

    # compare the requested depth and selected source with the response
    # 6a. Empty complete struct with mismatched maxDepth=2 for requested max_depth=4 is rejected
    empty_wrong_depth = {
        "outcome": "analyzed",
        "workspaceScope": "closed_world_indexed_workspace",
        "sources": [cfg_record],
        "query": copy.deepcopy(base_payload["query"]),
        "maxDepth": 2,
        "truncatedByDepth": False,
        "unresolvedCandidateCount": 0,
        "coverageCauses": [],
        "siteContexts": [],
        "fields": {},
        "unresolvedCandidates": [],
        "failedFiles": [],
        "skippedFiles": [],
    }
    mock_server.send_request.return_value = empty_wrong_depth
    with pytest.raises(SolidLSPException, match="maxDepth"):
        ls.request_struct_shape_with_status(target, max_depth=4, site_mode="sampled")

    # a different workspace file cannot replace the query source
    mock_server.send_request.return_value = {**base_payload, "sources": [use_record, cfg_record]}
    with pytest.raises(SolidLSPException, match="does not match requested file"):
        ls.request_struct_shape_with_status(target, site_mode="sampled")

    # 7. MLS-to-Serena contract compatibility matrix: empty struct, depth rollup, 40 capped candidates, 1024/1025 fields, Object.prototype keys
    # 7a. Complete empty struct {}
    empty_ok = copy.deepcopy(empty_wrong_depth)
    empty_ok["maxDepth"] = 4
    mock_server.send_request.return_value = empty_ok
    res_empty = ls.request_struct_shape_with_status(target, max_depth=4, site_mode="sampled")
    assert res_empty.status == "complete"
    assert res_empty.field_count == 0
    assert res_empty.fields == {}

    # 7b. Complete depth-rollup node (`truncatedByDepth=True`, `consumed="required"`, `readers=[]`)
    rollup_ok = copy.deepcopy(empty_ok)
    rollup_ok["maxDepth"] = 1
    rollup_ok["truncatedByDepth"] = True
    rollup_ok["siteContexts"] = [{**make_context(0, "helper_write"), "viaHelper": "writeField"}]
    rollup_ok["fields"] = {
        "constructor": {
            "produced": "always",
            "consumed": "required",
            "hasExistenceCheck": True,
            "truncatedByDepth": True,
            "producers": [{"contextId": 0, "range": r0}],
        }
    }
    mock_server.send_request.return_value = rollup_ok
    res_rollup = ls.request_struct_shape_with_status(target, max_depth=1, site_mode="sampled")
    assert res_rollup.status == "complete"
    assert res_rollup.truncated_by_depth is True
    assert res_rollup.truncated_by_field_limit is False
    assert res_rollup.fields["constructor"].consumed == "required"
    assert res_rollup.fields["constructor"].reader_count == 0
    assert res_rollup.fields["constructor"].producers[0].context.via_helper == "writeField"

    # 7c. 40 mixed-category examples for 41 unresolved candidates (partial produced+consumed)
    capped_40 = copy.deepcopy(empty_ok)
    capped_40["coverageCauses"] = [{"kind": "unresolved_candidates", "affects": ["produced", "consumed"]}]
    capped_40["unresolvedCandidateCount"] = 41
    capped_40["sources"] = [cfg_record, _make_closed_source_record(candidate_file)]
    examples = [
        {
            "sourceId": 1,
            "range": {"start": {"line": i, "character": 0}, "end": {"line": i, "character": 5}},
            "expression": f"s.(k{i})",
            "category": "producer" if i % 2 == 0 else "reader",
            "kind": "dynamic_field_access",
        }
        for i in range(40)
    ]
    capped_40["unresolvedCandidates"] = examples
    mock_server.send_request.return_value = capped_40
    res_40 = ls.request_struct_shape_with_status(target, site_mode="sampled")
    assert res_40.status == "partial"
    assert len(res_40.unresolved_candidates) == 40
    assert res_40.unresolved_candidate_count == 41
    assert res_40.unresolved_candidates_omitted == 1
    assert res_40.unresolved_candidates_filtered == 0

    # keep server omissions separate from excluded examples
    mixed = {
        **capped_40,
        "unresolvedCandidates": [*examples[1:], cand_drop_payload["unresolvedCandidates"][0]],
        "sources": [cfg_record, _make_closed_source_record(candidate_file), _make_closed_source_record(ignored_file)],
    }
    mock_server.send_request.return_value = mixed
    filtered = ls.request_struct_shape_with_status(target, site_mode="sampled")
    assert filtered.unresolved_candidate_count == 41
    assert filtered.unresolved_candidates_omitted == 1
    assert filtered.unresolved_candidates_filtered == 1
    assert len(filtered.unresolved_candidates) == 39

    mock_server.send_request.return_value = {**mixed, "unresolvedCandidateCount": 39}
    with pytest.raises(SolidLSPException, match="unresolvedCandidateCount"):
        ls.request_struct_shape_with_status(target, site_mode="sampled")

    # require revision evidence even for files that occur only in unresolved candidates
    mock_server.send_request.return_value = {**capped_40, "sources": [cfg_record]}
    with pytest.raises(SolidLSPException, match="Invalid matlab/structShapeWithStatus response"):
        ls.request_struct_shape_with_status(target, site_mode="sampled")

    # 7d. field-limit truncation requires a partial tree of 1024 nodes
    fields_1024: dict[str, dict[str, Any]] = {f"f{i}": {"produced": "always"} for i in range(1024)}
    payload_1024 = copy.deepcopy(empty_ok)
    payload_1024["coverageCauses"] = [{"kind": "field_limit", "affects": ["produced", "consumed"]}]
    payload_1024["fields"] = fields_1024
    mock_server.send_request.return_value = payload_1024
    res_1024 = ls.request_struct_shape_with_status(target, site_mode="sampled")
    assert res_1024.status == "partial"
    assert res_1024.field_count == 1024
    assert res_1024.truncated_by_field_limit is True
    assert res_1024.coverage.causes == (FieldCoverageCause(kind="field_limit", affects=("produced", "consumed")),)

    # an exact fit is complete, even when the tree contains the maximum number of fields
    mock_server.send_request.return_value = {**empty_ok, "fields": fields_1024}
    exact_fit = ls.request_struct_shape_with_status(target, site_mode="sampled")
    assert exact_fit.status == exact_fit.produced_status == exact_fit.consumed_status == "complete"
    assert exact_fit.field_count == 1024
    assert exact_fit.truncated_by_field_limit is False

    # count descendants against the same limit as root fields
    overflow = copy.deepcopy(fields_1024)
    overflow["f0"]["children"] = {"nested": fields_1024["f1"]}
    mock_server.send_request.return_value = {**empty_ok, "fields": overflow}
    with pytest.raises(SolidLSPException, match="Invalid matlab/structShapeWithStatus response"):
        ls.request_struct_shape_with_status(target, site_mode="sampled")

    # a nested reader in a changed file makes the whole shape stale
    from solidlsp.ls_exceptions import StaleSymbolSourceError

    use_file.write_bytes(b"x = cfg.other;\n")
    mock_server.send_request.return_value = base_payload
    with pytest.raises(StaleSymbolSourceError):
        ls.request_struct_shape_with_status(target, site_mode="sampled")


def test_matlab_bound_inputs_follow_workspace_folders(tmp_path: pathlib.Path) -> None:
    """Select targets only inside configured folders, both at capture and at dispatch."""
    ls, server, root = _setup_definition_with_status_server(tmp_path)
    navigation = ls.get_authoritative_navigation()
    main = root / "main.m"
    main.write_bytes(b"cfg.x = 1;\n")
    for folder in ("src", "shared"):
        (root / folder).mkdir()
        (root / folder / "ok.m").write_bytes(b"cfg.x = 1;\n")

    # the default workspace includes files directly under the repository root
    target = _field_position(ls, "main.m")
    assert target.source.uri == main.as_uri()

    # narrowing the workspace also invalidates a previous selection
    ls._abs_workspace_folders_all = [str((root / name).resolve()) for name in ("src", "shared")]
    for folder in ("src", "shared"):
        snapshot, _ = navigation.capture_source_view(f"{folder}/ok.m")
        assert snapshot.uri == (root / folder / "ok.m").as_uri()
    with pytest.raises(ValueError, match="outside.*workspace"):
        ls.request_struct_shape_with_status(target, site_mode="sampled")
    server.send_request.assert_not_called()

    # an excluded file must be rejected before decoding its bytes
    main.write_bytes(b"\xff")
    with pytest.raises(ValueError, match="outside.*workspace"):
        navigation.bind_name_target("main.m", "main")


def test_field_analysis_respects_project_policy_before_sending(
    tmp_path: pathlib.Path,
) -> None:
    """Admit only source revisions allowed by the project policy."""
    import dataclasses
    import subprocess
    import sys

    import pathspec

    from solidlsp.ls_exceptions import StaleSymbolSourceError

    ls, mock_server, _ = _start_mock_matlab_server(
        tmp_path,
        _valid_protocol_capabilities(textDocumentSync=1),
        ignored_paths=["ignored/**"],
    )
    ls.config = dataclasses.replace(ls.config, is_project_trusted=False)
    ls.ls_id = LanguageServerId.MATLAB
    ls.language_id = "matlab"
    ls._ignore_spec = pathspec.PathSpec.from_lines(pathspec.patterns.GitWildMatchPattern, ls.config.ignored_paths)
    ls.open_file_buffers = {}
    ls._encoding = "utf-8"
    ls._abs_workspace_folders_additional = []
    repo_root = pathlib.Path(ls.repository_root_path)

    real_dir = repo_root / "real_dir"
    real_dir.mkdir(exist_ok=True)
    real_file = real_dir / "ok.m"
    real_file.write_text("function s = ok()\ns = struct('a', 1);\nend\n", encoding="utf-8")

    ignored_dir = repo_root / "ignored"
    ignored_dir.mkdir(exist_ok=True)
    ignored_file = ignored_dir / "secret.m"
    ignored_file.write_text("function s = secret()\ns = struct('pw', 1);\nend\n", encoding="utf-8")

    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir(exist_ok=True)
    outside_file = outside_dir / "ext.m"
    outside_file.write_text("function s = ext()\ns = struct('ext', 1);\nend\n", encoding="utf-8")

    # Create a real internal symlink or Windows directory junction pointing inside the repo
    src_dir = repo_root / "src"
    src_dir.mkdir()
    link_dir = src_dir / "linked_dir"
    created_link = False
    try:
        if sys.platform == "win32":
            proc = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link_dir), str(real_dir)],
                capture_output=True,
                text=True,
                check=False,
            )
            created_link = proc.returncode == 0 and link_dir.exists()
        else:
            os.symlink(str(real_dir), str(link_dir), target_is_directory=True)
            created_link = link_dir.exists()
    except OSError:
        created_link = False

    rejected_inputs = [
        "ignored/secret.m",
        "../outside_dir/ext.m",
        "real_dir/../ignored/secret.m",
        str(outside_file),
        "nonexistent.m",
    ]
    if created_link:
        rejected_inputs.append("src/linked_dir/ok.m")

    mock_server.notify.did_open_text_document.reset_mock()
    mock_server.send_request.reset_mock()

    for rel in rejected_inputs:
        with pytest.raises(StaleSymbolSourceError if rel == "nonexistent.m" else ValueError):
            _field_position(ls, rel)
    mock_server.notify.did_open_text_document.assert_not_called()
    mock_server.send_request.assert_not_called()

    ls.config = dataclasses.replace(ls.config, is_project_trusted=True)
    for still_rejected in ("ignored/secret.m", "../outside_dir/ext.m", "real_dir/../real_dir/ok.m"):
        with pytest.raises(ValueError):
            _field_position(ls, still_rejected)
    mock_server.notify.did_open_text_document.assert_not_called()
    mock_server.send_request.assert_not_called()

    if created_link:
        r0 = {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 5}}
        mock_server.send_request.return_value = {
            "outcome": "analyzed",
            "workspaceScope": "closed_world_indexed_workspace",
            "sources": [_make_closed_source_record(link_dir / "ok.m")],
            "query": {
                "sourceId": 0,
                "range": r0,
                "rootVariable": "s",
                "segments": [],
                "enclosingScope": "ok",
                "origins": [],
            },
            "maxDepth": 4,
            "truncatedByDepth": False,
            "unresolvedCandidateCount": 0,
            "coverageCauses": [],
            "siteContexts": [],
            "fields": {},
            "unresolvedCandidates": [],
            "failedFiles": [],
            "skippedFiles": [],
        }
        res_allowed = ls.request_struct_shape_with_status(_field_position(ls, "src/linked_dir/ok.m"), site_mode="sampled")
        assert res_allowed.status == "complete"
        mock_server.notify.did_open_text_document.assert_not_called()
        assert mock_server.send_request.call_count == 1

        # a trusted link can stay inside the repository but leave the selected workspace
        ls._abs_workspace_folders_all = [str(src_dir.resolve())]
        with pytest.raises(ValueError, match="outside.*workspace"):
            _field_position(ls, "src/linked_dir/ok.m")


def test_runtime_matlab_server_bundle_protocol_handshake_and_teardown(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Drive the actual built MATLAB language server bundle over stdio without booting MATLAB."""
    import hashlib

    from solidlsp.ls_process import StdioLanguageServer
    from solidlsp.lsp_protocol_handler.lsp_types import LSPErrorCodes
    from solidlsp.lsp_protocol_handler.server import ProcessLaunchInfo

    script_env = os.environ.get("SERENA_TEST_MATLAB_SERVER_SCRIPT")
    if script_env is None:
        pytest.skip("SERENA_TEST_MATLAB_SERVER_SCRIPT is not set")
    assert script_env.strip() and os.path.isfile(script_env), f"SERENA_TEST_MATLAB_SERVER_SCRIPT does not exist: {script_env!r}"

    node_path = shutil.which("node")
    if node_path is None:
        pytest.skip("Node.js is not installed or not in PATH")

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    sample_file = repo_root / "demo.m"
    sample_file.write_text("function demo()\nend\n", encoding="utf-8")

    source = {
        "uri": sample_file.as_uri(),
        "lifecycleState": "closed",
        "rawByteSha256": hashlib.sha256(sample_file.read_bytes()).hexdigest(),
    }
    position = {"line": 0, "character": 9}
    selector = {"kind": "namePath", "segments": [{"name": "demo"}], "matchMode": "exact"}
    bound_position = {"kind": "position", "source": source, "position": position}
    bound_name = {"kind": "name", "source": source, "selector": selector}
    unbound_name = {"kind": "name", "uri": sample_file.as_uri(), "selector": selector}
    unbound: dict[str, Any] = {"textDocument": {"uri": sample_file.as_uri()}, "position": position}
    reference_options = {"includeDeclaration": False, "includeImports": False}
    accepted: dict[str, dict[str, Any]] = {
        "matlab/definitionWithStatus": {"target": bound_position},
        "matlab/fieldPathUsagesWithStatus": {"target": bound_position},
        "matlab/structShapeWithStatus": {"target": bound_position, "maxDepth": 4, "siteMode": "counts"},
        "matlab/resolveImplementations": {"target": bound_name},
        "matlab/resolveOutgoingCalls": {"target": bound_name},
        "matlab/referencesWithStatus": {"target": bound_name, **reference_options},
    }
    invalid: tuple[tuple[str, dict[str, Any]], ...] = (
        (
            "matlab/querySymbols",
            {
                "scope": {"kind": "file", "uri": sample_file.as_uri()},
                "selector": {**selector, "segments": [{"name": "demo", "overloadIndx": 1}]},
                "view": "physical",
                "depth": 0,
            },
        ),
        ("matlab/definitionWithStatus", unbound),
        ("matlab/fieldPathUsagesWithStatus", unbound),
        ("matlab/structShapeWithStatus", {**unbound, "maxDepth": 4, "siteMode": "sampled"}),
        ("matlab/structShapeWithStatus", {"target": bound_position, "siteMode": "sampled"}),
        ("matlab/structShapeWithStatus", {"target": bound_position, "maxDepth": 4}),
        ("matlab/structShapeWithStatus", {"target": bound_position, "maxDepth": 4, "siteMode": True}),
        ("matlab/structShapeWithStatus", {"target": bound_position, "maxDepth": 4, "siteMode": "all"}),
        ("matlab/resolveImplementations", unbound),
        ("matlab/resolveImplementations", {"target": unbound_name}),
        ("matlab/resolveOutgoingCalls", unbound),
        ("matlab/resolveOutgoingCalls", {"target": unbound_name}),
        ("matlab/referencesWithStatus", {"target": unbound_name, **reference_options}),
        ("matlab/planMutation", {"operation": "safeDelete", **unbound}),
        ("matlab/planMutation", {"operation": "safeDelete", "target": unbound_name}),
    )

    def spawn_bundle() -> StdioLanguageServer:
        srv = StdioLanguageServer(
            ProcessLaunchInfo(cmd=[node_path, script_env, "--stdio", "--matlabConnectionTiming", "never"], cwd=str(repo_root)),
            LanguageServerId.MATLAB,
            lambda _line: logging.INFO,
            request_timeout=15.0,
        )
        srv.start()
        return srv

    base_init = {
        "processId": os.getpid(),
        "rootUri": repo_root.as_uri(),
        "rootPath": str(repo_root),
        "capabilities": {},
        "workspaceFolders": [{"uri": repo_root.as_uri(), "name": repo_root.name}],
    }

    # 1. Maintained client sending Serena's real capabilities negotiates the current protocol and routes custom RPCs
    serena_client_caps = object.__new__(MatlabLanguageServer)._create_base_initialize_params()["capabilities"]
    srv_ok = spawn_bundle()
    try:
        init_res = srv_ok.send.initialize(
            {
                **base_init,
                "capabilities": serena_client_caps,
            }
        )
        session = MatlabLanguageServer._MatlabAnalysisProtocolSession.from_initialize_response(init_res, index_workspace=True)
        assert session.version == MATLAB_ANALYSIS_PROTOCOL_VERSION
        assert session.reference_format == "rows"
        assert init_res["capabilities"]["experimental"] == serena_client_caps["experimental"]

        query_res = srv_ok.send_request(
            "matlab/querySymbols",
            {
                "scope": {"kind": "workspace"},
                "selector": {"kind": "all"},
                "view": "logical",
                "depth": 0,
            },
        )
        assert query_res == {
            "outcome": "unsupported",
            "code": "matlab_unavailable",
            "scopeKind": "workspace",
            "view": "logical",
        }

        # reject invalid inputs before MATLAB acquisition
        for method, payload in invalid:
            with pytest.raises(SolidLSPException) as rejected:
                srv_ok.send_request(method, payload)
            assert isinstance(rejected.value.cause, LSPError)
            assert rejected.value.cause.code == ErrorCodes.InvalidParams, method

        # valid inputs reach the MATLAB connection check
        for method, payload in accepted.items():
            with pytest.raises(SolidLSPException) as unavailable:
                srv_ok.send_request(method, payload)
            assert isinstance(unavailable.value.cause, LSPError)
            assert unavailable.value.cause.code == LSPErrorCodes.RequestFailed, method

        for method in (
            "matlab/implementationsWithStatus",
            "matlab/outgoingCallsWithStatus",
            "matlab/safeDelete",
            "matlab/renameWithStatus",
        ):
            with pytest.raises(SolidLSPException) as removed:
                srv_ok.send_request(method, unbound)
            assert isinstance(removed.value.cause, LSPError)
            assert removed.value.cause.code == ErrorCodes.MethodNotFound
    finally:
        srv_ok.stop()

    # 2. Other protocol versions are rejected with InvalidParams
    for rejected_version in (*range(1, MATLAB_ANALYSIS_PROTOCOL_VERSION), MATLAB_ANALYSIS_PROTOCOL_VERSION + 1):
        srv_bad = spawn_bundle()
        try:
            with pytest.raises(SolidLSPException) as exc_info:
                srv_bad.send.initialize(
                    {
                        **base_init,
                        "capabilities": {"experimental": {"matlabAnalysisProtocol": {"version": rejected_version}}},
                    }
                )
            assert isinstance(exc_info.value.cause, LSPError)
            assert exc_info.value.cause.code == ErrorCodes.InvalidParams
        finally:
            srv_bad.stop()

    # 3. Standard editor client initializes without experimental protocol and gets InvalidRequest on custom RPCs
    srv_editor = spawn_bundle()
    try:
        editor_init = srv_editor.send.initialize(base_init)
        assert "experimental" not in editor_init["capabilities"]

        with pytest.raises(SolidLSPException) as q_exc:
            srv_editor.send_request(
                "matlab/querySymbols",
                {"scope": {"kind": "workspace"}, "selector": {"kind": "all"}, "view": "logical", "depth": 0},
            )
        assert isinstance(q_exc.value.cause, LSPError)
        assert q_exc.value.cause.code == ErrorCodes.InvalidRequest

        editor_requests: dict[str, dict[str, Any]] = {**accepted, "matlab/planMutation": {"operation": "safeDelete", "target": bound_name}}
        for method, payload in editor_requests.items():
            with pytest.raises(SolidLSPException) as denied:
                srv_editor.send_request(method, payload)
            assert isinstance(denied.value.cause, LSPError)
            assert denied.value.cause.code == ErrorCodes.InvalidRequest, method
    finally:
        srv_editor.stop()

    # 4. Real MatlabLanguageServer.start() failing protocol handshake (v6 mismatch) tears down the spawned Node.js process
    fake_matlab_dir = tmp_path / "fake_matlab"
    fake_matlab_dir.mkdir()
    ls = MatlabLanguageServer(
        LanguageServerConfig(ls_id=LanguageServerId.MATLAB),
        str(repo_root),
        SolidLSPSettings(
            ls_specific_settings={
                LanguageServerId.MATLAB: {
                    "server_script": script_env,
                    "matlab_path": str(fake_matlab_dir),
                }
            }
        ),
    )
    monkeypatch.setattr(
        MatlabLanguageServer._MatlabAnalysisProtocolSession,
        "client_experimental_capabilities",
        classmethod(lambda cls: {cls.PROTOCOL_KEY: {"version": 6}}),
    )
    with pytest.raises(SolidLSPException):
        ls.start()

    assert ls.server_started is False
    assert ls._protocol_session is None
    assert not ls.server_ready.is_set()
    assert not ls.server.is_running()


def test_runtime_matlab_real_catalog_producer_through_python_adapter(tmp_path: pathlib.Path) -> None:
    """Bidirectional cross-repository contract test routing Serena's actual serialized
    ``matlab/querySymbols`` requests into the real TypeScript ``WorkspaceSymbolProvider`` and
    ``MatlabSymbolCatalog`` via the server-owned harness, consuming real non-empty JSON
    responses through Serena's adapter, materializer, and public code editor.
    """
    import base64
    import hashlib
    import json
    import subprocess
    from unittest.mock import MagicMock

    from serena.code_editor import LanguageServerCodeEditor
    from serena.config.serena_config import LineEnding
    from serena.symbol import LanguageServerSymbolRetriever
    from solidlsp import ls_types
    from solidlsp.ls import (
        LSPFileBuffer,
        SymbolQuery,
        SymbolQueryAllSelector,
    )
    from solidlsp.ls_exceptions import StaleSymbolSourceError
    from solidlsp.symbol_source import DiskSourceEvidence, OpenSourceEvidence, SymbolSourceSnapshot

    script_env = os.environ.get("SERENA_TEST_MATLAB_SERVER_SCRIPT")
    if script_env is None:
        pytest.skip("SERENA_TEST_MATLAB_SERVER_SCRIPT is not set")
    assert script_env.strip() and os.path.isfile(script_env), f"SERENA_TEST_MATLAB_SERVER_SCRIPT does not exist: {script_env!r}"

    server_repo = pathlib.Path(script_env).resolve().parent.parent
    harness_script = server_repo / "tests" / "helpers" / "querySymbolsHarness.ts"
    if not harness_script.is_file():
        pytest.skip(f"Paired MATLAB-language-server harness not found at {harness_script}")

    node_path = shutil.which("node")
    assert node_path is not None, "Node.js must be installed on PATH when running paired MATLAB-language-server contract tests"
    tsx_cli = server_repo / "node_modules" / "tsx" / "dist" / "cli.mjs"
    assert tsx_cli.is_file(), f"Paired MATLAB-language-server tsx CLI missing at {tsx_cli}"

    repo_root = tmp_path / "repo"
    widget_dir = repo_root / "src" / "+pkg" / "@Widget"
    private_dir = widget_dir / "private"
    widget2_dir = repo_root / "src" / "+pkg" / "@Widget2"
    compile_dir = repo_root / "src" / "+aa" / "+scenario"
    ignored_dir = repo_root / "src" / "ignored"
    for d in (widget_dir, private_dir, widget2_dir, compile_dir, ignored_dir):
        d.mkdir(parents=True, exist_ok=True)

    # Write real .m files on disk matching synthetic CodeInfo ranges exactly
    widget_src = (
        "classdef Widget\n"
        "    properties\n"
        "        Prop\n"
        "    end\n"
        "    methods\n"
        "        function v = get.Prop(obj)\n"
        "            v = obj.Prop;\n"
        "        end\n"
        "        function y = inlineOp(obj, x)\n"
        "            y = obj.Prop + x;\n"
        "        end\n"
        "        out = helper(obj)\n"
        "    end\n"
        "end\n"
    )
    widget_file = widget_dir / "Widget.m"
    widget_bytes = widget_src.encode("utf-8")
    widget_file.write_bytes(widget_bytes)

    helper_src = "function out = helper(obj)\n    out = obj.Prop + 1;\nend\n"
    helper_file = widget_dir / "helper.m"
    helper_bytes = helper_src.encode("utf-8")
    helper_file.write_bytes(helper_bytes)

    unproto_src = "function out = unprototyped(obj)\n    out = obj.Prop;\nend\n"
    unproto_file = widget_dir / "unprototyped.m"
    unproto_bytes = unproto_src.encode("utf-8")
    unproto_file.write_bytes(unproto_bytes)

    excluded_src = "function out = excluded(obj)\n    out = obj.Prop;\nend\n"
    excluded_file = widget_dir / "excluded.m"
    excluded_bytes = excluded_src.encode("utf-8")
    excluded_file.write_bytes(excluded_bytes)

    private_src = "function out = privateHelper(obj)\n    out = obj.Prop;\nend\n"
    private_file = private_dir / "privateHelper.m"
    private_bytes = private_src.encode("utf-8")
    private_file.write_bytes(private_bytes)

    widget2_src = "classdef Widget2\nend\n"
    widget2_file = widget2_dir / "Widget2.m"
    widget2_bytes = widget2_src.encode("utf-8")
    widget2_file.write_bytes(widget2_bytes)

    compile_src = (
        "function out = compile(x)\n"
        "    out = mid(x) + buildResult(x);\n"
        "    function m = mid(a)\n"
        "        m = inner(a);\n"
        "        function v = inner(b)\n"
        "            v = b + 1;\n"
        "        end\n"
        "    end\n"
        "end\n"
        "function r = buildResult(val)\n"
        "    r = val;\n"
        "end\n"
    )
    compile_file = compile_dir / "compile.m"
    compile_bytes = compile_src.encode("utf-8")
    compile_file.write_bytes(compile_bytes)

    overload_src = "function dup()\n    x = 1;\nend\n%% dup\ny = 2;\n"
    overload_file = repo_root / "src" / "overloads.m"
    overload_bytes = overload_src.encode("utf-8")
    overload_file.write_bytes(overload_bytes)

    ignored_src = "function skip()\n    x = 0;\nend\n"
    ignored_file = ignored_dir / "skip.m"
    ignored_bytes = ignored_src.encode("utf-8")
    ignored_file.write_bytes(ignored_bytes)

    # UTF-8 BOM + CRLF + non-BMP emoji before the range endpoint on the same line (UTF-16 col != codepoint col)
    utf16_line0 = "function rocket()"
    utf16_line1 = "    % \U0001f680 rocket"
    utf16_line2 = "    % \U0001f680 end"
    utf16_end_utf16_col = len(utf16_line2.encode("utf-16-le")) // 2
    utf16_raw_bytes = b"\xef\xbb\xbf" + f"{utf16_line0}\r\n{utf16_line1}\r\n{utf16_line2}\r\n".encode()
    utf16_file = repo_root / "..data" / "rocket.m"
    utf16_file.parent.mkdir()
    utf16_file.write_bytes(utf16_raw_bytes)

    open_src = "function liveBuf()\n    v = 42;\nend\n"
    open_file = repo_root / "src" / "liveBuf.m"
    open_file.write_text("function liveBuf()\n    v = 0;\nend\n", encoding="utf-8")

    def raw_fn(
        name: str,
        name_range: list[int],
        fn_range: list[int],
        *,
        is_public: bool = True,
        is_prototype: bool = False,
        nested_scopes: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        return {
            "declarationNameId": {"name": name, "range": name_range},
            "range": fn_range,
            "isPublic": is_public,
            "isPrototype": is_prototype,
            "isConstructor": False,
            "isStaticMethod": False,
            "variableDefinitions": [],
            "variableReferences": [],
            "functionOrUnboundReferences": [],
            "globals": [],
            "nestedScopes": nested_scopes or [],
            "inputArgs": [],
            "outputArgs": [],
            "argumentsBlocks": [],
        }

    def raw_code_info(
        *,
        package: str = "",
        has_class_info: bool = False,
        class_def_folder: str | None = None,
        sections: list[dict[str, Any]] | None = None,
        class_scope: dict[str, Any] | None = None,
        function_scopes: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        global_scope: dict[str, Any] = {
            "variableDefinitions": [],
            "variableReferences": [],
            "functionOrUnboundReferences": [],
            "globals": [],
            "functionScopes": function_scopes or [],
        }
        if class_scope is not None:
            global_scope["classScope"] = class_scope
        ci: dict[str, Any] = {
            "package": package,
            "sections": sections or [],
            "classReferences": [],
            "conditionalBlocks": [],
            "hasClassInfo": has_class_info,
            "globalScope": global_scope,
        }
        if class_def_folder is not None:
            ci["classDefFolder"] = class_def_folder
        return ci

    fixture_files: list[dict[str, Any]] = [
        {
            "uri": widget_file.as_uri(),
            "normalizedSourceText": widget_src,
            "rawByteSha256": hashlib.sha256(widget_bytes).hexdigest(),
            "codeInfo": raw_code_info(
                package="pkg",
                has_class_info=True,
                class_def_folder=widget_dir.as_uri(),
                class_scope={
                    "declarationNameId": {"name": "Widget", "range": [0, 9, 0, 15]},
                    "range": [0, 0, 13, 3],
                    "isPublic": True,
                    "baseClasses": [],
                    "propertiesBlocks": [{"name": "properties", "range": [1, 4, 3, 7]}],
                    "enumerationsBlocks": [],
                    "methodsBlocks": [{"name": "methods", "range": [4, 4, 12, 7]}],
                    "eventsBlocks": [],
                    "properties": [{"name": "Prop", "range": [2, 8, 2, 12], "isPublic": True}],
                    "enumerations": [],
                    "nestedScopes": [
                        raw_fn("get.Prop", [5, 21, 5, 29], [5, 8, 7, 11]),
                        raw_fn("inlineOp", [8, 21, 8, 29], [8, 8, 10, 11]),
                        raw_fn("helper", [11, 14, 11, 20], [11, 8, 11, 25], is_prototype=True),
                    ],
                },
            ),
        },
        {
            "uri": helper_file.as_uri(),
            "normalizedSourceText": helper_src,
            "rawByteSha256": hashlib.sha256(helper_bytes).hexdigest(),
            "codeInfo": raw_code_info(
                package="pkg",
                has_class_info=True,
                class_def_folder=widget_dir.as_uri(),
                function_scopes=[raw_fn("helper", [0, 15, 0, 21], [0, 0, 2, 3])],
            ),
        },
        {
            "uri": unproto_file.as_uri(),
            "normalizedSourceText": unproto_src,
            "rawByteSha256": hashlib.sha256(unproto_bytes).hexdigest(),
            "codeInfo": raw_code_info(
                package="pkg",
                has_class_info=True,
                class_def_folder=widget_dir.as_uri(),
                function_scopes=[raw_fn("unprototyped", [0, 15, 0, 27], [0, 0, 2, 3])],
            ),
        },
        {
            "uri": compile_file.as_uri(),
            "normalizedSourceText": compile_src,
            "rawByteSha256": hashlib.sha256(compile_bytes).hexdigest(),
            "codeInfo": raw_code_info(
                package="aa.scenario",
                function_scopes=[
                    raw_fn(
                        "compile",
                        [0, 15, 0, 22],
                        [0, 0, 8, 3],
                        nested_scopes=[
                            raw_fn(
                                "mid",
                                [2, 17, 2, 20],
                                [2, 4, 7, 7],
                                is_public=False,
                                nested_scopes=[
                                    raw_fn("inner", [4, 21, 4, 26], [4, 8, 6, 11], is_public=False),
                                ],
                            ),
                        ],
                    ),
                    raw_fn("buildResult", [9, 13, 9, 24], [9, 0, 11, 3], is_public=False),
                ],
            ),
        },
        {
            "uri": overload_file.as_uri(),
            "normalizedSourceText": overload_src,
            "rawByteSha256": hashlib.sha256(overload_bytes).hexdigest(),
            "codeInfo": raw_code_info(
                sections=[{"name": "dup", "range": [3, 0, 4, 6], "isExplicit": True}],
                function_scopes=[raw_fn("dup", [0, 9, 0, 12], [0, 0, 2, 3])],
            ),
        },
        {
            "uri": ignored_file.as_uri(),
            "normalizedSourceText": ignored_src,
            "rawByteSha256": hashlib.sha256(ignored_bytes).hexdigest(),
            "codeInfo": raw_code_info(
                function_scopes=[raw_fn("skip", [0, 9, 0, 13], [0, 0, 2, 3])],
            ),
        },
        {
            "uri": utf16_file.as_uri(),
            "normalizedSourceText": f"{utf16_line0}\n{utf16_line1}\n{utf16_line2}\n",
            "rawByteSha256": hashlib.sha256(utf16_raw_bytes).hexdigest(),
            "codeInfo": raw_code_info(
                function_scopes=[raw_fn("rocket", [0, 9, 0, 15], [0, 0, 2, utf16_end_utf16_col])],
            ),
        },
        {
            "uri": open_file.as_uri(),
            "normalizedSourceText": open_src,
            "textUtf8Sha256": hashlib.sha256(open_src.encode("utf-8")).hexdigest(),
            "openDocument": {"version": 4, "text": open_src},
            "codeInfo": raw_code_info(
                function_scopes=[raw_fn("liveBuf", [0, 9, 0, 16], [0, 0, 2, 3])],
            ),
        },
    ]

    proc = subprocess.Popen(
        [node_path, str(tsx_cli), str(harness_script)],
        cwd=str(server_repo),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

    def send_harness_cmd(cmd: dict[str, Any]) -> dict[str, Any]:
        proc.stdin.write(json.dumps(cmd) + "\n")  # type: ignore[union-attr]
        proc.stdin.flush()  # type: ignore[union-attr]
        result_box: list[str] = []

        def _read_line() -> None:
            result_box.append(proc.stdout.readline())  # type: ignore[union-attr]

        reader = threading.Thread(target=_read_line, daemon=True)
        reader.start()
        reader.join(timeout=30.0)
        assert not reader.is_alive(), "Timed out waiting for querySymbolsHarness.ts response"
        raw_line = result_box[0]
        assert raw_line, f"querySymbolsHarness.ts exited unexpectedly; stderr={proc.stderr.read()}"  # type: ignore[union-attr]
        parsed = json.loads(raw_line)
        assert parsed.get("ok") is True, f"Harness returned error: {parsed}"
        return parsed

    try:
        send_harness_cmd(
            {
                "op": "init",
                "workspaceFolderUris": [repo_root.as_uri()],
                "indexWorkspace": True,
                "files": fixture_files,
            }
        )

        # Wire real MatlabLanguageServer forwarding its actual serialized wire_params to the TS provider
        ls = MatlabLanguageServer.__new__(MatlabLanguageServer)
        ls.repository_root_path = str(repo_root)
        ls.server_started = True
        ls.open_file_buffers = {}
        ls._file_buffers_lock = threading.Lock()
        ls._encoding = "utf-8"
        ls.language_id = "matlab"
        ls.config = LanguageServerConfig(ls_id=LanguageServerId.MATLAB, ignored_paths=[], is_project_trusted=False)
        ls._abs_workspace_folders_indexed = [str(repo_root)]
        ls._abs_workspace_folders_additional = []
        ls._abs_workspace_folders_all = [str(repo_root)]
        ls._protocol_session = MatlabLanguageServer._MatlabAnalysisProtocolSession(
            version=MATLAB_ANALYSIS_PROTOCOL_VERSION,
            index_workspace=True,
        )
        ls.is_ignored_path = lambda rel, **kwargs: "ignored" in rel.replace("\\", "/").split("/")

        live_fb = LSPFileBuffer(
            abs_path=open_file,
            uri=open_file.as_uri(),
            encoding="utf-8",
            version=4,
            language_id="matlab",
            ref_count=1,
            language_server=ls,
            open_in_ls=False,
        )
        live_fb.contents = open_src
        ls.open_file_buffers[open_file.as_uri()] = live_fb

        bridge_server = MagicMock()

        def forward_request(method: str, params: dict[str, Any]) -> Any:
            assert method == "matlab/querySymbols"
            return send_harness_cmd({"op": "query", "params": params})["result"]

        bridge_server.send_request.side_effect = forward_request
        ls.server = bridge_server
        # Match the open version and buffer text supplied to the TypeScript catalog.
        live_fb.ensure_open_in_ls()

        # 1. Physical prototype (Widget.m) vs logical implementation (helper.m)
        phys_helper_res = ls.request_symbol_query(
            SymbolQuery(
                scope_kind="file",
                scope_relative_path="src/+pkg/@Widget/Widget.m",
                selector=ls.parse_symbol_query_selector("/Widget/helper"),
                view="physical",
                depth=0,
            )
        )
        assert phys_helper_res.coverage.status == "complete"
        phys_helper_mat = ls.materialize_symbol_query_result(phys_helper_res, include_body=True)
        assert len(phys_helper_mat) == 1
        assert phys_helper_mat[0]["location"]["relativePath"].replace("\\", "/") == "src/+pkg/@Widget/Widget.m"
        assert "out = helper(obj)" in phys_helper_mat[0]["body"].get_text()

        log_helper_res = ls.request_symbol_query(
            SymbolQuery(
                scope_kind="workspace",
                selector=ls.parse_symbol_query_selector("/pkg.Widget.helper"),
                view="logical",
                depth=0,
            )
        )
        assert log_helper_res.coverage.status == "complete"
        assert [f.snapshot.relative_path.replace("\\", "/") for f in log_helper_res.files] == ["src/+pkg/@Widget/helper.m"]
        log_helper_mat = ls.materialize_symbol_query_result(log_helper_res, include_body=True)
        assert len(log_helper_mat) == 1
        assert log_helper_mat[0]["location"]["relativePath"].replace("\\", "/") == "src/+pkg/@Widget/helper.m"
        assert "out = obj.Prop + 1;" in log_helper_mat[0]["body"].get_text()

        # 2. Logical @Widget overview groups symbols by owning file and keeps cross-file members un-reparented
        overview_query = SymbolQuery(
            scope_kind="file",
            scope_relative_path="src/+pkg/@Widget/Widget.m",
            selector=SymbolQueryAllSelector(top_level_only=True),
            view="logical",
            depth=1,
        )
        overview_res = ls.request_symbol_query(overview_query)
        assert overview_res.coverage.status == "complete"
        overview_paths = [f.snapshot.relative_path.replace("\\", "/") for f in overview_res.files]
        assert overview_paths == sorted(["src/+pkg/@Widget/Widget.m", "src/+pkg/@Widget/helper.m", "src/+pkg/@Widget/unprototyped.m"])
        widget_group = overview_res.files[overview_paths.index("src/+pkg/@Widget/Widget.m")]
        assert [rec.name for rec in widget_group.symbols] == ["Widget", "Prop", "get.Prop", "inlineOp"]
        assert widget_group.symbols[0].child_ids is not None and len(widget_group.symbols[0].child_ids) == 5
        overview_mat = ls.materialize_symbol_query_result(overview_res, include_body=False)
        assert len(overview_mat) == 1
        children_by_name = {c["name"]: c for c in overview_mat[0]["children"]}
        assert set(children_by_name.keys()) == {"Prop", "get.Prop", "inlineOp", "helper", "unprototyped"}
        assert children_by_name["get.Prop"]["parent"] is overview_mat[0]
        assert children_by_name["inlineOp"]["parent"] is overview_mat[0]
        assert "parent" not in children_by_name["helper"]
        assert children_by_name["helper"]["location"]["relativePath"].replace("\\", "/") == "src/+pkg/@Widget/helper.m"
        assert "parent" not in children_by_name["unprototyped"]
        assert children_by_name["unprototyped"]["location"]["relativePath"].replace("\\", "/") == "src/+pkg/@Widget/unprototyped.m"

        # Ignoring the external implementation files retains only Widget.m's physical members with partial coverage
        orig_is_ignored = ls.is_ignored_path
        ls.is_ignored_path = lambda rel, **kwargs: (
            rel.replace("\\", "/").endswith(("/helper.m", "/unprototyped.m")) or orig_is_ignored(rel, **kwargs)
        )
        try:
            pruned_overview = ls.request_symbol_query(overview_query)
            assert pruned_overview.coverage.status == "partial"
            assert len(pruned_overview.files) == 1
            assert pruned_overview.files[0].snapshot.relative_path.replace("\\", "/") == "src/+pkg/@Widget/Widget.m"
            pruned_mat = ls.materialize_symbol_query_result(pruned_overview, include_body=False)
            assert {c["name"] for c in pruned_mat[0]["children"]} == {"Prop", "get.Prop", "inlineOp"}
        finally:
            ls.is_ignored_path = orig_is_ignored

        # Logical class queries keep direct methods, exclude private helpers and ignore sibling class folders.
        for file, source, raw_bytes, code_info in (
            (
                excluded_file,
                excluded_src,
                excluded_bytes,
                raw_code_info(
                    package="pkg",
                    has_class_info=True,
                    class_def_folder=widget_dir.as_uri(),
                    function_scopes=[raw_fn("excluded", [0, 15, 0, 23], [0, 0, 2, 3])],
                ),
            ),
            (
                private_file,
                private_src,
                private_bytes,
                raw_code_info(
                    package="pkg",
                    function_scopes=[raw_fn("privateHelper", [0, 15, 0, 28], [0, 0, 2, 3])],
                ),
            ),
            (
                widget2_file,
                widget2_src,
                widget2_bytes,
                raw_code_info(
                    package="pkg",
                    has_class_info=True,
                    class_def_folder=widget2_dir.as_uri(),
                    class_scope={
                        "declarationNameId": {"name": "Widget2", "range": [0, 9, 0, 16]},
                        "range": [0, 0, 1, 3],
                        "isPublic": True,
                        "baseClasses": [],
                        "propertiesBlocks": [],
                        "enumerationsBlocks": [],
                        "methodsBlocks": [],
                        "eventsBlocks": [],
                        "properties": [],
                        "enumerations": [],
                        "nestedScopes": [],
                    },
                ),
            ),
        ):
            send_harness_cmd(
                {
                    "op": "setFile",
                    "file": {
                        "uri": file.as_uri(),
                        "normalizedSourceText": source,
                        "rawByteSha256": hashlib.sha256(raw_bytes).hexdigest(),
                        "codeInfo": code_info,
                    },
                }
            )

        widget_selector = ls.parse_symbol_query_selector("/pkg.Widget")
        depth_zero = ls.request_symbol_query(
            SymbolQuery(
                scope_kind="file",
                scope_relative_path="src/+pkg/@Widget/Widget.m",
                selector=widget_selector,
                view="logical",
                depth=0,
            )
        )
        depth_zero_mat = ls.materialize_symbol_query_result(depth_zero, include_body=False)
        assert [node["name"] for node in depth_zero_mat] == ["Widget"]
        assert depth_zero_mat[0]["children"] == []

        scoped_results = {}
        for scope_kind, relative_path in (
            ("file", "src/+pkg/@Widget/Widget.m"),
            ("directory", "src/+pkg/@Widget"),
            ("workspace", None),
        ):
            scoped_results[scope_kind] = ls.request_symbol_query(
                SymbolQuery(
                    scope_kind=scope_kind,
                    scope_relative_path=relative_path,
                    selector=widget_selector,
                    view="logical",
                    depth=1,
                )
            )

        for scope_kind, result in scoped_results.items():
            assert result.coverage.status == "complete", scope_kind
            materialized = ls.materialize_symbol_query_result(result, include_body=True)
            assert [node["name"] for node in materialized] == ["Widget"], scope_kind
            children = materialized[0]["children"]
            assert [child["name"] for child in children] == [
                "Prop",
                "get.Prop",
                "inlineOp",
                "excluded",
                "helper",
                "unprototyped",
            ], scope_kind
            by_name = {child["name"]: child for child in children}
            assert "privateHelper" not in by_name and "Widget2" not in by_name
            assert by_name["excluded"]["location"]["relativePath"].replace("\\", "/") == "src/+pkg/@Widget/excluded.m"
            assert by_name["helper"]["location"]["relativePath"].replace("\\", "/") == "src/+pkg/@Widget/helper.m"
            assert "out = obj.Prop + 1;" in by_name["helper"]["body"].get_text()

        ls.is_ignored_path = lambda rel, **kwargs: (rel.replace("\\", "/").endswith("/excluded.m") or orig_is_ignored(rel, **kwargs))
        try:
            hidden = ls.request_symbol_query(
                SymbolQuery(
                    scope_kind="file",
                    scope_relative_path="src/+pkg/@Widget/Widget.m",
                    selector=widget_selector,
                    view="logical",
                    depth=1,
                )
            )
            assert hidden.coverage.status == "partial"
            assert [drop.reason for drop in hidden.coverage.dropped_locations] == ["ignored_path"]
            assert hidden.coverage.dropped_locations[0].path is not None
            assert hidden.coverage.dropped_locations[0].path.replace("\\", "/").endswith("/excluded.m")
            hidden_mat = ls.materialize_symbol_query_result(hidden, include_body=False)
            assert [child["name"] for child in hidden_mat[0]["children"]] == [
                "Prop",
                "get.Prop",
                "inlineOp",
                "helper",
                "unprototyped",
            ]
        finally:
            ls.is_ignored_path = orig_is_ignored

        # 3. Nested functions & get.Prop matching
        get_prop_res = ls.request_symbol_query(
            SymbolQuery(
                scope_kind="workspace",
                selector=ls.parse_symbol_query_selector("/pkg.Widget.get.Prop"),
                view="logical",
                depth=0,
            )
        )
        assert get_prop_res.coverage.status == "complete"
        get_prop_mat = ls.materialize_symbol_query_result(get_prop_res, include_body=False)
        assert len(get_prop_mat) == 1
        assert get_prop_mat[0]["name_path"] == "Widget/get.Prop"

        # 4. Overload selection (function + explicit section dup[0] vs dup[1])
        dup0_res = ls.request_symbol_query(
            SymbolQuery(
                scope_kind="file",
                scope_relative_path="src/overloads.m",
                selector=ls.parse_symbol_query_selector("/dup[0]"),
                view="physical",
                depth=0,
            )
        )
        dup1_res = ls.request_symbol_query(
            SymbolQuery(
                scope_kind="file",
                scope_relative_path="src/overloads.m",
                selector=ls.parse_symbol_query_selector("/dup[1]"),
                view="physical",
                depth=0,
            )
        )
        dup0_mat = ls.materialize_symbol_query_result(dup0_res, include_body=False)
        dup1_mat = ls.materialize_symbol_query_result(dup1_res, include_body=False)
        assert dup0_mat[0]["kind"] == ls_types.SymbolKind.Function and dup0_mat[0]["overload_idx"] == 0
        assert dup1_mat[0]["kind"] == ls_types.SymbolKind.Module and dup1_mat[0]["overload_idx"] == 1

        # 5. Root-is-also-descendant (compile -> mid -> inner plus buildResult = 4 roots at depth=1)
        nested_res = ls.request_symbol_query(
            SymbolQuery(
                scope_kind="file",
                scope_relative_path="src/+aa/+scenario/compile.m",
                selector=SymbolQueryAllSelector(),
                view="physical",
                depth=1,
            )
        )
        assert nested_res.coverage.status == "complete"
        nested_mat = ls.materialize_symbol_query_result(nested_res, include_body=False)
        assert [n["name"] for n in nested_mat] == ["compile", "mid", "inner", "buildResult"]
        assert [c["name"] for c in nested_mat[0]["children"]] == ["mid"]
        assert nested_mat[0]["children"][0]["children"] == []
        assert [c["name"] for c in nested_mat[1]["children"]] == ["inner"]
        assert nested_mat[1]["children"][0]["children"] == []
        assert nested_mat[2]["children"] == []
        assert nested_mat[3]["children"] == []

        # 6. Rejected Serena-ignored source drops only its visible symbols and downgrades completeness to partial
        ws_all_res = ls.request_symbol_query(
            SymbolQuery(
                scope_kind="workspace",
                selector=SymbolQueryAllSelector(top_level_only=True),
                view="logical",
                depth=0,
            )
        )
        assert ws_all_res.coverage.status == "partial"
        assert any(d.reason == "ignored_path" for d in ws_all_res.coverage.dropped_locations)
        assert all(s.name != "skip" for f in ws_all_res.files for s in f.symbols)
        assert any(s.name == "Widget" for f in ws_all_res.files for s in f.symbols)

        # preserve a literal two-dot prefix in both trusted and untrusted workspace queries
        from dataclasses import replace

        rocket_query = SymbolQuery(scope_kind="workspace", selector=ls.parse_symbol_query_selector("/rocket"), view="physical", depth=0)
        for trusted in (True, False):
            ls.config = replace(ls.config, is_project_trusted=trusted)
            rockets = ls.request_symbol_query(rocket_query)
            assert rockets.coverage.status == "complete"
            assert [s.name for f in rockets.files for s in f.symbols] == ["rocket"]
            assert [f.snapshot.absolute_path for f in rockets.files] == [str(utf16_file)]

        # 7. BOM + CRLF + same-line non-BMP UTF-16 body hydration and closed/open staleness checks
        utf16_res = ls.request_symbol_query(
            SymbolQuery(
                scope_kind="file",
                scope_relative_path="..data/rocket.m",
                selector=ls.parse_symbol_query_selector("/rocket"),
                view="physical",
                depth=0,
            )
        )
        utf16_mat = ls.materialize_symbol_query_result(utf16_res, include_body=True)
        assert utf16_mat[0]["body"].get_text() == f"{utf16_line0}\n{utf16_line1}\n{utf16_line2}"

        utf16_file.write_bytes(b"function rocket()\n    x = 2;\nend\n")
        with pytest.raises(StaleSymbolSourceError, match="digest mismatch"):
            ls.materialize_symbol_query_result(utf16_res, include_body=True)
        utf16_file.write_bytes(utf16_raw_bytes)

        open_res = ls.request_symbol_query(
            SymbolQuery(
                scope_kind="file",
                scope_relative_path="src/liveBuf.m",
                selector=ls.parse_symbol_query_selector("/liveBuf"),
                view="physical",
                depth=0,
            )
        )
        open_mat = ls.materialize_symbol_query_result(open_res, include_body=True)
        assert "v = 42;" in open_mat[0]["body"].get_text()
        live_fb.version = 5
        with pytest.raises(StaleSymbolSourceError, match="version mismatch"):
            ls.materialize_symbol_query_result(open_res, include_body=True)

        # 8. Public LanguageServerCodeEditor: post-resolution drift raises StaleSymbolSourceError without modifying disk,
        #    and valid physical edit updates helper.m while leaving Widget.m byte-for-byte untouched
        project_stub = MagicMock()
        project_stub.project_root = str(repo_root)
        project_stub.project_config.encoding = "utf-8"
        project_stub.line_ending = LineEnding.NATIVE
        project_stub.language_backend.is_external_path.return_value = False
        ls_mgr = MagicMock()
        ls_mgr.get_language_server.return_value = ls
        ls_mgr.iter_language_servers.return_value = [ls]
        project_stub.get_language_server_manager_or_raise.return_value = ls_mgr

        retriever = LanguageServerSymbolRetriever(project_stub)
        editor = LanguageServerCodeEditor(retriever)

        orig_find_unique = retriever.find_unique
        drifted_bytes = b"function out = helper(obj)\n    out = obj.Prop + 777;\nend\n"

        def find_unique_then_drift(*args: Any, **kwargs: Any) -> Any:
            sym = orig_find_unique(*args, **kwargs)
            helper_file.write_bytes(drifted_bytes)
            return sym

        retriever.find_unique = find_unique_then_drift  # type: ignore[method-assign]
        with pytest.raises(StaleSymbolSourceError, match="digest mismatch"):
            editor.replace_body("helper", "src/+pkg/@Widget/helper.m", "function out = helper(obj)\n    out = 999;\nend")
        assert helper_file.read_bytes() == drifted_bytes

        # Restore helper.m and apply a real physical edit; Widget.m must remain untouched
        helper_file.write_bytes(helper_bytes)
        retriever.find_unique = orig_find_unique  # type: ignore[method-assign]
        editor.replace_body(
            "helper",
            "src/+pkg/@Widget/helper.m",
            "function out = helper(obj)\n    out = obj.Prop + 10;\nend",
        )
        assert "out = obj.Prop + 10;" in helper_file.read_text(encoding="utf-8")
        assert widget_file.read_bytes() == widget_bytes

        # verify source revisions against the shared vectors
        revision_fixture = MatlabContractFixture.SOURCE_REVISION.load(server_repo)
        vectors = revision_fixture["vectors"]

        bom_crlf_vec = vectors["bom_crlf"]
        bom_crlf_file = repo_root / "src" / "bomCrlfVec.m"
        bom_crlf_file.write_bytes(base64.b64decode(bom_crlf_vec["rawBytesBase64"]))
        send_harness_cmd(
            {
                "op": "setFile",
                "file": {
                    "uri": bom_crlf_file.as_uri(),
                    "normalizedSourceText": "function demo()\n    x = 1;\nend\n% keep\n",
                    "rawByteSha256": bom_crlf_vec["rawByteSha256"],
                    "codeInfo": raw_code_info(function_scopes=[raw_fn("demo", [0, 9, 0, 13], [0, 0, 2, 3])]),
                },
            }
        )
        bom_res = ls.request_symbol_query(
            SymbolQuery(
                scope_kind="file",
                scope_relative_path="src/bomCrlfVec.m",
                selector=ls.parse_symbol_query_selector("/demo"),
                view="physical",
                depth=0,
            )
        )
        assert bom_res.coverage.status == "complete"
        assert len(bom_res.files) == 1
        assert bom_res.files[0].snapshot.evidence == DiskSourceEvidence(raw_byte_sha256=bom_crlf_vec["rawByteSha256"])
        bom_mat = ls.materialize_symbol_query_result(bom_res, include_body=True)
        assert bom_mat[0]["body"].get_text() == bom_crlf_vec["expectedBody"]
        assert isinstance(bom_mat[0]["source_snapshot"], SymbolSourceSnapshot)
        editor.replace_body("demo", "src/bomCrlfVec.m", bom_crlf_vec["replacementBody"])
        assert bom_crlf_file.read_bytes() == base64.b64decode(bom_crlf_vec["expectedEditedBytesBase64"])

        non_bmp_vec = vectors["non_bmp"]
        non_bmp_file = repo_root / "src" / "nonBmpVec.m"
        non_bmp_file.write_bytes(base64.b64decode(non_bmp_vec["rawBytesBase64"]))
        send_harness_cmd(
            {
                "op": "setFile",
                "file": {
                    "uri": non_bmp_file.as_uri(),
                    "normalizedSourceText": base64.b64decode(non_bmp_vec["rawBytesBase64"]).decode("utf-8"),
                    "rawByteSha256": non_bmp_vec["rawByteSha256"],
                    "codeInfo": raw_code_info(function_scopes=[raw_fn("demo", [0, 9, 0, 13], non_bmp_vec["range"])]),
                },
            }
        )
        editor.replace_body("demo", "src/nonBmpVec.m", non_bmp_vec["replacementBody"])
        assert non_bmp_file.read_bytes() == base64.b64decode(non_bmp_vec["expectedEditedBytesBase64"])

        open_vec = vectors["open_bom_crlf"]
        open_vec_file = repo_root / "src" / "openBomCrlfVec.m"
        open_vec_file.write_bytes(b"function liveBuf()\n    v = 0;\nend\n")
        send_harness_cmd(
            {
                "op": "setFile",
                "file": {
                    "uri": open_vec_file.as_uri(),
                    "normalizedSourceText": "function liveBuf()\n    v = 42;\nend\n",
                    "textUtf8Sha256": open_vec["textUtf8Sha256"],
                    "openDocument": {"version": 7, "text": open_vec["text"]},
                    "codeInfo": raw_code_info(function_scopes=[raw_fn("liveBuf", [0, 9, 0, 16], [0, 0, 2, 3])]),
                },
            }
        )
        open_vec_fb = LSPFileBuffer(
            abs_path=open_vec_file,
            uri=open_vec_file.as_uri(),
            encoding="utf-8",
            version=7,
            language_id="matlab",
            ref_count=1,
            language_server=ls,
            open_in_ls=False,
        )
        open_vec_fb.contents = open_vec["text"]
        open_vec_fb.ensure_open_in_ls()
        ls.open_file_buffers[open_vec_file.as_uri()] = open_vec_fb
        open_vec_res = ls.request_symbol_query(
            SymbolQuery(
                scope_kind="file",
                scope_relative_path="src/openBomCrlfVec.m",
                selector=ls.parse_symbol_query_selector("/liveBuf"),
                view="physical",
                depth=0,
            )
        )
        assert open_vec_res.coverage.status == "complete"
        assert len(open_vec_res.files) == 1
        assert open_vec_res.files[0].snapshot.evidence == OpenSourceEvidence(open_version=7, text_utf8_sha256=open_vec["textUtf8Sha256"])
        open_vec_mat = ls.materialize_symbol_query_result(open_vec_res, include_body=True)
        assert open_vec_mat[0]["body"].get_text() == open_vec["expectedBody"]

        # Partial omission: a file committed without digest evidence is omitted by real TS producer to failedFiles
        missing_ev_file = repo_root / "src" / "missingDigest.m"
        missing_ev_file.write_bytes(b"function omittedFn()\nend\n")
        send_harness_cmd(
            {
                "op": "setFile",
                "file": {
                    "uri": missing_ev_file.as_uri(),
                    "normalizedSourceText": "function omittedFn()\nend\n",
                    "omitDigestForTest": True,
                    "codeInfo": raw_code_info(function_scopes=[raw_fn("omittedFn", [0, 9, 0, 18], [0, 0, 1, 3])]),
                },
            }
        )
        partial_res = ls.request_symbol_query(
            SymbolQuery(
                scope_kind="workspace",
                selector=SymbolQueryAllSelector(top_level_only=True),
                view="logical",
                depth=0,
            )
        )
        assert partial_res.coverage.status == "partial"
        assert any(p.replace("\\", "/") == "src/missingDigest.m" for p in partial_res.coverage.failed_files)
        assert all(s.name != "omittedFn" for f in partial_res.files for s in f.symbols)
        assert all(f.snapshot.relative_path.replace("\\", "/") != "src/missingDigest.m" for f in partial_res.files)
        assert any(s.name == "Widget" for f in partial_res.files for s in f.symbols)
    finally:
        if proc.stdin is not None and not proc.stdin.closed:
            proc.stdin.close()
        try:
            proc.wait(timeout=10.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5.0)
        if proc.stdout is not None and not proc.stdout.closed:
            proc.stdout.close()
        if proc.stderr is not None and not proc.stderr.closed:
            proc.stderr.close()


def test_runtime_matlab_query_symbols_attempt_budget(tmp_path: pathlib.Path) -> None:
    """Exercise the real Python MatlabLanguageServer, JSON-RPC stdio transport, and TypeScript
    WorkspaceSymbolProvider/FileInfoIndex/catalog to enforce the single-request attempt budget.
    """
    import hashlib
    import json

    from solidlsp.ls import SymbolQuery, SymbolQueryAllSelector
    from solidlsp.lsp_protocol_handler.lsp_types import LSPErrorCodes
    from solidlsp.symbol_source import DiskSourceEvidence

    paired_server = resolve_paired_stdio_server("symbols")

    def make_single_fn_code_info(fn_name: str) -> dict[str, Any]:
        name_end = 9 + len(fn_name)
        return {
            "package": "",
            "sections": [],
            "classReferences": [],
            "conditionalBlocks": [],
            "hasClassInfo": False,
            "globalScope": {
                "variableDefinitions": [],
                "variableReferences": [],
                "functionOrUnboundReferences": [],
                "globals": [],
                "functionScopes": [
                    {
                        "declarationNameId": {"name": fn_name, "range": [0, 9, 0, name_end]},
                        "range": [0, 0, 2, 3],
                        "isPublic": True,
                        "isPrototype": False,
                        "isConstructor": False,
                        "isStaticMethod": False,
                        "variableDefinitions": [],
                        "variableReferences": [],
                        "functionOrUnboundReferences": [],
                        "globals": [],
                        "nestedScopes": [],
                        "inputArgs": [],
                        "outputArgs": [],
                        "argumentsBlocks": [],
                    }
                ],
            },
        }

    initial_src = "function staleTarget()\n    v = 1;\nend\n"
    current_src = "function freshTarget()\n    v = 42;\nend\n"
    initial_bytes = initial_src.encode("utf-8")
    current_bytes = current_src.encode("utf-8")
    initial_sha = hashlib.sha256(initial_bytes).hexdigest()
    current_sha = hashlib.sha256(current_bytes).hexdigest()
    expected_current_body = "function freshTarget()\n    v = 42;\nend"

    scenarios: list[dict[str, Any]] = [
        {
            "name": "stable",
            "index_results": ["ok"],
            "default_index_result": "ok",
            "expected_refreshes": 1,
            "expected_status": "complete",
        },
        {
            "name": "stale_once",
            "index_results": ["stale", "ok"],
            "default_index_result": "ok",
            "expected_refreshes": 2,
            "expected_status": "complete",
        },
        {
            "name": "persistent_invalidation",
            "index_results": ["stale"],
            "default_index_result": "stale",
            "expected_refreshes": 2,
            "expected_status": "partial",
        },
    ]

    for scenario in scenarios:
        scenario_dir = tmp_path / scenario["name"]
        repo_root = scenario_dir / "repo"
        src_dir = repo_root / "src"
        src_dir.mkdir(parents=True)

        target_file = src_dir / "target.m"
        target_file.write_bytes(current_bytes)

        fixture_payload = {
            "workspaceRootUri": repo_root.as_uri(),
            "indexWorkspace": False,
            "file": {
                "uri": target_file.as_uri(),
                "initial": {
                    "codeInfo": make_single_fn_code_info("staleTarget"),
                    "normalizedSourceText": initial_src,
                    "rawByteSha256": initial_sha,
                },
                "current": {
                    "codeInfo": make_single_fn_code_info("freshTarget"),
                    "normalizedSourceText": current_src,
                    "rawByteSha256": current_sha,
                },
            },
            "indexResults": scenario["index_results"],
            "defaultIndexResult": scenario["default_index_result"],
        }
        launcher = paired_server.write_launcher(scenario_dir, fixture_payload)
        stats_path = launcher.stats_path
        ls = launcher.create_language_server(repo_root, index_workspace=False)

        try:
            ls.start()
            res = ls.request_symbol_query(
                SymbolQuery(
                    scope_kind="file",
                    scope_relative_path="src/target.m",
                    selector=SymbolQueryAllSelector(),
                    view="physical",
                    depth=0,
                )
            )
            stats = json.loads(stats_path.read_text(encoding="utf-8"))
            stats_summary = json.dumps(stats, sort_keys=True)

            # Assert literal single wire request first so retry-budget violations fail clearly.
            assert stats["queryRequestCount"] == 1, (
                f"Scenario {scenario['name']!r}: expected 1 wire request, got {stats['queryRequestCount']}; stats={stats_summary}"
            )
            assert len(stats["indexRefreshes"]) == scenario["expected_refreshes"], (
                f"Scenario {scenario['name']!r}: expected {scenario['expected_refreshes']} index refreshes, "
                f"got {len(stats['indexRefreshes'])}; stats={stats_summary}"
            )
            assert stats["unexpectedWorkspaceBarrierCount"] == 0, f"Unexpected workspace barrier; stats={stats_summary}"
            assert stats["unexpectedMatlabConnectionRequests"] == 0, f"Unexpected MATLAB connection request; stats={stats_summary}"
            assert stats["unexpectedMatlabLaunchRequests"] == 0, f"Unexpected MATLAB launch request; stats={stats_summary}"

            assert res.coverage.status == scenario["expected_status"]
            assert res.scope_kind == "file"
            assert res.view == "physical"
            assert res.depth == 0

            if scenario["expected_status"] == "complete":
                assert stats["outcomes"] == [{"kind": "result", "outcome": "analyzed"}]
                assert len(res.files) == 1
                assert [sym.name for sym in res.files[0].symbols] == ["freshTarget"]
                assert res.files[0].snapshot.evidence == DiskSourceEvidence(raw_byte_sha256=current_sha)
                materialized = ls.materialize_symbol_query_result(res, include_body=True)
                assert len(materialized) == 1
                assert materialized[0]["name"] == "freshTarget"
                assert materialized[0]["body"].get_text() == expected_current_body
            else:
                assert stats["outcomes"] == [
                    {
                        "kind": "error",
                        "errorCode": int(LSPErrorCodes.ContentModified),
                        "message": stats["outcomes"][0]["message"],
                    }
                ]
                assert res.coverage.limitations == ("content_modified",)
                assert res.files == ()
        finally:
            ls.stop()

        assert ls.server_started is False
        assert ls._protocol_session is None
        assert not ls.server_ready.is_set()
        assert not ls.server.is_running()


def test_matlab_external_target_contract(tmp_path: pathlib.Path) -> None:
    """Validate strict externalTarget wire decoding, callability, and workspace admission."""
    import hashlib

    import pathspec

    from solidlsp.ls_types import SymbolKind
    from solidlsp.navigation import (
        BoundPositionTarget,
        BuiltinExternalTarget,
        ExternalDefinitionCandidate,
        ExternalNavigationTarget,
        FileExternalTarget,
        LabelOnlyDefinitionCandidate,
        MetadataExternalTarget,
        NavigationPosition,
        ResolvedCallSite,
        UnresolvedCallSite,
    )

    repo_root = tmp_path / "repo"
    extra_root = tmp_path / "extra_root"
    outside_dir = tmp_path / "outside_toolbox"
    for d in (repo_root, extra_root, outside_dir):
        d.mkdir()

    caller_file = repo_root / "caller.m"
    helper_file = repo_root / "helper.m"
    ignored_dir = repo_root / "ignored"
    ignored_dir.mkdir()
    ignored_file = ignored_dir / "secret.m"
    extra_file = extra_root / "shared.m"
    outside_m = outside_dir / "extFn.m"
    outside_mex = outside_dir / "extBin.mexw64"

    caller_src = "function caller()\n    helper();\n    extFn();\nend\n"
    caller_file.write_bytes(caller_src.encode("utf-8"))
    helper_file.write_bytes(b"function helper()\nend\n")
    ignored_file.write_bytes(b"function secret()\nend\n")
    extra_file.write_bytes(b"function shared()\nend\n")
    outside_m.write_bytes(b"function extFn()\nend\n")
    outside_mex.touch()

    ls, server, _ = _setup_impl_with_status_server(tmp_path)
    ls.repository_root_path = str(repo_root)
    ls._abs_workspace_folders_all = [str(repo_root), str(extra_root)]
    spec = pathspec.PathSpec.from_lines("gitwildmatch", ["ignored/**"])
    ls._ignored_path_spec = spec  # type: ignore[attr-defined]
    ls.is_ignored_path = lambda rel, **_kw: spec.match_file(str(rel).replace("\\", "/"))  # type: ignore[method-assign]

    nav = ls.get_authoritative_navigation()
    assert nav is not None

    caller_sha = hashlib.sha256(caller_file.read_bytes()).hexdigest()
    helper_sha = hashlib.sha256(helper_file.read_bytes()).hexdigest()
    caller_ent = {
        "id": "e_caller",
        "entityKind": "symbol",
        "name": "caller",
        "namePath": "caller",
        "containerName": "",
        "symbolKind": int(SymbolKind.Function),
        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 3, "character": 3}},
        "selectionRange": {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 15}},
    }
    helper_ent = {
        "id": "e_helper",
        "entityKind": "symbol",
        "name": "helper",
        "namePath": "helper",
        "containerName": "",
        "symbolKind": int(SymbolKind.Function),
        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 1, "character": 3}},
        "selectionRange": {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 15}},
    }
    caller_src_rec = {"uri": caller_file.as_uri(), "lifecycleState": "closed", "rawByteSha256": caller_sha}
    helper_src_rec = {"uri": helper_file.as_uri(), "lifecycleState": "closed", "rawByteSha256": helper_sha}
    caller_group = {"revision": caller_src_rec, "entities": [caller_ent]}
    helper_group = {"revision": helper_src_rec, "entities": [helper_ent]}

    snap, _ = nav.capture_source_view("caller.m")
    bound_pos = BoundPositionTarget(source=snap, position=NavigationPosition(line=2, character=4))
    named_caller = BoundNameTarget(source=snap, selector=nav.parse_named_selector("/caller"))

    # 1. Valid variants through definition, implementation, outgoing, and both candidate lists
    valid_variants: list[tuple[dict[str, Any], ExternalNavigationTarget]] = [
        (
            {"origin": "file", "qualifiedName": "pkg.extFn", "kind": "function", "uri": outside_m.as_uri()},
            FileExternalTarget(qualified_name="pkg.extFn", kind="function", uri=outside_m.as_uri()),
        ),
        (
            {"origin": "file", "qualifiedName": "extBin", "kind": "unknown", "uri": outside_mex.as_uri()},
            FileExternalTarget(qualified_name="extBin", kind="unknown", uri=outside_mex.as_uri()),
        ),
        (
            {"origin": "metadata", "qualifiedName": "MetaOnly", "kind": "class"},
            MetadataExternalTarget(qualified_name="MetaOnly", kind="class"),
        ),
        (
            {"origin": "builtin", "qualifiedName": "nargin", "kind": "builtin"},
            BuiltinExternalTarget(qualified_name="nargin"),
        ),
    ]
    for raw_ext, expected_ext in valid_variants:
        server.send_request.return_value = {
            "status": "external",
            "externalTarget": raw_ext,
            "reason": "External symbol.",
            "files": [],
        }
        def_res = nav.resolve_definition(bound_pos)
        assert def_res.status == "external"
        assert def_res.external_target == expected_ext
        assert isinstance(def_res.external_target, ExternalNavigationTarget)

        server.send_request.return_value = {
            "outcome": "analyzed",
            "limitations": [],
            "target": {"kind": "external", "externalTarget": raw_ext},
            "implementationIds": [],
            "files": [],
            "failedFiles": [],
            "skippedFiles": [],
            "unresolvedSuperclasses": [],
            "cycles": [],
        }
        impl_res = nav.resolve_implementations(bound_pos)
        assert impl_res.coverage.status == "complete"
        assert impl_res.target == expected_ext

        server.send_request.return_value = {
            "outcome": "analyzed",
            "callerId": "e_caller",
            "callerKind": "function",
            "issues": [],
            "callees": [{"kind": "external", "externalTarget": raw_ext}],
            "sites": [
                {
                    "range": {"start": {"line": 2, "character": 4}, "end": {"line": 2, "character": 9}},
                    "expression": "extFn",
                    "edges": [
                        {
                            "calleeId": 0,
                            "edgeKind": "constructor" if raw_ext["kind"] == "class" else "direct_call",
                            "isVirtualDispatch": False,
                        }
                    ],
                }
            ],
            "files": [caller_group],
        }
        out_res = nav.resolve_outgoing_calls(named_caller)
        assert out_res.status == "complete"
        assert isinstance(out_res.sites[0], ResolvedCallSite)
        assert out_res.sites[0].edges[0].callee == expected_ext

    # Both candidate lists accept external + label candidates
    server.send_request.return_value = {
        "status": "ambiguous",
        "ambiguityCodes": ["wildcard_import"],
        "candidates": [
            {"kind": "label", "label": "pkgB.compute"},
            {
                "kind": "external",
                "label": "MetaOnly",
                "externalTarget": {"origin": "metadata", "qualifiedName": "MetaOnly", "kind": "class"},
            },
        ],
        "files": [],
    }
    def_amb = nav.resolve_definition(bound_pos)
    assert def_amb.candidates == (
        LabelOnlyDefinitionCandidate(label="pkgB.compute"),
        ExternalDefinitionCandidate(label="MetaOnly", target=MetadataExternalTarget(qualified_name="MetaOnly", kind="class")),
    )

    server.send_request.return_value = {
        "outcome": "analyzed",
        "callerId": "e_caller",
        "callerKind": "function",
        "issues": [
            {
                "issue": "ambiguous",
                "ambiguityCodes": ["wildcard_import"],
                "candidates": [
                    {"kind": "label", "label": "pkgB.compute"},
                    {
                        "kind": "external",
                        "label": "MetaOnly",
                        "externalTarget": {"origin": "metadata", "qualifiedName": "MetaOnly", "kind": "class"},
                    },
                ],
            }
        ],
        "callees": [],
        "sites": [
            {
                "range": {"start": {"line": 2, "character": 4}, "end": {"line": 2, "character": 9}},
                "expression": "extFn",
                "issueId": 0,
            }
        ],
        "files": [caller_group],
    }
    out_amb = nav.resolve_outgoing_calls(named_caller)
    assert isinstance(out_amb.sites[0], UnresolvedCallSite)
    assert out_amb.sites[0].candidates == (
        LabelOnlyDefinitionCandidate(label="pkgB.compute"),
        ExternalDefinitionCandidate(label="MetaOnly", target=MetadataExternalTarget(qualified_name="MetaOnly", kind="class")),
    )

    # 2. Invalid externalTarget wire shapes -> SolidLSPException naming method and failing field
    bad_targets: list[tuple[str, dict[str, Any]]] = [
        ("missing_origin", {"qualifiedName": "MetaOnly", "kind": "class"}),
        ("unknown_origin", {"origin": "guess", "qualifiedName": "MetaOnly", "kind": "class"}),
        ("extra_key", {"origin": "metadata", "qualifiedName": "MetaOnly", "kind": "class", "extra": 1}),
        ("null_field", {"origin": "metadata", "qualifiedName": "MetaOnly", "kind": None}),
        ("blank_name", {"origin": "metadata", "qualifiedName": "   ", "kind": "class"}),
        ("wrong_metadata_kind", {"origin": "metadata", "qualifiedName": "f", "kind": "function"}),
        ("wrong_builtin_kind", {"origin": "builtin", "qualifiedName": "nargin", "kind": "function"}),
        ("wrong_file_kind", {"origin": "file", "qualifiedName": "nargin", "kind": "builtin", "uri": outside_m.as_uri()}),
        (
            "legacy_fspath",
            {"origin": "file", "qualifiedName": "extFn", "kind": "function", "uri": outside_m.as_uri(), "fsPath": str(outside_m)},
        ),
        ("metadata_with_uri", {"origin": "metadata", "qualifiedName": "MetaOnly", "kind": "class", "uri": outside_m.as_uri()}),
        ("relative_uri", {"origin": "file", "qualifiedName": "extFn", "kind": "function", "uri": "file://extFn.m"}),
        (
            "traversal_uri",
            {"origin": "file", "qualifiedName": "extFn", "kind": "function", "uri": outside_dir.as_uri() + "/../outside_toolbox/extFn.m"},
        ),
        (
            "encoded_traversal_uri",
            {
                "origin": "file",
                "qualifiedName": "extFn",
                "kind": "function",
                "uri": outside_dir.as_uri() + "/%2e%2e/outside_toolbox/extFn.m",
            },
        ),
        (
            "encoded_backslash_traversal_uri",
            {
                "origin": "file",
                "qualifiedName": "extFn",
                "kind": "function",
                "uri": outside_dir.as_uri() + "/%5c..%5coutside_toolbox/extFn.m",
            },
        ),
        ("query_uri", {"origin": "file", "qualifiedName": "extFn", "kind": "function", "uri": outside_m.as_uri() + "?x=1"}),
        ("fragment_uri", {"origin": "file", "qualifiedName": "extFn", "kind": "function", "uri": outside_m.as_uri() + "#L1"}),
        ("non_file_uri", {"origin": "file", "qualifiedName": "extFn", "kind": "function", "uri": "https://example.com/extFn.m"}),
    ]
    for label, bad_ext in bad_targets:
        server.send_request.return_value = {
            "status": "external",
            "externalTarget": bad_ext,
            "reason": "External.",
            "files": [],
        }
        with pytest.raises(SolidLSPException, match="matlab/definitionWithStatus.*externalTarget") as exc_def:
            nav.resolve_definition(bound_pos)
        assert label or exc_def.value

        server.send_request.return_value = {
            "outcome": "analyzed",
            "limitations": [],
            "target": {"kind": "external", "externalTarget": bad_ext},
            "implementationIds": [],
            "files": [],
            "failedFiles": [],
            "skippedFiles": [],
            "unresolvedSuperclasses": [],
            "cycles": [],
        }
        with pytest.raises(SolidLSPException, match="matlab/resolveImplementations.*target\\.externalTarget"):
            nav.resolve_implementations(bound_pos)

        server.send_request.return_value = {
            "outcome": "analyzed",
            "callerId": "e_caller",
            "callerKind": "function",
            "issues": [],
            "callees": [{"kind": "external", "externalTarget": bad_ext}],
            "sites": [
                {
                    "range": {"start": {"line": 2, "character": 4}, "end": {"line": 2, "character": 9}},
                    "expression": "extFn",
                    "edges": [
                        {
                            "calleeId": 0,
                            "edgeKind": "direct_call",
                            "isVirtualDispatch": False,
                        }
                    ],
                }
            ],
            "files": [caller_group],
        }
        with pytest.raises(SolidLSPException, match="matlab/resolveOutgoingCalls.*callees\\[0\\]\\.externalTarget"):
            nav.resolve_outgoing_calls(named_caller)

    # 3. Non-callable external callee kinds (property, event, script-file mismatch) -> protocol error
    for bad_callee in (
        {"kind": "external", "externalTarget": {"origin": "metadata", "qualifiedName": "MetaOnly.Prop", "kind": "property"}},
        {
            "kind": "external",
            "externalTarget": {"origin": "file", "qualifiedName": "ExtCls.Evt", "kind": "event", "uri": outside_m.as_uri()},
        },
        {"kind": "entity", "entityId": "e_caller", "targetKind": "unknown"},
    ):
        server.send_request.return_value = {
            "outcome": "analyzed",
            "callerId": "e_caller",
            "callerKind": "function",
            "issues": [],
            "callees": [bad_callee],
            "sites": [
                {
                    "range": {"start": {"line": 2, "character": 4}, "end": {"line": 2, "character": 9}},
                    "expression": "extFn",
                    "edges": [
                        {
                            "calleeId": 0,
                            "edgeKind": "direct_call",
                            "isVirtualDispatch": False,
                        }
                    ],
                }
            ],
            "files": [caller_group],
        }
        with pytest.raises(SolidLSPException, match="matlab/resolveOutgoingCalls.*callees\\[0\\]"):
            nav.resolve_outgoing_calls(named_caller)

    # 4. Admitted workspace URI (main root AND additional root) presented as external -> protocol error
    for ws_uri in (helper_file.as_uri(), extra_file.as_uri()):
        ws_ext = {"origin": "file", "qualifiedName": "shared", "kind": "function", "uri": ws_uri}
        server.send_request.return_value = {
            "status": "external",
            "externalTarget": ws_ext,
            "reason": "Misclassified.",
            "files": [],
        }
        with pytest.raises(SolidLSPException, match="matlab/definitionWithStatus"):
            nav.resolve_definition(bound_pos)

        server.send_request.return_value = {
            "outcome": "analyzed",
            "limitations": [],
            "target": {"kind": "external", "externalTarget": ws_ext},
            "implementationIds": [],
            "files": [],
            "failedFiles": [],
            "skippedFiles": [],
            "unresolvedSuperclasses": [],
            "cycles": [],
        }
        with pytest.raises(SolidLSPException, match="matlab/resolveImplementations"):
            nav.resolve_implementations(bound_pos)

        server.send_request.return_value = {
            "outcome": "analyzed",
            "callerId": "e_caller",
            "callerKind": "function",
            "issues": [],
            "callees": [{"kind": "external", "externalTarget": ws_ext}],
            "sites": [
                {
                    "range": {"start": {"line": 2, "character": 4}, "end": {"line": 2, "character": 9}},
                    "expression": "shared",
                    "edges": [
                        {
                            "calleeId": 0,
                            "edgeKind": "direct_call",
                            "isVirtualDispatch": False,
                        }
                    ],
                }
            ],
            "files": [caller_group],
        }
        with pytest.raises(SolidLSPException, match="matlab/resolveOutgoingCalls"):
            nav.resolve_outgoing_calls(named_caller)

    # 5. Ignored workspace file as selected external target -> ValueError without exposing disallowed path
    ignored_ext = {"origin": "file", "qualifiedName": "secret", "kind": "function", "uri": ignored_file.as_uri()}
    server.send_request.return_value = {
        "status": "external",
        "externalTarget": ignored_ext,
        "reason": "Ignored target.",
        "files": [],
    }
    with pytest.raises(ValueError, match="ignored_path") as exc_ign_def:
        nav.resolve_definition(bound_pos)
    assert "secret.m" not in str(exc_ign_def.value) and "ignored/" not in str(exc_ign_def.value)

    # Ignored file-backed external ambiguity candidates are dropped without label conversion
    server.send_request.return_value = {
        "status": "ambiguous",
        "ambiguityCodes": ["wildcard_import"],
        "candidates": [
            {"kind": "external", "label": "secret", "externalTarget": ignored_ext},
            {"kind": "label", "label": "pkgB.compute"},
        ],
        "files": [],
    }
    ignored_ext_amb = nav.resolve_definition(bound_pos)
    assert ignored_ext_amb.status == "ambiguous"
    assert ignored_ext_amb.candidates == (LabelOnlyDefinitionCandidate(label="pkgB.compute"),)
    assert len(ignored_ext_amb.dropped_locations) == 1
    ignored_ext_drop = ignored_ext_amb.dropped_locations[0]
    assert ignored_ext_drop.uri == "" and ignored_ext_drop.path is None and ignored_ext_drop.reason == "ignored_path"

    # 6. Blocked outgoing secondary external target retains verified sibling and redacts dropped target
    server.send_request.return_value = {
        "outcome": "analyzed",
        "callerId": "e_caller",
        "callerKind": "function",
        "issues": [],
        "callees": [
            {"kind": "entity", "entityId": "e_helper", "targetKind": "function"},
            {"kind": "external", "externalTarget": ignored_ext},
        ],
        "sites": [
            {
                "range": {"start": {"line": 1, "character": 4}, "end": {"line": 1, "character": 10}},
                "expression": "helper",
                "edges": [
                    {
                        "calleeId": 0,
                        "edgeKind": "direct_call",
                        "isVirtualDispatch": False,
                    },
                    {
                        "calleeId": 1,
                        "edgeKind": "direct_call",
                        "isVirtualDispatch": False,
                    },
                ],
            },
            {
                "range": {"start": {"line": 2, "character": 4}, "end": {"line": 2, "character": 9}},
                "expression": "extFn",
                "edges": [
                    {
                        "calleeId": 1,
                        "edgeKind": "direct_call",
                        "isVirtualDispatch": False,
                    }
                ],
            },
        ],
        "files": [caller_group, helper_group],
    }
    filtered_res = nav.resolve_outgoing_calls(named_caller)
    assert filtered_res.status == "partial"
    assert len(filtered_res.dropped_locations) == 2
    assert isinstance(filtered_res.sites[0], ResolvedCallSite) and len(filtered_res.sites[0].edges) == 1
    assert isinstance(filtered_res.sites[1], UnresolvedCallSite) and filtered_res.sites[1].issue == "filtered_target"
    assert "secret.m" not in filtered_res.sites[1].reason

    # Malformed outgoing ambiguity fields fail closed before admission
    valid_amb_issue = {
        "issue": "ambiguous",
        "ambiguityCodes": ["wildcard_import"],
        "candidates": [],
    }
    valid_amb_site = {
        "range": {"start": {"line": 2, "character": 4}, "end": {"line": 2, "character": 9}},
        "expression": "extFn",
        "issueId": 0,
    }
    base_outgoing = {
        "outcome": "analyzed",
        "callerId": "e_caller",
        "callerKind": "function",
        "issues": [valid_amb_issue],
        "callees": [],
        "files": [caller_group],
    }
    bad_amb_issues = [
        {**valid_amb_issue, "reason": "legacy free text"},
        {k: v for k, v in valid_amb_issue.items() if k != "ambiguityCodes"} | {"reason": "legacy free text"},
        {
            **valid_amb_issue,
            "issue": "not_found",
            "reason": "Not found.",
        },
        {**valid_amb_issue, "ambiguityCodes": []},
        {**valid_amb_issue, "ambiguityCodes": ["wildcard_import", "wildcard_import"]},
        {**valid_amb_issue, "ambiguityCodes": ["wildcard_import", "import_scope"]},
        {**valid_amb_issue, "ambiguityCodes": ["unknown"]},
    ]
    for bad_issue in bad_amb_issues:
        server.send_request.return_value = {**base_outgoing, "issues": [bad_issue], "sites": [valid_amb_site]}
        with pytest.raises(SolidLSPException, match="matlab/resolveOutgoingCalls"):
            nav.resolve_outgoing_calls(named_caller)

    # 7. Whitespace-only outgoing external candidate label raises SolidLSPException (not ValueError)
    server.send_request.return_value = {
        "outcome": "analyzed",
        "callerId": "e_caller",
        "callerKind": "function",
        "issues": [
            {
                "issue": "ambiguous",
                "ambiguityCodes": ["wildcard_import"],
                "candidates": [
                    {
                        "kind": "external",
                        "label": "   ",
                        "externalTarget": {"origin": "metadata", "qualifiedName": "MetaOnly", "kind": "class"},
                    }
                ],
            }
        ],
        "callees": [],
        "sites": [
            {
                "range": {"start": {"line": 2, "character": 4}, "end": {"line": 2, "character": 9}},
                "expression": "extFn",
                "issueId": 0,
            }
        ],
        "files": [caller_group],
    }
    with pytest.raises(SolidLSPException, match="matlab/resolveOutgoingCalls.*candidates\\[0\\]\\.label"):
        nav.resolve_outgoing_calls(named_caller)

    # 8. Unconfigured UNC/SMB external target URI never probes _match_workspace_folder / Path.resolve
    orig_match = ls._match_workspace_folder
    probed_unc: list[str] = []

    def _guard_match(abs_path: str) -> tuple[str | None, str]:
        if "unconfigured-smb-host" in abs_path.lower():
            probed_unc.append(abs_path)
            raise AssertionError(f"Unexpected filesystem probe for unconfigured UNC path: {abs_path}")
        return orig_match(abs_path)

    ls._match_workspace_folder = _guard_match  # type: ignore[method-assign]
    try:
        server.send_request.return_value = {
            "status": "external",
            "externalTarget": {
                "origin": "file",
                "qualifiedName": "remoteFn",
                "kind": "function",
                "uri": "file://unconfigured-smb-host/share/dir/remoteFn.m",
            },
            "reason": "Remote toolbox function.",
            "files": [],
        }
        unc_res = nav.resolve_definition(bound_pos)
        assert unc_res.status == "external"
        assert isinstance(unc_res.external_target, FileExternalTarget)
        assert unc_res.external_target.uri == "file://unconfigured-smb-host/share/dir/remoteFn.m"
        assert probed_unc == []
    finally:
        ls._match_workspace_folder = orig_match  # type: ignore[method-assign]


def test_matlab_partial_implementation_target(tmp_path: pathlib.Path) -> None:
    """Permit omitted target on partial implementations only with unresolved superclass evidence."""
    from solidlsp.navigation import BoundPositionTarget, MetadataExternalTarget, NavigationPosition

    ls, server, root = _setup_impl_with_status_server(tmp_path)
    base_file = root / "Base.m"
    sub_file = root / "FlakySub.m"
    base_file.write_bytes(b"classdef Base\nend\n")
    sub_file.write_bytes(b"classdef FlakySub < FlakyExt\nend\n")
    base_ent = _make_v7_class_entity("ent_base", base_file, "Base")
    sub_ent = _make_v7_class_entity("ent_sub", sub_file, "FlakySub")
    base_src = _make_closed_source_record(base_file)
    sub_src = _make_closed_source_record(sub_file)

    nav = ls.get_authoritative_navigation()
    assert nav is not None
    snap, _ = nav.capture_source_view("FlakySub.m")
    bound = BoundPositionTarget(source=snap, position=NavigationPosition(line=0, character=22))

    unresolved_diag = {
        "subclassUri": sub_file.as_uri(),
        "subclassName": "FlakySub",
        "superclassName": "FlakyExt",
        "cause": "metadata_error",
    }

    # 1. Valid targetless partial with unresolved superclass evidence
    server.send_request.return_value = {
        "outcome": "analyzed",
        "limitations": [],
        "implementationIds": [],
        "files": [],
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedSuperclasses": [unresolved_diag],
        "cycles": [],
    }
    res_targetless = nav.resolve_implementations(bound)
    assert res_targetless.coverage.status == "partial"
    assert res_targetless.coverage.coverage_causes == ("unresolved_superclasses",)
    assert res_targetless.target is None
    assert res_targetless.implementations == ()
    assert len(res_targetless.coverage.unresolved_superclasses) == 1
    diagnostic = res_targetless.coverage.unresolved_superclasses[0]
    assert (diagnostic.subclass_name, diagnostic.superclass_name) == ("FlakySub", "FlakyExt")

    # 2. Verified selected target preserved when only a dependency superclass failed
    server.send_request.return_value = {
        "outcome": "analyzed",
        "limitations": [],
        "target": {"kind": "external", "externalTarget": {"origin": "metadata", "qualifiedName": "VerifiedExt", "kind": "class"}},
        "implementationIds": ["ent_sub"],
        "files": [{"revision": sub_src, "entities": [sub_ent]}],
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedSuperclasses": [unresolved_diag],
        "cycles": [],
    }
    res_with_target = nav.resolve_implementations(bound)
    assert res_with_target.coverage.status == "partial"
    assert res_with_target.target == MetadataExternalTarget(qualified_name="VerifiedExt", kind="class")
    assert len(res_with_target.implementations) == 1

    # 3. Existing unsupported variants remain accepted (both targetless and target-verified)
    server.send_request.return_value = {
        "outcome": "unsupported",
        "reason": "Not a class.",
        "implementationIds": [],
        "files": [],
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedSuperclasses": [],
        "cycles": [],
    }
    res_unsup_none = nav.resolve_implementations(bound)
    assert res_unsup_none.coverage.status == "unsupported" and res_unsup_none.target is None

    server.send_request.return_value = {
        "outcome": "unsupported",
        "target": {"kind": "entity", "entityId": "ent_base"},
        "reason": "Private class.",
        "implementationIds": [],
        "files": [{"revision": base_src, "entities": [base_ent]}],
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedSuperclasses": [],
        "cycles": [],
    }
    res_unsup_target = nav.resolve_implementations(bound)
    assert res_unsup_target.coverage.status == "unsupported" and res_unsup_target.target is not None

    # 4. Invalid targetless shapes MUST raise SolidLSPException
    invalid_payloads: list[dict[str, Any]] = [
        # Explicit null target
        {
            "outcome": "analyzed",
            "limitations": [],
            "target": None,
            "implementationIds": [],
            "files": [],
            "failedFiles": [],
            "skippedFiles": [],
            "unresolvedSuperclasses": [unresolved_diag],
            "cycles": [],
        },
        # Complete response omitting target
        {
            "outcome": "analyzed",
            "limitations": [],
            "implementationIds": [],
            "files": [],
            "failedFiles": [],
            "skippedFiles": [],
            "unresolvedSuperclasses": [],
            "cycles": [],
        },
        # Targetless partial with implementationIds
        {
            "outcome": "analyzed",
            "limitations": [],
            "implementationIds": ["ent_sub"],
            "files": [{"revision": sub_src, "entities": [sub_ent]}],
            "failedFiles": [],
            "skippedFiles": [],
            "unresolvedSuperclasses": [unresolved_diag],
            "cycles": [],
        },
        # Targetless partial without unresolvedSuperclasses diagnostic evidence
        {
            "outcome": "analyzed",
            "limitations": ["workspace_discovery"],
            "implementationIds": [],
            "files": [],
            "failedFiles": [],
            "skippedFiles": [],
            "unresolvedSuperclasses": [],
            "cycles": [],
        },
    ]
    for bad in invalid_payloads:
        server.send_request.return_value = bad
        with pytest.raises(SolidLSPException, match="Invalid matlab/resolveImplementations response"):
            nav.resolve_implementations(bound)


def test_matlab_filename_matcher_includes_uppercase_m_and_timeout_logs_warning(
    tmp_path: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Match .m, .M, .mlx, and .mlapp files and emit a warning if MVM readiness times out."""
    matcher = LanguageServerId.MATLAB.get_source_fn_matcher()
    for relevant in ("foo.m", "FOO.M", "notebook.mlx", "app.mlapp"):
        assert matcher.is_relevant_filename(relevant), relevant
    for irrelevant in ("notes.txt", "data.mat", "model.slx"):
        assert not matcher.is_relevant_filename(irrelevant), irrelevant

    language_server, _server, _handlers = _start_mock_matlab_server(
        tmp_path,
        _valid_protocol_capabilities(textDocumentSync=2, hoverProvider={}, documentSymbolProvider={}),
    )
    assert language_server.server_ready.is_set()

    # Re-run _start_server with a zero readiness budget to verify warning-level timeout logging
    language_server.server_ready.clear()
    with (
        caplog.at_level(logging.WARNING, logger="solidlsp.language_servers.matlab_language_server"),
        patch.object(MatlabLanguageServer, "_SERVER_READY_TIMEOUT_S", 0.0),
    ):
        language_server._start_server()
    assert any("Timeout waiting for MATLAB server ready signal" in rec.message for rec in caplog.records), caplog.records

    # If the server process exits before becoming ready, startup fails fast instead of waiting out the full timeout
    language_server.server_ready.clear()
    _server.is_running.return_value = False
    with (
        patch.object(MatlabLanguageServer, "_SERVER_READY_TIMEOUT_S", 10.0),
        pytest.raises(SolidLSPException, match="terminated before becoming ready"),
    ):
        language_server._start_server()
    assert not language_server.server_ready.is_set()
