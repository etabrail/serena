"""
MATLAB language server integration using the maintained MATLAB Language Server fork.

Architecture:
    This module launches a Node.js-based MATLAB Language Server configured via
    ``ls_specific_settings.matlab.server_script`` and validates exact agreement on
    ``experimental.matlabAnalysisProtocol`` during LSP initialization. The server
    spawns a local MATLAB session to perform semantic analysis, diagnostics, and
    cross-file refactoring.

    Flow: Serena -> Node.js Maintained LSP Server -> MATLAB Process -> Code Analysis

Requirements:
    - MATLAB R2021b or later installed and licensed (``MATLAB_PATH`` or ``matlab_path``)
    - Node.js 26.0.0 or later installed on PATH
    - ``ls_specific_settings.matlab.server_script`` pointing to the built maintained server entry script
"""
# SPDX-License-Identifier: MIT

import glob
import hashlib
import json
import logging
import os
import pathlib
import platform
import re
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
import zipfile
import zlib
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, ClassVar, Final, Literal, cast
from urllib.parse import urlparse

from serena.util.file_system import is_symlink_or_junction
from solidlsp import ls_types
from solidlsp.language_servers.matlab_field_analysis import MatlabFieldAnalysisDecoder
from solidlsp.language_servers.matlab_mutation import MatlabAuthoritativeMutations
from solidlsp.language_servers.matlab_mutation_policy import MatlabMutationPolicy
from solidlsp.language_servers.matlab_navigation import MatlabAuthoritativeNavigation
from solidlsp.language_servers.matlab_sources import MatlabSourceTable
from solidlsp.language_servers.matlab_symbol_query import MatlabSymbolQuery
from solidlsp.language_servers.matlab_test_impact import MatlabAuthoritativeTestImpact
from solidlsp.ls import (
    CatalogSymbolRecord,
    DefinitionLocationsResult,
    FieldPathUsagesResult,
    ImplementationLocationsResult,
    LanguageServerDependencyProvider,
    LSPFileBuffer,
    MutationPlan,
    MutationSynced,
    MutationSyncFailure,
    ReferenceLocationsResult,
    SealedPlan,
    SolidLanguageServer,
    StalePlan,
    StructShapeResult,
    StructShapeSiteMode,
    SymbolBody,
    SymbolMatchMode,
    SymbolQuery,
    SymbolQueryNamePathSelector,
    SymbolQueryPathSegment,
    SymbolQueryQualifiedNameSelector,
    SymbolQueryResult,
    SymbolQuerySelector,
)
from solidlsp.ls_config import LanguageServerConfig
from solidlsp.ls_exceptions import SolidLSPException, StaleSymbolSourceError
from solidlsp.ls_utils import FileUtils
from solidlsp.lsp_protocol_handler.lsp_types import DocumentSymbol, SymbolInformation
from solidlsp.navigation import (
    AuthoritativeMutations,
    AuthoritativeNavigation,
    BoundPositionTarget,
    ImplementationCoverage,
    NavigationPosition,
    ReferenceCoverage,
)
from solidlsp.settings import SolidLSPSettings
from solidlsp.symbol_source import (
    SymbolSourceSnapshot,
    SymbolSourceVerifier,
    VerifiedSourceView,
)
from solidlsp.test_impact import AuthoritativeTestImpact

log = logging.getLogger(__name__)

# Environment variable for MATLAB installation path
MATLAB_PATH_ENV_VAR = "MATLAB_PATH"
MATLAB_ANALYSIS_PROTOCOL_VERSION: Final = 56
MINIMUM_NODE_MAJOR: Final = 26
DEFAULT_SERVER_ARCHIVE_ALLOWED_HOSTS: Final[tuple[str, ...]] = (
    "github.com",
    "release-assets.githubusercontent.com",
    "objects.githubusercontent.com",
)
# Pinned v56 release archive for zero-config managed downloads.
DEFAULT_SERVER_ARCHIVE_URL: str | None = (
    "https://github.com/etabrail/MATLAB-language-server/releases/download/protocol-v56.1/matlab-language-server-v56-1.3.17.tar.gz"
)
DEFAULT_SERVER_ARCHIVE_SHA256: str | None = "8060f3538cb89a9bfb4482d3c1fee48924a9e93eedba4ac8a45feefcc9689c32"


class MatlabLanguageServer(SolidLanguageServer):
    """
    MATLAB-specific instantiation of :class:`SolidLanguageServer` targeting the maintained
    MATLAB Language Server protocol (``experimental.matlabAnalysisProtocol``).

    Requirements:
        - MATLAB R2021b or later installed on the system
        - Node.js 26.0.0 or later installed on PATH
        - Either ``ls_specific_settings["matlab"]["server_script"]`` pointing to a built server
          entry script, or ``server_archive`` + ``server_archive_sha256`` pointing to a
          self-contained v56 release archive (``.tar.gz`` or ``.zip``)

    Supported entries in ``ls_specific_settings["matlab"]``:
        - ``server_script`` (optional): Absolute path to the maintained MATLAB Language Server script
          (e.g. ``/path/to/MATLAB-language-server/out/index.js``; leading ``~`` is expanded).
        - ``server_archive`` (optional): Absolute local path or ``https://`` URL to a self-contained
          v56 release archive produced by ``npm run package-release`` (mutually exclusive with
          ``server_script``).
        - ``server_archive_sha256`` (required with ``server_archive``): Expected 64-character
          hexadecimal SHA-256 digest of ``server_archive``.
        - ``server_archive_allowed_hosts`` (optional): List of allowed HTTPS hostnames when
          downloading ``server_archive`` (defaults to GitHub release hosts).
        - ``matlab_path`` (optional): Path to MATLAB installation directory (overrides ``MATLAB_PATH``
          and auto-detection; leading ``~`` is expanded).
        - ``index_workspace`` (optional, default ``True``): Boolean controlling MATLAB workspace
          indexing for cross-file analysis and mutation operations.
    """

    @dataclass(frozen=True)
    class _MatlabAnalysisProtocolSession:
        """Validated maintained MATLAB analysis protocol session."""

        PROTOCOL_KEY: ClassVar[str] = "matlabAnalysisProtocol"

        version: int
        index_workspace: bool

        @classmethod
        def client_experimental_capabilities(cls) -> dict[str, dict[str, int]]:
            return {cls.PROTOCOL_KEY: {"version": MATLAB_ANALYSIS_PROTOCOL_VERSION}}

        @classmethod
        def from_initialize_response(
            cls,
            init_response: object,
            *,
            index_workspace: bool,
        ) -> "MatlabLanguageServer._MatlabAnalysisProtocolSession":
            # validate local session flag
            if type(index_workspace) is not bool:
                raise ValueError(f"ls_specific_settings.matlab.index_workspace must be a boolean; got {index_workspace!r}")

            # validate top-level LSP initialize result shape
            if not isinstance(init_response, dict):
                raise SolidLSPException(f"Invalid MATLAB initialize response: expected object, got {type(init_response).__name__}.")
            init_dict = cast(dict[str, Any], init_response)
            raw_capabilities = init_dict.get("capabilities")
            if not isinstance(raw_capabilities, dict):
                raise SolidLSPException("Invalid MATLAB initialize response: missing 'capabilities' object.")
            capabilities = cast(dict[str, Any], raw_capabilities)

            # validate textDocumentSync (numeric Full/Incremental or TextDocumentSyncOptions object)
            sync = capabilities.get("textDocumentSync")
            sync_dict = cast(dict[str, Any], sync) if isinstance(sync, dict) else None
            valid_sync = (type(sync) is int and sync in (1, 2)) or (
                sync_dict is not None
                and type(sync_dict.get("change")) is int
                and sync_dict["change"] in (1, 2)
                and sync_dict.get("openClose") is not False
            )
            if not valid_sync:
                raise SolidLSPException(f"MATLAB language server does not advertise valid Full or Incremental textDocumentSync: {sync!r}.")

            # validate exact experimental.matlabAnalysisProtocol agreement
            raw_experimental = capabilities.get("experimental")
            if not isinstance(raw_experimental, dict) or cls.PROTOCOL_KEY not in raw_experimental:
                raise SolidLSPException(
                    f"Connected MATLAB language server does not support required experimental.{cls.PROTOCOL_KEY} "
                    f"v{MATLAB_ANALYSIS_PROTOCOL_VERSION}. Point ls_specific_settings.matlab.server_script to a built maintained server."
                )
            experimental = cast(dict[str, Any], raw_experimental)
            raw_protocol_cap = experimental[cls.PROTOCOL_KEY]
            if not isinstance(raw_protocol_cap, dict) or set(raw_protocol_cap.keys()) != {"version"}:
                raise SolidLSPException(
                    f"Connected MATLAB language server returned malformed experimental.{cls.PROTOCOL_KEY}: {raw_protocol_cap!r}; "
                    f"expected {{'version': {MATLAB_ANALYSIS_PROTOCOL_VERSION}}}."
                )
            protocol_cap = cast(dict[str, Any], raw_protocol_cap)
            version = protocol_cap.get("version")
            if type(version) is not int or version != MATLAB_ANALYSIS_PROTOCOL_VERSION:
                raise SolidLSPException(
                    f"Connected MATLAB language server returned unsupported experimental.{cls.PROTOCOL_KEY} "
                    f"version {version!r}; expected exact version {MATLAB_ANALYSIS_PROTOCOL_VERSION}."
                )

            # validate required standard LSP capabilities of the maintained contract
            if not isinstance(capabilities.get("diagnosticProvider"), dict):
                raise SolidLSPException(
                    f"Connected MATLAB language server accepted experimental.{cls.PROTOCOL_KEY} v{MATLAB_ANALYSIS_PROTOCOL_VERSION} "
                    "but did not advertise diagnosticProvider options."
                )
            hover_cap = capabilities.get("hoverProvider")
            if hover_cap is not True and not isinstance(hover_cap, dict):
                raise SolidLSPException(
                    f"Connected MATLAB language server accepted experimental.{cls.PROTOCOL_KEY} v{MATLAB_ANALYSIS_PROTOCOL_VERSION} "
                    "but did not advertise hoverProvider."
                )
            doc_sym_cap = capabilities.get("documentSymbolProvider")
            if doc_sym_cap is not True and not isinstance(doc_sym_cap, dict):
                raise SolidLSPException(
                    f"Connected MATLAB language server accepted experimental.{cls.PROTOCOL_KEY} v{MATLAB_ANALYSIS_PROTOCOL_VERSION} "
                    "but did not advertise documentSymbolProvider."
                )

            return cls(version=MATLAB_ANALYSIS_PROTOCOL_VERSION, index_workspace=index_workspace)

    @staticmethod
    def _parse_index_workspace_setting(custom_settings: SolidLSPSettings.CustomLSSettings | None) -> bool:
        """Validate and return ``index_workspace`` from MATLAB custom settings (default ``True``)."""
        if custom_settings is None:
            return True
        raw_settings = custom_settings.settings
        if not isinstance(raw_settings, dict):
            raise ValueError(f"ls_specific_settings.matlab must be a mapping; got {type(raw_settings).__name__}.")
        if "index_workspace" not in raw_settings:
            return True
        val = custom_settings.get("index_workspace")
        if type(val) is not bool:
            raise ValueError(f"ls_specific_settings.matlab.index_workspace must be a boolean; got {val!r}.")
        return val

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings):
        """
        Creates a MatlabLanguageServer instance. This class is not meant to be instantiated directly.
        Use LanguageServer.create() instead.
        """
        super().__init__(
            config,
            repository_root_path,
            None,
            "matlab",
            solidlsp_settings,
            cache_version_raw_document_symbols=3,
        )

        assert isinstance(self._dependency_provider, self.DependencyProvider)
        self._matlab_path = self._dependency_provider.get_matlab_path()

        self.server_ready = threading.Event()
        self._protocol_session: MatlabLanguageServer._MatlabAnalysisProtocolSession | None = None

    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return self.DependencyProvider(self._custom_settings, self._ls_resources_dir)

    class DependencyProvider(LanguageServerDependencyProvider):
        _ALLOWED_SETTINGS: ClassVar[frozenset[str]] = frozenset(
            {
                "server_script",
                "server_archive",
                "server_archive_sha256",
                "server_archive_allowed_hosts",
                "matlab_path",
                "index_workspace",
                "initializationOptions",
            }
        )
        _OBSOLETE_SETTINGS: ClassVar[frozenset[str]] = frozenset({"matlab_extension_version"})
        _SHA256_RE: ClassVar[re.Pattern[str]] = re.compile(r"^[0-9a-fA-F]{64}$")
        _VERIFIED_MARKER: ClassVar[str] = ".verified.json"
        _MAX_ARCHIVE_EXTRACTED_BYTES: ClassVar[int] = 256 * 1024 * 1024
        _MAX_ARCHIVE_MEMBERS: ClassVar[int] = 10_000

        def __init__(self, custom_settings: SolidLSPSettings.CustomLSSettings, ls_resources_dir: str):
            super().__init__(custom_settings, ls_resources_dir)
            self._matlab_path: str | None = None

        @classmethod
        def _validate_sha256(cls, raw_sha256: object, setting_name: str = "server_archive_sha256") -> str:
            if not isinstance(raw_sha256, str) or not cls._SHA256_RE.fullmatch(raw_sha256.strip()):
                raise ValueError(
                    f"ls_specific_settings.matlab.{setting_name} must be a 64-character hexadecimal SHA-256 digest; got {raw_sha256!r}."
                )
            return raw_sha256.strip().lower()

        @staticmethod
        def _validate_allowed_hosts(raw_hosts: object) -> tuple[str, ...]:
            if raw_hosts is None:
                return DEFAULT_SERVER_ARCHIVE_ALLOWED_HOSTS
            if isinstance(raw_hosts, str | bytes) or not isinstance(raw_hosts, Sequence) or len(raw_hosts) == 0:
                raise ValueError(
                    f"ls_specific_settings.matlab.server_archive_allowed_hosts must be a non-empty list of hostnames; got {raw_hosts!r}."
                )
            hosts: list[str] = []
            for host in raw_hosts:
                if not isinstance(host, str) or not host.strip():
                    raise ValueError(
                        "ls_specific_settings.matlab.server_archive_allowed_hosts must be a non-empty list of hostnames; "
                        f"got {raw_hosts!r}."
                    )
                hosts.append(host.strip().lower())
            return tuple(hosts)

        @staticmethod
        def _detect_archive_kind(path_or_url_path: str) -> Literal["gztar", "zip"]:
            lower = path_or_url_path.lower()
            if lower.endswith((".tar.gz", ".tgz")):
                return "gztar"
            if lower.endswith(".zip"):
                return "zip"
            raise ValueError(
                f"Unsupported MATLAB server archive format for {path_or_url_path!r}; expected a .tar.gz, .tgz, or .zip archive."
            )

        @staticmethod
        def _resolve_contained_path(root: pathlib.Path, rel_path: str) -> pathlib.Path:
            # reject absolute paths, NUL bytes, Windows drive/stream colons, backslashes, and parent traversal
            normalized = rel_path.replace("\\", "/")
            if not normalized or normalized.startswith("/") or "\x00" in normalized or ":" in normalized:
                raise SolidLSPException(f"Unsafe archive member path: {rel_path!r}")
            parts = [part for part in normalized.split("/") if part not in ("", ".")]
            if not parts or any(part == ".." for part in parts):
                raise SolidLSPException(f"Unsafe archive member path: {rel_path!r}")
            resolved_root = root.resolve()
            target = (resolved_root / pathlib.PurePosixPath(*parts)).resolve()
            if target != resolved_root and resolved_root not in target.parents:
                raise SolidLSPException(f"Archive member escapes extraction root: {rel_path!r}")
            return target

        @classmethod
        def _copy_bounded(cls, src: Any, out_file: Any, total_written: int, member_name: str) -> int:
            while True:
                chunk = src.read(65536)
                if not chunk:
                    return total_written
                total_written += len(chunk)
                if total_written > cls._MAX_ARCHIVE_EXTRACTED_BYTES:
                    raise SolidLSPException(
                        f"MATLAB server archive exceeds maximum uncompressed size of "
                        f"{cls._MAX_ARCHIVE_EXTRACTED_BYTES} bytes while extracting {member_name!r}."
                    )
                out_file.write(chunk)

        @classmethod
        def _extract_archive_strict(
            cls, archive_path: pathlib.Path, target_dir: pathlib.Path, archive_kind: Literal["gztar", "zip"]
        ) -> None:
            """Extract only regular files and directories, rejecting symlinks, special files, duplicates, and traversal."""
            total_written = 0
            member_count = 0
            seen_files: set[str] = set()
            seen_dirs: set[str] = set()
            try:
                if archive_kind == "gztar":
                    with tarfile.open(archive_path, "r:gz") as tar_ref:
                        for member in tar_ref.getmembers():
                            member_count += 1
                            if member_count > cls._MAX_ARCHIVE_MEMBERS:
                                raise SolidLSPException(
                                    f"MATLAB server archive exceeds maximum member count of {cls._MAX_ARCHIVE_MEMBERS}."
                                )
                            if not (member.isfile() or member.isdir()):
                                raise SolidLSPException(f"Refusing non-regular tar entry {member.name!r} (type={member.type!r}).")
                            if member.isdir() and member.name.strip("./") == "":
                                continue
                            dest = cls._resolve_contained_path(target_dir, member.name)
                            dest_key = os.path.normcase(str(dest))
                            if member.isdir():
                                if dest_key in seen_files or (dest.exists() and not dest.is_dir()):
                                    raise SolidLSPException(f"Refusing archive directory colliding with file {member.name!r}.")
                                seen_dirs.add(dest_key)
                                dest.mkdir(parents=True, exist_ok=True)
                            else:
                                if dest_key in seen_files:
                                    raise SolidLSPException(f"Refusing duplicate archive file entry {member.name!r}.")
                                if dest_key in seen_dirs or dest.is_dir():
                                    raise SolidLSPException(f"Refusing archive file colliding with directory {member.name!r}.")
                                seen_files.add(dest_key)
                                dest.parent.mkdir(parents=True, exist_ok=True)
                                src = tar_ref.extractfile(member)
                                if src is None:
                                    raise SolidLSPException(f"Could not read tar entry {member.name!r}.")
                                with src, open(dest, "wb") as out_file:
                                    total_written = cls._copy_bounded(src, out_file, total_written, member.name)
                    return

                with zipfile.ZipFile(archive_path, "r") as zip_ref:
                    for info in zip_ref.infolist():
                        member_count += 1
                        if member_count > cls._MAX_ARCHIVE_MEMBERS:
                            raise SolidLSPException(f"MATLAB server archive exceeds maximum member count of {cls._MAX_ARCHIVE_MEMBERS}.")
                        mode = (info.external_attr >> 16) & 0o170000
                        if mode == 0o120000:
                            raise SolidLSPException(f"Refusing symlink zip entry {info.filename!r}.")
                        if mode != 0 and mode not in (0o100000, 0o040000):
                            raise SolidLSPException(f"Refusing non-regular zip entry {info.filename!r} (mode={oct(mode)}).")
                        if info.is_dir():
                            if info.filename.strip("./") == "":
                                continue
                            dest = cls._resolve_contained_path(target_dir, info.filename)
                            dest_key = os.path.normcase(str(dest))
                            if dest_key in seen_files or (dest.exists() and not dest.is_dir()):
                                raise SolidLSPException(f"Refusing archive directory colliding with file {info.filename!r}.")
                            seen_dirs.add(dest_key)
                            dest.mkdir(parents=True, exist_ok=True)
                            continue
                        dest = cls._resolve_contained_path(target_dir, info.filename)
                        dest_key = os.path.normcase(str(dest))
                        if dest_key in seen_files:
                            raise SolidLSPException(f"Refusing duplicate archive file entry {info.filename!r}.")
                        if dest_key in seen_dirs or dest.is_dir():
                            raise SolidLSPException(f"Refusing archive file colliding with directory {info.filename!r}.")
                        seen_files.add(dest_key)
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        with zip_ref.open(info, "r") as src, open(dest, "wb") as out_file:
                            total_written = cls._copy_bounded(src, out_file, total_written, info.filename)
            except SolidLSPException:
                raise
            except (tarfile.TarError, zipfile.BadZipFile, zlib.error, EOFError, OSError) as exc:
                raise SolidLSPException(f"Failed to extract MATLAB server archive '{archive_path}': {exc}") from exc

        @classmethod
        def _validate_extracted_layout(cls, root: pathlib.Path) -> pathlib.Path:
            """Verify release-manifest.json protocol v56 agreement and required runtime files."""
            manifest_path = root / "release-manifest.json"
            if not manifest_path.is_file():
                raise SolidLSPException(f"MATLAB server archive is missing required release-manifest.json at {manifest_path}.")
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise SolidLSPException(f"Malformed MATLAB release-manifest.json at {manifest_path}: {exc}") from exc
            if not isinstance(manifest, dict):
                raise SolidLSPException("MATLAB release-manifest.json must contain a JSON object.")

            protocol_version = manifest.get("protocolVersion")
            if type(protocol_version) is not int or protocol_version != MATLAB_ANALYSIS_PROTOCOL_VERSION:
                raise SolidLSPException(
                    f"MATLAB server archive implements protocol version {protocol_version!r}; "
                    f"Serena requires exact version {MATLAB_ANALYSIS_PROTOCOL_VERSION}."
                )

            raw_entry = manifest.get("entryScript", "out/index.js")
            if not isinstance(raw_entry, str) or not raw_entry.strip():
                raise SolidLSPException(f"MATLAB release-manifest.json has invalid entryScript: {raw_entry!r}.")
            entry_path = cls._resolve_contained_path(root, raw_entry)
            if not entry_path.is_file():
                raise SolidLSPException(f"MATLAB server archive is missing entry script {raw_entry!r} at {entry_path}.")

            matlab_init = cls._resolve_contained_path(root, "matlab/initmatlabls.m")
            if not matlab_init.is_file():
                raise SolidLSPException(f"MATLAB server archive is missing MATLAB runtime helpers at {matlab_init}.")

            # verify declared external runtime packages (e.g. chokidar) were bundled into node_modules
            raw_externals = manifest.get("externals")
            if raw_externals is not None:
                if not isinstance(raw_externals, list) or not all(isinstance(ext, str) and ext.strip() for ext in raw_externals):
                    raise SolidLSPException(f"MATLAB release-manifest.json has invalid externals list: {raw_externals!r}.")
                for ext in raw_externals:
                    ext_pkg = cls._resolve_contained_path(root, f"node_modules/{ext.strip()}/package.json")
                    if not ext_pkg.is_file():
                        raise SolidLSPException(f"MATLAB server archive is missing required external runtime package {ext!r} at {ext_pkg}.")
            return entry_path

        @classmethod
        def _validated_installed_entry(cls, install_dir: pathlib.Path, expected_sha256: str) -> pathlib.Path | None:
            marker_path = install_dir / cls._VERIFIED_MARKER
            if not marker_path.is_file():
                return None
            try:
                marker = json.loads(marker_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                return None
            if (
                not isinstance(marker, dict)
                or marker.get("archive_sha256") != expected_sha256
                or marker.get("protocol_version") != MATLAB_ANALYSIS_PROTOCOL_VERSION
            ):
                return None
            try:
                return cls._validate_extracted_layout(install_dir)
            except SolidLSPException:
                return None

        def _resolve_verified_server_archive(
            self,
            raw_archive: object,
            raw_sha256: object,
            raw_allowed_hosts: object,
        ) -> str:
            """Verify, install if needed, and return the entry script from a self-contained v56 server archive."""
            if not isinstance(raw_archive, str) or not raw_archive.strip():
                raise ValueError(
                    f"ls_specific_settings.matlab.server_archive must be a non-empty path or https:// URL; got {raw_archive!r}."
                )
            archive_source = raw_archive.strip()
            expected_sha256 = self._validate_sha256(raw_sha256)
            allowed_hosts = self._validate_allowed_hosts(raw_allowed_hosts)

            parsed_url = urlparse(archive_source)
            is_url = parsed_url.scheme != "" and not (len(parsed_url.scheme) == 1 and archive_source[1:2] == ":")
            local_archive_path: pathlib.Path | None = None
            if is_url:
                if parsed_url.scheme.lower() != "https" or not parsed_url.hostname:
                    raise ValueError(
                        f"ls_specific_settings.matlab.server_archive URL must use https:// with a valid host; got {archive_source!r}."
                    )
                archive_kind = self._detect_archive_kind(parsed_url.path)
            else:
                expanded = os.path.expanduser(archive_source)
                if not os.path.isabs(expanded):
                    raise ValueError(
                        f"ls_specific_settings.matlab.server_archive local path must be absolute; got relative path {archive_source!r}."
                    )
                local_archive_path = pathlib.Path(os.path.normpath(expanded))
                if not local_archive_path.is_file():
                    raise ValueError(f"Configured MATLAB server archive does not exist or is not a file: {local_archive_path}")
                archive_kind = self._detect_archive_kind(local_archive_path.name)

            releases_dir = pathlib.Path(self._ls_resources_dir) / "releases"
            install_dir = releases_dir / f"v{MATLAB_ANALYSIS_PROTOCOL_VERSION}-{expected_sha256[:24]}"
            if is_symlink_or_junction(str(install_dir)):
                raise SolidLSPException(f"Refusing symlink or junction at MATLAB archive install directory: {install_dir}")
            existing_entry = self._validated_installed_entry(install_dir, expected_sha256)
            if existing_entry is not None:
                return str(existing_entry)

            releases_dir.mkdir(parents=True, exist_ok=True)
            staging_dir = pathlib.Path(tempfile.mkdtemp(prefix=f".staging-{expected_sha256[:12]}-", dir=str(releases_dir)))
            download_tmp_dir: pathlib.Path | None = None
            try:
                if is_url:
                    download_tmp_dir = pathlib.Path(tempfile.mkdtemp(prefix="matlab_archive_dl_"))
                    downloaded_file = download_tmp_dir / ("archive.tar.gz" if archive_kind == "gztar" else "archive.zip")
                    log.info("Downloading verified MATLAB Language Server archive from %s ...", archive_source)
                    FileUtils.download_file_verified(
                        archive_source,
                        str(downloaded_file),
                        expected_sha256=expected_sha256,
                        allowed_hosts=allowed_hosts,
                        max_bytes=self._MAX_ARCHIVE_EXTRACTED_BYTES,
                    )
                    archive_to_extract = downloaded_file
                else:
                    assert local_archive_path is not None
                    actual_sha256 = FileUtils.calculate_sha256(str(local_archive_path))
                    if actual_sha256.lower() != expected_sha256:
                        raise SolidLSPException(
                            f"Checksum verification failed for MATLAB server archive '{local_archive_path}': "
                            f"expected {expected_sha256}, got {actual_sha256}."
                        )
                    archive_to_extract = local_archive_path

                self._extract_archive_strict(archive_to_extract, staging_dir, archive_kind)
                self._validate_extracted_layout(staging_dir)
                marker_payload = {
                    "archive_sha256": expected_sha256,
                    "protocol_version": MATLAB_ANALYSIS_PROTOCOL_VERSION,
                    "source": archive_source,
                }
                (staging_dir / self._VERIFIED_MARKER).write_text(json.dumps(marker_payload, indent=2) + "\n", encoding="utf-8")

                # promote staging directory atomically, tolerating concurrent installation of the same archive
                if is_symlink_or_junction(str(install_dir)):
                    raise SolidLSPException(f"Refusing symlink or junction at MATLAB archive install directory: {install_dir}")
                if install_dir.exists():
                    winner_entry = self._validated_installed_entry(install_dir, expected_sha256)
                    if winner_entry is not None:
                        return str(winner_entry)
                    shutil.rmtree(install_dir)
                try:
                    staging_dir.rename(install_dir)
                except OSError:
                    winner_entry = self._validated_installed_entry(install_dir, expected_sha256)
                    if winner_entry is not None:
                        return str(winner_entry)
                    raise
                installed_entry = self._validate_extracted_layout(install_dir)
                log.info("Installed verified MATLAB Language Server v%d at %s", MATLAB_ANALYSIS_PROTOCOL_VERSION, install_dir)
                return str(installed_entry)
            finally:
                if staging_dir.exists():
                    shutil.rmtree(staging_dir, ignore_errors=True)
                if download_tmp_dir is not None and download_tmp_dir.exists():
                    shutil.rmtree(download_tmp_dir, ignore_errors=True)

        def _validate_and_resolve_server_script(self) -> str:
            """Validate MATLAB settings and return the normalized absolute ``server_script`` path."""
            raw_settings = self._custom_settings.settings
            if not isinstance(raw_settings, dict):
                raise ValueError(f"ls_specific_settings.matlab must be a mapping; got {type(raw_settings).__name__}.")

            # reject obsolete settings before checking missing required settings
            for obsolete_key in sorted(self._OBSOLETE_SETTINGS):
                if obsolete_key in raw_settings:
                    raise ValueError(
                        f"Obsolete MATLAB setting '{obsolete_key}' is not supported. "
                        "Configure 'ls_specific_settings.matlab.server_script' to the built maintained "
                        "MATLAB Language Server entry script (e.g. out/index.js)."
                    )

            # reject unrecognized keys
            unknown_keys = sorted(set(raw_settings.keys()) - self._ALLOWED_SETTINGS)
            if unknown_keys:
                raise ValueError(
                    f"Unsupported MATLAB setting(s) in ls_specific_settings.matlab: {', '.join(unknown_keys)}. "
                    "Supported settings: server_script, server_archive, server_archive_sha256, "
                    "server_archive_allowed_hosts, matlab_path, index_workspace."
                )

            # validate optional settings eagerly
            MatlabLanguageServer._parse_index_workspace_setting(self._custom_settings)
            if "initializationOptions" in raw_settings and raw_settings["initializationOptions"] is not None:
                if not isinstance(raw_settings["initializationOptions"], dict):
                    raise ValueError(
                        "ls_specific_settings.matlab.initializationOptions must be a mapping; "
                        f"got {type(raw_settings['initializationOptions']).__name__}."
                    )
            if "matlab_path" in raw_settings and raw_settings["matlab_path"] is not None:
                raw_matlab_path = raw_settings["matlab_path"]
                if not isinstance(raw_matlab_path, str) or not raw_matlab_path.strip():
                    raise ValueError(f"ls_specific_settings.matlab.matlab_path must be a non-empty string path; got {raw_matlab_path!r}.")

            has_server_script = raw_settings.get("server_script") is not None
            has_server_archive = raw_settings.get("server_archive") is not None
            has_archive_options = (
                raw_settings.get("server_archive_sha256") is not None or raw_settings.get("server_archive_allowed_hosts") is not None
            )
            if has_server_script and (has_server_archive or has_archive_options):
                raise ValueError(
                    "Configure either 'ls_specific_settings.matlab.server_script' or "
                    "'ls_specific_settings.matlab.server_archive' (with 'server_archive_sha256'), not both."
                )

            if has_server_archive:
                return self._resolve_verified_server_archive(
                    raw_settings["server_archive"],
                    raw_settings.get("server_archive_sha256"),
                    raw_settings.get("server_archive_allowed_hosts"),
                )

            if not has_server_script and DEFAULT_SERVER_ARCHIVE_URL is not None and DEFAULT_SERVER_ARCHIVE_SHA256 is not None:
                return self._resolve_verified_server_archive(
                    DEFAULT_SERVER_ARCHIVE_URL,
                    DEFAULT_SERVER_ARCHIVE_SHA256,
                    raw_settings.get("server_archive_allowed_hosts"),
                )

            # validate required server_script path
            raw_script = self._custom_settings.get("server_script")
            if not isinstance(raw_script, str) or not raw_script.strip():
                raise ValueError(
                    "MATLAB language server requires 'ls_specific_settings.matlab.server_script' (or "
                    "'server_archive' + 'server_archive_sha256') in ~/.serena/serena_config.yml "
                    "(or .serena/project.yml) pointing to a MATLAB Language Server build supporting "
                    f"Analysis Protocol v{MATLAB_ANALYSIS_PROTOCOL_VERSION} "
                    "(run `npm run package` in the MATLAB-language-server checkout for out/index.js, "
                    "or `npm run package-release` for a self-contained archive). "
                    "See docs/03-special-guides/matlab_quickstart.md for setup instructions."
                )
            expanded_script = os.path.expanduser(raw_script)
            if not os.path.isabs(expanded_script):
                raise ValueError(f"ls_specific_settings.matlab.server_script must be an absolute path; got relative path {raw_script!r}.")
            normalized_script = os.path.normpath(expanded_script)
            if not os.path.exists(normalized_script):
                raise ValueError(f"Configured MATLAB language server script does not exist: {normalized_script}")
            if not os.path.isfile(normalized_script):
                raise ValueError(
                    f"Configured MATLAB language server script must be a file (e.g. out/index.js), not a directory: {normalized_script}"
                )
            return normalized_script

        @staticmethod
        def _find_matlab_installation() -> str:
            """
            Find MATLAB installation path.

            Search order:
                1. MATLAB_PATH environment variable
                2. ``matlab`` executable on PATH
                3. Common installation locations based on platform

            Returns:
                Path to MATLAB installation directory.

            Raises:
                RuntimeError: If MATLAB installation is not found.

            """
            # Check environment variable first
            matlab_path = os.environ.get(MATLAB_PATH_ENV_VAR)
            if matlab_path and os.path.isdir(matlab_path):
                log.info(f"Using MATLAB from environment variable {MATLAB_PATH_ENV_VAR}: {matlab_path}")
                return matlab_path

            matlab_exe = shutil.which("matlab")
            if matlab_exe is not None:
                install_dir = os.path.dirname(os.path.dirname(os.path.realpath(matlab_exe)))
                if os.path.isdir(install_dir):
                    log.info(f"Found MATLAB installation via PATH: {install_dir}")
                    return install_dir

            system = platform.system()

            if system == "Darwin":  # macOS
                # Check common macOS locations
                search_patterns = [
                    "/Applications/MATLAB_*.app",
                    "/Volumes/*/Applications/MATLAB_*.app",
                    os.path.expanduser("~/Applications/MATLAB_*.app"),
                ]
                for pattern in search_patterns:
                    matches = sorted(glob.glob(pattern), reverse=True)  # Newest version first
                    for match in matches:
                        if os.path.isdir(match):
                            log.info(f"Found MATLAB installation: {match}")
                            return match

            elif system == "Windows":
                # Check common Windows locations
                search_patterns = [
                    "C:\\Program Files\\MATLAB\\R*",
                    "C:\\Program Files (x86)\\MATLAB\\R*",
                ]
                for pattern in search_patterns:
                    matches = sorted(glob.glob(pattern), reverse=True)
                    for match in matches:
                        if os.path.isdir(match):
                            log.info(f"Found MATLAB installation: {match}")
                            return match

            elif system == "Linux":
                # Check common Linux locations
                search_patterns = [
                    "/usr/local/MATLAB/R*",
                    "/opt/MATLAB/R*",
                    os.path.expanduser("~/MATLAB/R*"),
                ]
                for pattern in search_patterns:
                    matches = sorted(glob.glob(pattern), reverse=True)
                    for match in matches:
                        if os.path.isdir(match):
                            log.info(f"Found MATLAB installation: {match}")
                            return match

            raise RuntimeError(
                f"MATLAB installation not found. Set the {MATLAB_PATH_ENV_VAR} environment variable "
                "to your MATLAB installation directory (e.g., /Applications/MATLAB_R2024b.app on macOS, "
                "C:\\Program Files\\MATLAB\\R2024b on Windows, or /usr/local/MATLAB/R2024b on Linux)."
            )

        def get_matlab_path(self) -> str:
            """Get MATLAB path from settings or auto-detect."""
            if self._matlab_path is not None:
                return self._matlab_path

            raw_matlab_path = self._custom_settings.get("matlab_path")
            if raw_matlab_path is not None:
                if not isinstance(raw_matlab_path, str) or not raw_matlab_path.strip():
                    raise ValueError(f"ls_specific_settings.matlab.matlab_path must be a non-empty string path; got {raw_matlab_path!r}.")
                matlab_path = os.path.normpath(os.path.expanduser(raw_matlab_path))
            else:
                matlab_path = self._find_matlab_installation()

            # Verify MATLAB path exists
            if not os.path.isdir(matlab_path):
                raise RuntimeError(f"MATLAB installation directory does not exist: {matlab_path}")

            log.info(f"Using MATLAB installation: {matlab_path}")

            self._matlab_path = matlab_path
            return matlab_path

        def create_launch_command(self) -> list[str]:
            # validate server configuration before checking external runtime binaries
            server_script = self._validate_and_resolve_server_script()

            # verify node is installed and meets the minimum supported runtime
            node_path = shutil.which("node")
            if node_path is None:
                raise RuntimeError("Node.js is not installed or isn't in PATH. Please install Node.js and try again.")
            self._check_node_version(node_path)

            log.info(
                "MATLAB launch %s",
                json.dumps(
                    {
                        "module": str(pathlib.Path(__file__).resolve()),
                        "node": node_path,
                        "server": server_script,
                        "requested": MATLAB_ANALYSIS_PROTOCOL_VERSION,
                    }
                ),
            )
            return [node_path, server_script, "--stdio"]

        @staticmethod
        def _check_node_version(node_path: str) -> None:
            """Fail fast before spawning the language server if Node.js is older than the supported floor."""
            try:
                result = subprocess.run(
                    [node_path, "--version"],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=True,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                raise RuntimeError(f"Failed to determine Node.js version from '{node_path}': {exc}") from exc

            version_text = result.stdout.strip()
            match = re.fullmatch(r"v?(\d+)\.\d+\.\d+(?:[-+].*)?", version_text)
            if match is None or int(match.group(1)) < MINIMUM_NODE_MAJOR:
                raise RuntimeError(
                    f"MATLAB language server requires Node.js >= {MINIMUM_NODE_MAJOR}.0.0 "
                    f"(found '{version_text or 'unknown'}' at {node_path}). Please upgrade Node.js."
                )

        def create_launch_command_env(self) -> dict[str, str]:
            return {
                "MATLAB_INSTALL_PATH": self.get_matlab_path(),
            }

    def _create_base_initialize_params(self) -> dict:
        """Return the initialize params for the MATLAB Language Server."""
        initialize_params = {
            "locale": "en",
            "capabilities": {
                "textDocument": {
                    "synchronization": {"didSave": True, "dynamicRegistration": True},
                    "completion": {
                        "dynamicRegistration": True,
                        "completionItem": {"snippetSupport": True},
                    },
                    "definition": {"dynamicRegistration": True},
                    "implementation": {"dynamicRegistration": True},
                    "references": {"dynamicRegistration": True},
                    "typeHierarchy": {"dynamicRegistration": True},
                    "documentSymbol": {
                        "dynamicRegistration": True,
                        "hierarchicalDocumentSymbolSupport": True,
                        "symbolKind": {"valueSet": list(range(1, 27))},
                    },
                    "hover": {"dynamicRegistration": True, "contentFormat": ["markdown", "plaintext"]},
                    "signatureHelp": {"dynamicRegistration": True},
                    "codeAction": {
                        "dynamicRegistration": True,
                        "codeActionLiteralSupport": {
                            "codeActionKind": {
                                "valueSet": [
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
                            }
                        },
                        "disabledSupport": True,
                        "dataSupport": True,
                        "resolveSupport": {"properties": ["edit"]},
                        "honorsChangeAnnotations": True,
                    },
                    "formatting": {"dynamicRegistration": True},
                    "rangeFormatting": {"dynamicRegistration": True},
                    "rename": {"dynamicRegistration": True, "prepareSupport": True},
                    "diagnostic": {"dynamicRegistration": False, "relatedDocumentSupport": False},
                    "publishDiagnostics": {"relatedInformation": True},
                },
                "workspace": {
                    "workspaceFolders": True,
                    "configuration": True,
                    "didChangeConfiguration": {"dynamicRegistration": True},
                    "didChangeWatchedFiles": {"dynamicRegistration": True},
                    "symbol": {"dynamicRegistration": True},
                    "workspaceEdit": {
                        "documentChanges": True,
                        "resourceOperations": ["delete", "rename"],
                        "failureHandling": "transactional",
                    },
                },
                "general": {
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
                    },
                },
                "experimental": self._MatlabAnalysisProtocolSession.client_experimental_capabilities(),
            },
        }
        return initialize_params

    def _require_protocol_session(self) -> _MatlabAnalysisProtocolSession:
        """Return the active validated protocol session or raise if the server is not ready."""
        if not self.server_started:
            raise SolidLSPException("Language Server not started")
        session = getattr(self, "_protocol_session", None)
        if session is None:
            raise SolidLSPException("MATLAB analysis protocol session is not ready.")
        return session

    def _is_pull_diagnostics_authoritative(self) -> bool:
        """Pull diagnostics from the maintained MATLAB server are authoritative on their own."""
        return True

    def strips_utf8_bom_in_document_positions(self) -> bool:
        """MATLAB LS strips leading UTF-8 BOMs when normalizing MATLAB source text."""
        return True

    def _is_index_workspace_enabled(self) -> bool:
        """Whether workspace indexing is enabled on the active MATLAB protocol session."""
        session = getattr(self, "_protocol_session", None)
        return session is not None and session.index_workspace

    @classmethod
    def supports_implementation_request(cls) -> bool:
        return True

    def supports_implementation_request_for_server(self) -> bool:
        """Implementation lookup requires enabled workspace indexing on the active MATLAB session."""
        return self._is_index_workspace_enabled()

    def supports_class_implementation_request(self) -> bool:
        """MATLAB natively resolves class subclasses via authoritative implementation analysis."""
        return True

    @classmethod
    def supports_type_hierarchy_request(cls) -> bool:
        return True

    def supports_type_hierarchy_request_for_server(self) -> bool:
        """Type hierarchy lookup requires enabled workspace indexing on the active MATLAB session."""
        return self._is_index_workspace_enabled()

    def _is_type_hierarchy_enabled_for_session(self) -> bool:
        """Gate type hierarchy dispatch on workspace indexing for MATLAB sessions."""
        return self._is_index_workspace_enabled()

    def get_unsupported_implementation_reason(self) -> str:
        if getattr(self, "_protocol_session", None) is None:
            return "MATLAB analysis protocol session is not ready."
        return "MATLAB workspace indexing (index_workspace) is disabled; find_implementations is unavailable."

    def get_unsupported_type_hierarchy_reason(self) -> str:
        if getattr(self, "_protocol_session", None) is None:
            return "MATLAB analysis protocol session is not ready."
        return "MATLAB workspace indexing (index_workspace) is disabled; find_type_hierarchy is unavailable."

    def supports_struct_shape_for_server(self) -> bool:
        """Struct shape lookup requires enabled workspace indexing on the active MATLAB session."""
        return self._is_index_workspace_enabled()

    def get_unsupported_struct_shape_reason(self) -> str:
        if getattr(self, "_protocol_session", None) is None:
            return "MATLAB analysis protocol session is not ready."
        return "MATLAB workspace indexing (index_workspace) is disabled; get_struct_shape is unavailable."

    def supports_authoritative_symbol_query(self) -> bool:
        """Whether this MATLAB server session owns authoritative symbol catalog queries."""
        return self.server_started and getattr(self, "_protocol_session", None) is not None

    def _get_ordered_ignored_paths(self) -> list[str]:
        """Return ordered repository-root-relative ignore patterns for MLS workspace discovery."""
        config = getattr(self, "config", None)
        ignored_paths = getattr(config, "ignored_paths", None) if config is not None else None
        if not ignored_paths:
            return []
        return [str(pattern) for pattern in ignored_paths]

    def supports_reference_diagnostics(self) -> bool:
        """Reference-wide diagnostics require enabled workspace indexing on the active MATLAB session."""
        return self._is_index_workspace_enabled()

    def include_file_and_section_reference_diagnostics(self) -> bool:
        """Retain MATLAB plain script (File) and %% section (Module) callers during reference diagnostics."""
        return True

    def _get_wait_time_for_cross_file_referencing(self) -> float:
        """Maintained MATLAB protocol provides explicit indexing barriers without startup sleep."""
        return 0.0

    def get_authoritative_mutations(self) -> AuthoritativeMutations:
        """Return the source-bound MATLAB mutation planner for an active session."""
        return MatlabAuthoritativeMutations(self, self._get_matlab_navigation())

    def get_authoritative_navigation(self) -> AuthoritativeNavigation:
        """Return the MATLAB navigation provider for an active session."""
        return self._get_matlab_navigation()

    def get_authoritative_test_impact(self) -> AuthoritativeTestImpact:
        """Return the MATLAB server-owned test-impact provider for an active session."""
        self._require_protocol_session()
        provider = getattr(self, "_authoritative_test_impact", None)
        if provider is None:
            provider = MatlabAuthoritativeTestImpact(self, self._get_matlab_navigation())
            self._authoritative_test_impact = provider
        return provider

    def _get_matlab_navigation(self) -> MatlabAuthoritativeNavigation:
        self._require_protocol_session()
        nav = getattr(self, "_authoritative_navigation", None)
        if nav is None:
            nav = MatlabAuthoritativeNavigation(self)
            self._authoritative_navigation = nav
        return nav

    def request_definition(self, relative_file_path: str, line: int, column: int) -> list[ls_types.Location]:
        return self.request_definition_with_status(relative_file_path, line, column).locations

    def request_definition_with_status(self, relative_file_path: str, line: int, column: int) -> DefinitionLocationsResult:
        nav = self.get_authoritative_navigation()
        snapshot, _view = nav.capture_source_view(relative_file_path)
        bound_target = BoundPositionTarget(
            source=snapshot,
            position=NavigationPosition(line=line, character=column),
        )
        auth_result = nav.resolve_definition(bound_target, include_body=False)

        locations: list[ls_types.Location] = [
            ls_types.Location(
                uri=decl.uri,
                range=decl.selection_range.to_lsp_range(),
                absolutePath=decl.absolute_path,
                relativePath=decl.relative_path,
            )
            for decl in auth_result.declarations
        ]
        ext = self._external_definition_target_from_authoritative(auth_result.external_target)
        candidates = self._definition_candidates_from_authoritative(auth_result.candidates)
        return DefinitionLocationsResult(
            locations=locations,
            status=auth_result.status,
            reason=auth_result.reason,
            external_target=ext,
            candidates=candidates,
            dropped_locations=list(auth_result.dropped_locations),
        )

    def request_references(self, relative_file_path: str, line: int, column: int) -> list[ls_types.Location]:
        return self.request_references_with_status(relative_file_path, line, column).locations

    @staticmethod
    def disabled_reference_coverage() -> ReferenceCoverage:
        """Explain why reference search cannot run without workspace indexing."""
        return ReferenceCoverage(
            status="unsupported",
            reason="MATLAB workspace indexing (index_workspace) is disabled; cross-file reference search is unavailable.",
        )

    def request_references_with_status(self, relative_file_path: str, line: int, column: int) -> ReferenceLocationsResult:
        session = self._require_protocol_session()
        if not session.index_workspace:
            return ReferenceLocationsResult(locations=[], coverage=self.disabled_reference_coverage())

        nav = self.get_authoritative_navigation()
        snapshot, _view = nav.capture_source_view(relative_file_path)
        auth_result = nav.resolve_references(
            BoundPositionTarget(source=snapshot, position=NavigationPosition(line=line, character=column)),
            include_declaration=False,
            include_imports=True,
            include_body=False,
        )
        locations = [
            ls_types.Location(
                uri=occ.uri,
                range=occ.range.to_lsp_range(),
                absolutePath=occ.absolute_path,
                relativePath=occ.relative_path,
            )
            for occ in auth_result.occurrences
        ]
        return ReferenceLocationsResult(locations=locations, coverage=auth_result.coverage)

    def request_implementation_with_status(self, relative_file_path: str, line: int, column: int) -> ImplementationLocationsResult:
        session = self._require_protocol_session()
        if not session.index_workspace:
            return ImplementationLocationsResult(
                locations=[],
                coverage=ImplementationCoverage(unsupported_reason=self.get_unsupported_implementation_reason()),
            )

        nav = self.get_authoritative_navigation()
        snapshot, _view = nav.capture_source_view(relative_file_path)
        auth_result = nav.resolve_implementations(
            BoundPositionTarget(source=snapshot, position=NavigationPosition(line=line, character=column)),
            include_body=False,
        )
        locations = [
            ls_types.Location(
                uri=ent.uri,
                range=ent.selection_range.to_lsp_range(),
                absolutePath=ent.absolute_path,
                relativePath=ent.relative_path,
            )
            for ent in auth_result.implementations
        ]
        return ImplementationLocationsResult(locations=locations, coverage=auth_result.coverage)

    def _encode_field_target(self, target: BoundPositionTarget) -> dict[str, Any]:
        if not isinstance(target, BoundPositionTarget):
            raise TypeError("MATLAB field analysis requires a bound position.")
        return self._get_matlab_navigation().encode_bound_target(target)

    def request_field_path_usages_with_status(
        self, target: BoundPositionTarget, *, include_snippets: bool = False
    ) -> FieldPathUsagesResult:
        session = self._require_protocol_session()
        if not session.index_workspace:
            return FieldPathUsagesResult.unsupported(
                "MATLAB workspace indexing (index_workspace) is disabled; find_field_path_usages is unavailable."
            )
        response = self.server.send_request(MatlabFieldAnalysisDecoder.USAGES_METHOD, {"target": self._encode_field_target(target)})
        return MatlabFieldAnalysisDecoder(self, target).decode_usages(response, include_snippets=include_snippets)

    def request_struct_shape_with_status(
        self, target: BoundPositionTarget, max_depth: int = 4, *, site_mode: StructShapeSiteMode
    ) -> StructShapeResult:
        session = self._require_protocol_session()
        StructShapeResult.validate_options(max_depth, site_mode)
        if not session.index_workspace:
            return StructShapeResult.unsupported(self.get_unsupported_struct_shape_reason(), max_depth=max_depth, site_mode=site_mode)

        params = {"target": self._encode_field_target(target), "maxDepth": max_depth, "siteMode": site_mode}
        response = self.server.send_request(MatlabFieldAnalysisDecoder.SHAPE_METHOD, params)
        return MatlabFieldAnalysisDecoder(self, target).decode_shape(response, max_depth, site_mode=site_mode)

    @staticmethod
    def _norm_platform_path(path: str) -> str:
        return os.path.normcase(os.path.normpath(path.replace("\\", os.sep).replace("/", os.sep)))

    def _is_symlink_or_junction(self, path: str | pathlib.Path) -> bool:
        return is_symlink_or_junction(path)

    _SYMBOL_SEGMENT_OVERLOAD_RE: ClassVar[re.Pattern[str]] = re.compile(r"^(.*)\[(\d+)\]$")

    def request_workspace_symbol(self, query: str) -> list[ls_types.UnifiedSymbolInformation] | None:
        """
        Refuse raw ``workspace/symbol`` requests so callers cannot bypass maintained-protocol
        readiness, ``index_workspace`` limits, or containment and trust filtering.
        Call :meth:`request_symbol_query` instead.
        """
        raise SolidLSPException(
            "MATLAB workspace symbol search requires the maintained symbol catalog protocol; "
            "call request_symbol_query() instead of request_workspace_symbol()."
        )

    @classmethod
    def _parse_selector_segment(cls, raw_segment: str, *, full_pattern: str) -> SymbolQueryPathSegment:
        if not raw_segment:
            raise ValueError(f"Invalid symbol pattern with empty segment: {full_pattern!r}")
        match = cls._SYMBOL_SEGMENT_OVERLOAD_RE.match(raw_segment)
        if match is not None:
            name, idx_str = match.group(1), match.group(2)
            if not name:
                raise ValueError(f"Invalid symbol pattern with empty name before overload index: {full_pattern!r}")
            return SymbolQueryPathSegment(name=name, overload_index=int(idx_str))
        return SymbolQueryPathSegment(name=raw_segment)

    def parse_symbol_query_selector(
        self,
        name_path_pattern: str,
        *,
        substring_matching: bool = False,
    ) -> SymbolQuerySelector:
        """
        Parse a MATLAB symbol query pattern into a typed :data:`SymbolQuerySelector`.

        Single canonical grammar:
        - Optional leading ``/`` anchors the match to the start of the qualified path or file-local path.
        - Optional trailing ``/`` is stripped.
        - If the first ``/``-delimited component contains ``.``, it is parsed as a
          :class:`SymbolQueryQualifiedNameSelector` (dotted namespace/class/member path,
          preserving opaque dotted names like ``get.Prop`` and converter methods, plus any
          subsequent ``/``-delimited local/nested segments).
        - Otherwise, all ``/``-delimited components are parsed as a
          :class:`SymbolQueryNamePathSelector`.
        """
        if not isinstance(name_path_pattern, str) or not name_path_pattern.strip():
            raise ValueError("name_path_pattern must be a non-empty string.")

        anchored = name_path_pattern.startswith("/")
        trimmed = name_path_pattern[1:] if anchored else name_path_pattern
        if trimmed.endswith("/"):
            trimmed = trimmed[:-1]
        if not trimmed:
            raise ValueError(f"Invalid empty symbol pattern: {name_path_pattern!r}")

        parts = trimmed.split("/")
        if any(not part for part in parts):
            raise ValueError(f"Invalid symbol pattern with empty segment: {name_path_pattern!r}")

        match_mode: SymbolMatchMode
        if anchored:
            match_mode = "anchored_substring" if substring_matching else "exact"
        else:
            match_mode = "substring" if substring_matching else "suffix"

        if "." in parts[0]:
            head_seg = self._parse_selector_segment(parts[0], full_pattern=name_path_pattern)
            if head_seg.name.startswith(".") or ".." in head_seg.name:
                raise ValueError(f"Invalid dotted qualified symbol pattern: {name_path_pattern!r}")
            local_segments = tuple(self._parse_selector_segment(p, full_pattern=name_path_pattern) for p in parts[1:])
            return SymbolQueryQualifiedNameSelector(
                qualified_path=head_seg.name,
                overload_index=head_seg.overload_index,
                local_segments=local_segments,
                match_mode=match_mode,
            )

        segments = tuple(self._parse_selector_segment(p, full_pattern=name_path_pattern) for p in parts)
        return SymbolQueryNamePathSelector(segments=segments, match_mode=match_mode)

    def request_symbol_query(self, query: SymbolQuery) -> SymbolQueryResult:
        """Execute the scoped query against the negotiated MATLAB analysis session."""
        session = self._require_protocol_session()
        return MatlabSymbolQuery(self, query).execute(index_workspace=session.index_workspace)

    def _get_verified_source_view(
        self,
        snapshot: SymbolSourceSnapshot,
        views_cache: dict[SymbolSourceSnapshot, VerifiedSourceView],
    ) -> VerifiedSourceView:
        cached = views_cache.get(snapshot)
        if cached is not None:
            return cached

        open_buf = self.find_open_buffer_for_path(snapshot.absolute_path)
        verified_view = SymbolSourceVerifier.read_verified_source(snapshot, open_buf)
        views_cache[snapshot] = verified_view
        return verified_view

    def materialize_symbol_query_result(
        self,
        result: SymbolQueryResult,
        *,
        include_body: bool = False,
    ) -> list[ls_types.UnifiedSymbolInformation]:
        """
        Convert an admitted :class:`SymbolQueryResult` into display-ready
        :class:`UnifiedSymbolInformation` trees while preserving physical locations,
        server-supplied ``name_path`` and ``qualified_name``, immutable source snapshots,
        requested per-root depth bounds, and non-reparented external logical children.
        """
        MatlabSourceTable.validate_files(result.files)
        by_id: dict[str, tuple[CatalogSymbolRecord, SymbolSourceSnapshot]] = {}
        for group in result.files:
            for rec in group.symbols:
                if rec.id in by_id:
                    raise StaleSymbolSourceError(f"Duplicate catalog symbol id {rec.id!r}.")
                by_id[rec.id] = (rec, group.snapshot)
        views_cache: dict[SymbolSourceSnapshot, VerifiedSourceView] = {}
        max_depth = max(0, int(result.depth))

        def _build_node(rec_id: str, visited: frozenset[str], remaining_depth: int) -> ls_types.UnifiedSymbolInformation:
            rec, src = by_id[rec_id]
            node = ls_types.UnifiedSymbolInformation(
                name=rec.name,
                kind=rec.kind,
                range=rec.range,
                selectionRange=rec.selection_range,
                location=ls_types.Location(
                    uri=src.uri,
                    range=rec.range,
                    absolutePath=src.absolute_path,
                    relativePath=src.relative_path,
                ),
                containerName=rec.container_name,
                name_path=rec.name_path,
                source_snapshot=src,
                children=[],
            )
            if rec.qualified_name is not None:
                node["qualified_name"] = rec.qualified_name
            if rec.overload_index is not None:
                node["overload_idx"] = rec.overload_index
            if include_body:
                verified_view = self._get_verified_source_view(src, views_cache)
                start_line, start_col, end_line, end_col = verified_view.resolve_analysis_range(
                    rec.range["start"]["line"],
                    rec.range["start"]["character"],
                    rec.range["end"]["line"],
                    rec.range["end"]["character"],
                )
                node["body"] = SymbolBody(verified_view.analysis_lines, start_line, start_col, end_line, end_col)

            if remaining_depth <= 0 or rec.child_ids is None:
                return node

            for cid in rec.child_ids:
                if cid not in by_id or cid in visited:
                    continue
                _, child_src = by_id[cid]
                child_node = _build_node(cid, visited | {cid}, remaining_depth - 1)
                # attach parent links only within the same physical file so external logical members keep their physical identity
                if child_src is src:
                    child_node["parent"] = node
                node["children"].append(child_node)

            return node

        nodes: list[ls_types.UnifiedSymbolInformation] = []
        for rid in result.matched_root_ids:
            if rid not in by_id:
                raise StaleSymbolSourceError(f"Missing admitted source snapshot for matched root {rid!r}.")
            nodes.append(_build_node(rid, frozenset({rid}), max_depth))
        return nodes

    def request_rename_symbol_edit(
        self,
        relative_file_path: str,
        line: int,
        column: int,
        new_name: str,
    ) -> ls_types.WorkspaceEdit:
        """
        Refuses tokenless raw-edit MATLAB rename requests so callers can never bypass
        server-side freshness validation (`matlab/validatePlanFreshness`) or touched-file
        SHA-256 verification.
        """
        raise SolidLSPException("MATLAB rename requires a source-bound MutationPlan. Use plan_rename().")

    def admit_mutation_plan(self, plan: MutationPlan) -> None:
        MatlabMutationPolicy(self).admit_plan(plan)

    def validate_plan_freshness(self, plan: MutationPlan) -> SealedPlan | StalePlan:
        """Seals a MATLAB mutation plan via ``matlab/validatePlanFreshness`` before writing."""
        self._require_protocol_session()

        # bind the exact ordered edit to the server's canonical UTF-8 JSON digest
        try:
            wire = json.dumps(plan.workspace_edit, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
            digest = hashlib.sha256(wire.encode("utf-8")).hexdigest()
        except (TypeError, ValueError) as exc:
            raise SolidLSPException("MATLAB workspace edit cannot be encoded for editDigest validation.") from exc
        if digest != plan.plan_token.edit_digest:
            raise SolidLSPException("MATLAB workspace edit does not match the plan's editDigest.")

        policy = MatlabMutationPolicy(self)
        response = self.server.send_request(policy.FRESHNESS, {"planId": plan.plan_token.plan_id, "editDigest": digest})
        return policy.decode_freshness(response, plan.plan_token.plan_id)

    def sync_after_workspace_mutation(
        self,
        changed_uris: list[str],
        *,
        require_complete_workspace: bool = True,
    ) -> MutationSynced | MutationSyncFailure:
        """Wait for the MATLAB path and index to reflect the final filesystem state."""
        self._require_protocol_session()
        policy = MatlabMutationPolicy(self)
        params: dict[str, Any] = {"changedUris": list(changed_uris)}
        if not require_complete_workspace:
            params["requireCompleteWorkspace"] = False
        response = self.server.send_request(policy.SYNC, params)
        return policy.decode_sync(response)

    _SERVER_READY_TIMEOUT_S: ClassVar[float] = 60.0
    _SERVER_READY_POLL_INTERVAL_S: ClassVar[float] = 0.25

    def _wait_for_server_ready(self) -> bool:
        """Wait up to ``_SERVER_READY_TIMEOUT_S`` for MVM readiness, failing fast if the server exits."""
        if self.server_ready.is_set():
            return True
        deadline = time.monotonic() + self._SERVER_READY_TIMEOUT_S
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return self.server_ready.wait(timeout=0.0)
            if self.server_ready.wait(timeout=min(self._SERVER_READY_POLL_INTERVAL_S, remaining)):
                return True
            if not self.is_running():
                raise SolidLSPException("MATLAB language server terminated before becoming ready.")

    def stop(self, shutdown_timeout: float = 2.0) -> None:
        """Stop the MATLAB language server process and clear protocol readiness."""
        try:
            super().stop(shutdown_timeout=shutdown_timeout)
        finally:
            self._protocol_session = None
            self.server_ready.clear()

    def _start_server(self) -> None:
        """Start the MATLAB Language Server, require the exact analysis protocol and wait for readiness."""
        self._protocol_session = None
        index_workspace = self._parse_index_workspace_setting(getattr(self, "_custom_settings", None))

        def execute_client_command_handler(params: dict) -> list:
            return []

        def workspace_folders_handler(params: dict) -> list:
            """Handle workspace/workspaceFolders request from the server."""
            return [
                {"uri": pathlib.Path(path).as_uri(), "name": os.path.basename(os.path.normpath(path))}
                for path in self._abs_workspace_folders_all
            ]

        def workspace_configuration_handler(params: dict) -> list:
            """Handle workspace/configuration request from the server."""
            items = params.get("items", [])
            result = []
            for item in items:
                section = item.get("section", "")
                if section == "MATLAB":
                    result.append(
                        {
                            "installPath": self._matlab_path,
                            "matlabConnectionTiming": "onStart",
                            "indexWorkspace": self._is_index_workspace_enabled(),
                            "prewarmGraphics": False,
                            "telemetry": False,
                            "defaultEditor": False,
                            "ignoredPaths": self._get_ordered_ignored_paths(),
                            "ignoredPathsBaseUri": pathlib.Path(self.repository_root_path).resolve().as_uri(),
                        }
                    )
                else:
                    result.append({})
            return result

        def do_nothing(params: dict) -> None:
            return

        def window_log_message(msg: dict) -> None:
            log.info(f"LSP: window/logMessage: {msg}")
            if self._protocol_session is None:
                return
            message_text = msg.get("message", "")
            # wait for MVM attachment before marking the MATLAB session ready
            if "mvm attach success" in message_text.lower() or "adding workspace folder" in message_text.lower():
                log.info("MATLAB language server ready signal detected (MVM attached)")
                self.server_ready.set()

        self.server.on_request("client/registerCapability", do_nothing)
        self.server.on_notification("window/logMessage", window_log_message)
        self.server.on_request("workspace/executeClientCommand", execute_client_command_handler)
        self.server.on_request("workspace/workspaceFolders", workspace_folders_handler)
        self.server.on_request("workspace/configuration", workspace_configuration_handler)
        self.server.on_notification("$/progress", do_nothing)
        self.server.on_notification("textDocument/publishDiagnostics", do_nothing)
        self.server.on_notification("matlab/connection/update/server", do_nothing)
        self.server.on_notification("matlab/sections", do_nothing)
        self.server.on_notification("mvmPromptChange", do_nothing)
        self.server.on_notification("mvmStateChange", do_nothing)
        self.server.on_notification("DebugAdaptorEvent", do_nothing)
        self.server.on_notification("telemetry/logdata", do_nothing)

        try:
            log.info("Starting MATLAB server process")
            self.server.start()
            initialize_params = self._create_initialize_params()

            log.info("Sending initialize request from LSP client to LSP server and awaiting response")
            init_response = self.server.send.initialize(initialize_params)
            log.debug(f"Received initialize response from MATLAB server: {init_response}")

            # validate single maintained analysis protocol before marking session ready
            session = self._MatlabAnalysisProtocolSession.from_initialize_response(
                init_response,
                index_workspace=index_workspace,
            )
            self._protocol_session = session
            log.info(
                "MATLAB negotiated %s",
                json.dumps(
                    {
                        "accepted": session.version,
                        "matlab": self._matlab_path,
                        "project": str(self.repository_root_path),
                        "index_workspace": index_workspace,
                    }
                ),
            )
            log.info(
                "MATLAB server accepted %s v%s (indexWorkspace=%s)",
                session.PROTOCOL_KEY,
                session.version,
                session.index_workspace,
            )

            self.server.notify.initialized({})

            # wait for MATLAB MVM readiness with bounded timeout, failing fast if the server exits
            log.info("Waiting for MATLAB language server to be ready (this may take up to 60 seconds)...")
            if not self._wait_for_server_ready():
                log.warning("Timeout waiting for MATLAB server ready signal after 60s; proceeding anyway")
                self.server_ready.set()
            else:
                log.info("MATLAB server initialization complete")
        except BaseException:
            self._protocol_session = None
            self.server_ready.clear()
            raise

    _MATLAB_IGNORED_DIRNAMES: ClassVar[frozenset[str]] = frozenset(
        {
            "node_modules",  # JavaScript dependencies ignored by MATLAB language server
            "slprj",  # Simulink project files
            "codegen",  # Code generation output
            "sldemo_cache",  # Simulink demo cache
            "helperFiles",  # Common helper file directories
        }
    )
    _MATLAB_IGNORED_DIRNAMES_LOWER: ClassVar[frozenset[str]] = frozenset(d.lower() for d in _MATLAB_IGNORED_DIRNAMES)

    def is_ignored_dirname(self, dirname: str) -> bool:
        """Define MATLAB-specific directories to ignore."""
        if super().is_ignored_dirname(dirname):
            return True
        if os.name == "nt":
            return dirname.lower() in self._MATLAB_IGNORED_DIRNAMES_LOWER
        return dirname in self._MATLAB_IGNORED_DIRNAMES

    def _request_raw_document_symbols(
        self, relative_file_path: str, file_data: LSPFileBuffer | None
    ) -> list[SymbolInformation] | list[DocumentSymbol] | None:
        """
        Override to normalize MATLAB symbol names.

        The MATLAB LSP sometimes returns symbol names as lists instead of strings,
        particularly for script sections (cell mode markers like %%). This method
        normalizes the names to strings for compatibility with the unified symbol format.
        """
        symbols = super()._request_raw_document_symbols(relative_file_path, file_data)

        if symbols is None or len(symbols) == 0:
            return symbols

        self._normalize_matlab_symbols(symbols)
        return symbols

    def _normalize_matlab_symbols(self, symbols: list[SymbolInformation] | list[DocumentSymbol]) -> None:
        """
        Normalize MATLAB symbol names in-place.

        MATLAB LSP returns section names as lists like ["Section Name"] instead of
        strings. This converts them to plain strings.
        """
        for symbol in symbols:
            # MATLAB LSP returns names as lists for script sections, violating LSP spec
            # Cast to Any to handle runtime type that differs from spec
            name: Any = symbol.get("name")
            if isinstance(name, list):
                symbol["name"] = name[0] if name else ""
                log.debug("Normalized MATLAB symbol name from list to string")

            # Recursively normalize children if present
            children: Any = symbol.get("children")
            if children and isinstance(children, list):
                self._normalize_matlab_symbols(children)
