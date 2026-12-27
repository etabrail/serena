"""MATLAB external target decoding and workspace exclusion."""

# SPDX-License-Identifier: MIT

from __future__ import annotations

import os
import re
from typing import TYPE_CHECKING, Any, cast, get_args
from urllib.parse import urlparse

from solidlsp.language_servers.matlab_navigation_files import proto_err
from solidlsp.language_servers.matlab_sources import MatlabSourceTable
from solidlsp.ls_utils import PathUtils
from solidlsp.navigation import (
    BuiltinExternalTarget,
    ExternalFileTargetKind,
    ExternalMetadataTargetKind,
    ExternalNavigationTarget,
    FileExternalTarget,
    MetadataExternalTarget,
)

if TYPE_CHECKING:
    from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer


_VALID_EXTERNAL_FILE_KINDS = frozenset(get_args(ExternalFileTargetKind))
_VALID_EXTERNAL_METADATA_KINDS = frozenset(get_args(ExternalMetadataTargetKind))
_FILE_EXTERNAL_TARGET_KEYS = frozenset({"origin", "qualifiedName", "kind", "uri"})
_PATHLESS_EXTERNAL_TARGET_KEYS = frozenset({"origin", "qualifiedName", "kind"})
_WINDOWS_ABS_PATH_RE = re.compile(r"^[A-Za-z]:[\\/]|^\\\\")


class MatlabExternalTargets:
    """Decode external targets and apply project policy to file targets."""

    def __init__(self, language_server: MatlabLanguageServer) -> None:
        self._ls = language_server

    @staticmethod
    def parse(raw: object, method: str, ctx: str) -> ExternalNavigationTarget:
        if not isinstance(raw, dict):
            raise proto_err(method, f"{ctx} must be an object.")
        obj = cast(dict[str, Any], raw)
        keys = obj.keys()
        for key in keys:
            if obj[key] is None:
                raise proto_err(method, f"{ctx}.{key} must not be null.")

        origin = obj.get("origin")
        if origin not in ("file", "metadata", "builtin"):
            raise proto_err(method, f"{ctx}.origin must be 'file', 'metadata', or 'builtin', got {origin!r}.")

        expected_keys = _FILE_EXTERNAL_TARGET_KEYS if origin == "file" else _PATHLESS_EXTERNAL_TARGET_KEYS
        if keys != expected_keys:
            raise proto_err(
                method,
                f"{ctx} keys {sorted(keys)} do not match exact '{origin}' externalTarget keys {sorted(expected_keys)}.",
            )

        qname = obj["qualifiedName"]
        if not isinstance(qname, str) or not qname.strip():
            raise proto_err(method, f"{ctx}.qualifiedName must be a non-blank string.")

        kind = obj["kind"]
        if origin == "file":
            if not isinstance(kind, str) or kind not in _VALID_EXTERNAL_FILE_KINDS:
                raise proto_err(method, f"{ctx}.kind invalid for origin 'file': {kind!r}.")
            uri = obj["uri"]
            if not isinstance(uri, str) or not uri.startswith("file://"):
                raise proto_err(method, f"{ctx}.uri must be a canonical file:// URI without query/fragment.")
            try:
                MatlabSourceTable.checked_file_key(uri)
                uri_path = PathUtils.uri_to_path(uri)
            except (ValueError, OSError) as exc:
                raise proto_err(method, f"{ctx}.uri is not a valid canonical file URI: {exc}") from exc
            if not (os.path.isabs(uri_path) or _WINDOWS_ABS_PATH_RE.match(uri_path)):
                raise proto_err(method, f"{ctx}.uri must resolve to an absolute path.")
            return FileExternalTarget(qualified_name=qname, kind=cast(ExternalFileTargetKind, kind), uri=uri)

        if origin == "metadata":
            if not isinstance(kind, str) or kind not in _VALID_EXTERNAL_METADATA_KINDS:
                raise proto_err(method, f"{ctx}.kind invalid for origin 'metadata': {kind!r}.")
            return MetadataExternalTarget(qualified_name=qname, kind=cast(ExternalMetadataTargetKind, kind))

        if kind != "builtin":
            raise proto_err(method, f"{ctx}.kind must be 'builtin' for origin 'builtin', got {kind!r}.")
        return BuiltinExternalTarget(qualified_name=qname)

    def require(self, target: ExternalNavigationTarget, method: str, ctx: str) -> None:
        """Refuse a selected target if project policy excludes its file."""
        reason = self.rejection(target, method, ctx)
        if reason == "ignored_path":
            raise ValueError("Selected external target was rejected by project admission policy (ignored_path).")
        if reason == "outside_repository":
            raise ValueError(
                "Selected external target at outside-repository path was rejected by project admission policy (outside_repository)."
            )

    def rejection(self, external_target: ExternalNavigationTarget, method: str, ctx: str) -> str | None:
        """Return the exclusion reason for an optional target. Report local files sent as external."""
        if not isinstance(external_target, FileExternalTarget):
            return None

        _abs_ext, _rel_ext, drop_reason = self._ls._normalize_workspace_file_uri(external_target.uri, require_exists=False)
        if drop_reason is None:
            raise proto_err(
                method,
                f"{ctx}.uri resolves inside a configured workspace folder.",
            )
        if drop_reason == "ignored_path":
            return "ignored_path"
        if drop_reason == "outside_repository":
            parsed = urlparse(external_target.uri)
            netloc = parsed.netloc
            configured_unc = self._ls._get_configured_unc_authorities()
            if netloc and netloc.lower() != "localhost" and netloc.lower() not in configured_unc:
                return None
            try:
                raw_abs = PathUtils.uri_to_path(external_target.uri)
            except (ValueError, OSError):
                raw_abs = ""
            if raw_abs:
                unc_authority = self._ls._extract_unc_authority(raw_abs)
                if unc_authority is not None and unc_authority not in configured_unc:
                    return None
                matched_folder, _ = self._ls._match_workspace_folder(raw_abs)
                if matched_folder is not None:
                    return "outside_repository"
        return None
