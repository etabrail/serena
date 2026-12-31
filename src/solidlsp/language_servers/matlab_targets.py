"""Source selection and requests bound to a MATLAB file revision."""

# SPDX-License-Identifier: MIT

from __future__ import annotations

import os
import pathlib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from solidlsp.language_servers.matlab_selectors import MatlabSelectorEncoder
from solidlsp.language_servers.matlab_sources import MatlabSourceTable
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.ls_utils import PathUtils
from solidlsp.lsp_protocol_handler.lsp_types import LSPErrorCodes
from solidlsp.lsp_protocol_handler.server import LSPError
from solidlsp.navigation import BoundNameTarget, BoundPositionTarget, BoundSymbolTarget, ScriptTarget
from solidlsp.query_paths import QueryPaths
from solidlsp.symbol_source import OpenSourceEvidence, SymbolSourceSnapshot, SymbolSourceVerifier, VerifiedSourceView

if TYPE_CHECKING:
    from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer


@dataclass(frozen=True, kw_only=True)
class MatlabSourcePath:
    """One admitted workspace file and its canonical URI."""

    absolute_path: str
    relative_path: str
    uri: str


class MatlabTargets:
    """Bind MATLAB operations to the source revision selected by the caller."""

    def __init__(self, language_server: MatlabLanguageServer) -> None:
        self._ls = language_server

    def resolve(self, relative_file_path: str) -> MatlabSourcePath:
        """Resolve a project path under the configured workspace and ignore rules."""
        if not PathUtils.is_clean_relative_path(relative_file_path):
            raise ValueError(f"relative_file_path must be a clean repository-relative path without '..': {relative_file_path!r}")

        repo_root = self._ls.repository_root_path
        abs_path = os.path.normpath(os.path.join(repo_root, relative_file_path))
        is_trusted = bool(getattr(self._ls.config, "is_project_trusted", False))

        if not self._ls._is_path_within_folder(abs_path, repo_root):
            raise ValueError(f"Path {relative_file_path!r} resolves outside the repository root.")

        # match configured folders before traversing the selected path
        rel_clean = os.path.relpath(abs_path, repo_root)
        try:
            resolved_root = str(QueryPaths.resolve(self._ls, repo_root))
            folders = getattr(self._ls, "_abs_workspace_folders_all", [resolved_root])
            candidate = os.path.join(resolved_root, rel_clean)
            if not any(self._ls._is_path_within_folder(candidate, folder) for folder in folders):
                raise ValueError(f"Path {relative_file_path!r} is outside the configured workspaces.")

            # a trusted link can redirect a selection to a different physical folder
            if not is_trusted and self._ls._has_symlink_or_junction_on_path(repo_root, abs_path, include_root=True):
                raise ValueError(f"Path {relative_file_path!r} traverses a symlink/junction in an untrusted project.")
            resolved_abs = str(QueryPaths.resolve(self._ls, abs_path))
            if not self._ls._is_path_within_folder(resolved_abs, resolved_root):
                raise ValueError(f"Path {relative_file_path!r} resolves outside the repository root.")
            if not any(self._ls._is_path_within_folder(resolved_abs, folder) for folder in folders):
                raise ValueError(f"Path {relative_file_path!r} resolves outside the configured workspaces.")
        except OSError as exc:
            raise ValueError(f"Path {relative_file_path!r} cannot be resolved safely: {exc}") from exc

        if self._ls.is_ignored_path(rel_clean, check_path_for_ignored_dirnames=True):
            raise ValueError(f"Path {relative_file_path!r} is ignored by project policy.")

        # align URI with the resolved in-workspace file so trusted symlinks match open buffers
        # and MATLAB LS's symlink-skipping workspace index without duplicate-source collisions
        canonical_abs = os.path.normpath(resolved_abs)
        rel_resolved = PathUtils.get_relative_path(canonical_abs, resolved_root)
        if rel_resolved is not None and not PathUtils.has_parent_segment(rel_resolved):
            if rel_resolved != rel_clean and self._ls.is_ignored_path(rel_resolved, check_path_for_ignored_dirnames=True):
                raise ValueError(f"Path {relative_file_path!r} resolves to ignored target {rel_resolved!r}.")
            rel_clean = rel_resolved
        uri = pathlib.Path(canonical_abs).as_uri()
        return MatlabSourcePath(absolute_path=canonical_abs, relative_path=rel_clean, uri=uri)

    def capture(self, path: MatlabSourcePath) -> tuple[SymbolSourceSnapshot, VerifiedSourceView]:
        """Capture the current buffer or disk revision of an admitted file."""
        return SymbolSourceVerifier.capture_current_source(
            uri=path.uri,
            abs_path=path.absolute_path,
            relative_path=path.relative_path,
            open_buffer=self._ls.find_open_buffer_for_path(path.absolute_path),
        )

    def validate_source_path(self, relative_file_path: str, source: SymbolSourceSnapshot | None = None) -> None:
        # require one physical file for the relative path, absolute path and URI
        path = self.resolve(relative_file_path)
        if source is None:
            return
        uri = urlparse(source.uri)
        if uri.scheme != "file" or uri.query or uri.fragment:
            raise ValueError(f"Target source does not match admitted relative_path {relative_file_path!r}.")
        uri_matches = MatlabSourceTable.file_key(source.uri) == MatlabSourceTable.file_key(path.uri)
        if not uri_matches:
            try:
                uri_matches = os.path.normcase(os.path.realpath(PathUtils.uri_to_path(source.uri))) == os.path.normcase(
                    os.path.realpath(path.absolute_path)
                )
            except (ValueError, OSError):
                uri_matches = False
        if (
            not uri_matches
            or self._ls._norm_platform_path(source.relative_path) != self._ls._norm_platform_path(path.relative_path)
            or self._ls._norm_platform_path(source.absolute_path) != self._ls._norm_platform_path(path.absolute_path)
        ):
            raise ValueError(f"Target source does not match admitted relative_path {relative_file_path!r}.")

    def encode_bound_target(self, target: BoundSymbolTarget | ScriptTarget) -> dict[str, Any]:
        """Encode the selected file and revision without refreshing the original snapshot."""
        if not isinstance(target, BoundSymbolTarget | ScriptTarget) or not isinstance(target.source, SymbolSourceSnapshot):
            raise TypeError("Expected a source-bound MATLAB target.")

        source = target.source
        self.validate_source_path(source.relative_path, source)

        # include the original evidence for every selection kind
        record = self.encode_source_record(source)
        if isinstance(target, BoundPositionTarget):
            return {"kind": "position", "source": record, "position": target.position.to_lsp_position()}
        if isinstance(target, BoundNameTarget):
            return {"kind": "name", "source": record, "selector": MatlabSelectorEncoder.encode_action(target.selector)}
        return {"kind": "script", "source": record}

    @staticmethod
    def encode_source_record(source: SymbolSourceSnapshot) -> dict[str, Any]:
        if isinstance(source.evidence, OpenSourceEvidence):
            return {
                "uri": source.uri,
                "lifecycleState": "open",
                "openVersion": source.evidence.open_version,
                "textUtf8Sha256": source.evidence.text_utf8_sha256,
            }
        return {
            "uri": source.uri,
            "lifecycleState": "closed",
            "rawByteSha256": source.evidence.raw_byte_sha256,
        }

    def request(self, method: str, target: BoundSymbolTarget | ScriptTarget, **options: object) -> object:
        """Send a selection request and translate structured selection failures."""
        params = {"target": self.encode_bound_target(target), **options}
        QueryPaths.sent(self._ls)
        try:
            return self._ls.server.send_request(method, params)
        except SolidLSPException as exc:
            self._raise_if_target_selection_error(exc, method=method)
            raise

    @staticmethod
    def _raise_if_target_selection_error(exc: SolidLSPException, *, method: str) -> None:
        cause = exc.cause
        if not isinstance(cause, LSPError) or cause.code != LSPErrorCodes.RequestFailed:
            return
        data = getattr(cause, "data", None)
        if not isinstance(data, dict):
            return
        reason = data.get("reason")
        if reason not in ("target_not_found", "target_ambiguous", "target_incomplete"):
            return

        message = data.get("message")
        if not isinstance(message, str) or not message.strip():
            raise SolidLSPException(f"Invalid {method} selection error data: missing message ({data!r}).")

        # validate closed error-data keys strictly
        allowed_keys = {"reason", "message"}
        if reason == "target_ambiguous":
            allowed_keys.add("candidates")
        elif reason == "target_incomplete":
            allowed_keys.add("failedFiles")
        unknown_keys = set(data.keys()) - allowed_keys
        if unknown_keys:
            raise SolidLSPException(f"Invalid {method} selection error data: unexpected keys {sorted(unknown_keys)}.")

        if reason == "target_ambiguous" and "candidates" in data:
            raw_cands = data["candidates"]
            if not isinstance(raw_cands, list):
                raise SolidLSPException("Invalid selection error data: 'candidates' must be a list.")
            labels: list[str] = []
            for item in raw_cands:
                if not isinstance(item, dict) or set(item.keys()) != {"label", "uri"}:
                    raise SolidLSPException(f"Invalid selection error candidate record: {item!r}.")
                if not isinstance(item["label"], str) or not item["label"] or not isinstance(item["uri"], str) or not item["uri"]:
                    raise SolidLSPException(f"Invalid selection error candidate values: {item!r}.")
                labels.append(item["label"])
            suffix = f" Candidates: {', '.join(labels)}." if labels else ""
            raise ValueError(f"{message}{suffix}") from exc

        if reason == "target_incomplete" and "failedFiles" in data:
            raw_failed = data["failedFiles"]
            if not isinstance(raw_failed, list):
                raise SolidLSPException("Invalid selection error data: 'failedFiles' must be a list.")
            details: list[str] = []
            for item in raw_failed:
                if not isinstance(item, dict) or set(item.keys()) != {"uri", "reason"}:
                    raise SolidLSPException(f"Invalid selection error failedFiles record: {item!r}.")
                if not isinstance(item["uri"], str) or not item["uri"] or not isinstance(item["reason"], str) or not item["reason"]:
                    raise SolidLSPException(f"Invalid selection error failedFiles values: {item!r}.")
                details.append(f"{item['uri']} ({item['reason']})")
            suffix = f" Failed files: {', '.join(details)}." if details else ""
            raise ValueError(f"{message}{suffix}") from exc

        raise ValueError(message) from exc
