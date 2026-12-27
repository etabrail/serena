"""Coverage and selected sources for MATLAB reference and implementation responses."""

# SPDX-License-Identifier: MIT

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar, cast

from solidlsp.language_servers.matlab_navigation_files import parse_string_list, proto_err
from solidlsp.language_servers.matlab_sources import MatlabSourceTable
from solidlsp.ls_utils import PathUtils
from solidlsp.navigation import BoundNameTarget, BoundSymbolTarget, NavigationCoverageCause

if TYPE_CHECKING:
    from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer


_BASE_NAVIGATION_LIMITATIONS = frozenset({"workspace_discovery", "release_unavailable"})
_IMPLEMENTATION_NAVIGATION_LIMITATIONS = _BASE_NAVIGATION_LIMITATIONS | {"unverified_implementation"}


@dataclass(frozen=True, kw_only=True)
class MatlabNavigationAnalysis:
    """Common evidence from one reference or implementation response before project admission."""

    METHOD_REFERENCES: ClassVar[str] = "matlab/referencesWithStatus"
    METHOD_IMPLEMENTATIONS: ClassVar[str] = "matlab/resolveImplementations"

    payload: dict[str, Any]
    unsupported_reason: str | None
    limitations: tuple[NavigationCoverageCause, ...]
    failed_files: tuple[str, ...]
    skipped_files: tuple[str, ...]

    def causes(self, evidence: dict[NavigationCoverageCause, bool]) -> tuple[NavigationCoverageCause, ...]:
        """Combine independent limitations with the causes demonstrated by the unfiltered result."""
        if self.unsupported_reason is not None:
            return ()
        causes = set(self.limitations)
        if self.failed_files:
            causes.add("failed_files")
        if self.skipped_files:
            causes.add("skipped_files")
        causes.update(cause for cause, present in evidence.items() if present)
        return tuple(sorted(causes))

    @classmethod
    def parse(cls, response: object, method: str, language_server: MatlabLanguageServer) -> MatlabNavigationAnalysis:
        """Validate the exact outcome and method-specific fields before decoding local evidence."""
        if not isinstance(response, dict):
            raise proto_err(method, f"expected object, got {type(response).__name__}.")
        payload = cast(dict[str, Any], response)
        outcome = payload.get("outcome")
        keys = {"outcome", "failedFiles", "skippedFiles"}
        reason: str | None = None
        limitations: tuple[NavigationCoverageCause, ...] = ()

        if outcome == "analyzed":
            keys.add("limitations")
            raw = tuple(parse_string_list(payload.get("limitations"), method, "limitations"))
            allowed = _IMPLEMENTATION_NAVIGATION_LIMITATIONS if method == cls.METHOD_IMPLEMENTATIONS else _BASE_NAVIGATION_LIMITATIONS
            unique = set(raw)
            if len(unique) != len(raw) or not unique.issubset(allowed):
                raise proto_err(method, "limitations must contain distinct codes supported by this method.")
            limitations = cast(tuple[NavigationCoverageCause, ...], raw)
        elif outcome == "unsupported":
            keys.add("reason")
            raw_reason = payload.get("reason")
            if not isinstance(raw_reason, str) or not raw_reason.strip():
                raise proto_err(method, "unsupported outcome requires a non-empty reason.")
            reason = language_server._sanitize_reference_reason_text(raw_reason)
        else:
            raise proto_err(method, f"invalid outcome {outcome!r}.")

        if method == cls.METHOD_REFERENCES:
            keys.update({"files", "unresolvedCandidates"})
            if outcome == "analyzed":
                keys.update({"targetEntityId", "symbolScope"})
            elif "targetEntityId" in payload:
                keys.add("targetEntityId")
                if "symbolScope" in payload:
                    keys.add("symbolScope")
        else:
            keys.update({"files", "implementationIds", "unresolvedSuperclasses", "cycles"})
            if "target" in payload:
                keys.add("target")
        if payload.keys() != keys or any(value is None for value in payload.values()):
            raise proto_err(method, f"{outcome} requires exactly these non-null fields: {sorted(keys)}.")
        return cls(
            payload=payload,
            unsupported_reason=reason,
            limitations=limitations,
            failed_files=tuple(parse_string_list(payload["failedFiles"], method, "failedFiles")),
            skipped_files=tuple(parse_string_list(payload["skippedFiles"], method, "skippedFiles")),
        )

    @staticmethod
    def validate_named_target_uri(method: str, submitted_target: BoundSymbolTarget, uri: str) -> None:
        """Require a local named target to identify the selected physical file."""
        if not isinstance(submitted_target, BoundNameTarget):
            return
        if MatlabSourceTable.file_key(uri) == MatlabSourceTable.file_key(submitted_target.source.uri):
            return
        try:
            actual_real = os.path.normcase(os.path.realpath(PathUtils.uri_to_path(uri)))
            expected_real = os.path.normcase(os.path.realpath(submitted_target.source.absolute_path))
        except (ValueError, OSError):
            actual_real, expected_real = "", "mismatch"
        if actual_real != expected_real:
            raise proto_err(method, "named target URI does not match the requested file.")
