"""Decode MATLAB implementations and report hierarchy coverage."""

# SPDX-License-Identifier: MIT

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any, ClassVar, cast

from solidlsp.language_servers.matlab_diagnostics import MatlabFileDiagnostics
from solidlsp.language_servers.matlab_external_targets import MatlabExternalTargets
from solidlsp.language_servers.matlab_navigation_admission import MatlabNavigationAdmission
from solidlsp.language_servers.matlab_navigation_analysis import MatlabNavigationAnalysis
from solidlsp.language_servers.matlab_navigation_files import MatlabNavigationFiles, parse_string_list, proto_err
from solidlsp.language_servers.matlab_sources import MatlabSourceTable
from solidlsp.navigation import (
    AuthoritativeImplementationsResult,
    AuthoritativeImplementationTarget,
    BoundSymbolTarget,
    DroppedNavigationDiagnostic,
    DroppedReferenceLocation,
    ExternalNavigationTarget,
    ImplementationCoverage,
    NavigationEntity,
    NavigationHierarchyCycle,
    NavigationUnresolvedSuperclass,
    UnresolvedSuperclassCause,
)

if TYPE_CHECKING:
    from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer


class MatlabImplementationsResponseDecoder:
    """Decode MATLAB implementations and report hierarchy coverage."""

    METHOD: ClassVar[str] = MatlabNavigationAnalysis.METHOD_IMPLEMENTATIONS
    _UNRESOLVED_SUPERCLASS_REASONS: ClassVar[dict[UnresolvedSuperclassCause, str]] = {
        "failed_file": "The superclass file failed to index or was skipped.",
        "not_found": "The superclass could not be found in the workspace or MATLAB class metadata.",
        "metadata_error": "External MATLAB class metadata lookup failed for the superclass.",
        "metadata_unavailable": "External MATLAB class metadata is unavailable for the superclass.",
    }

    def __init__(self, language_server: MatlabLanguageServer) -> None:
        self._ls = language_server

    def decode(
        self,
        response: object,
        *,
        submitted_target: BoundSymbolTarget,
        include_body: bool,
    ) -> AuthoritativeImplementationsResult:
        method = self.METHOD
        analysis = MatlabNavigationAnalysis.parse(response, method, self._ls)
        payload = analysis.payload
        files = MatlabNavigationFiles(payload["files"], method, submitted_target.source)
        unresolved_superclasses = self._parse_unresolved_superclasses(payload.get("unresolvedSuperclasses"), method)
        cycles = self._parse_cycles(payload.get("cycles"), method)

        raw_impl_ids = payload.get("implementationIds")
        if not isinstance(raw_impl_ids, list) or not all(isinstance(x, str) and x for x in raw_impl_ids):
            raise proto_err(method, "'implementationIds' must be a list of non-empty entity IDs.")
        if len(set(raw_impl_ids)) != len(raw_impl_ids):
            raise proto_err(method, "'implementationIds' contains duplicate entity IDs.")
        for eid in raw_impl_ids:
            if eid not in files:
                raise proto_err(method, f"implementationId {eid!r} not found in files.")
            kind = files.entity(eid).entity_kind
            if kind != "symbol":
                raise proto_err(method, f"implementation entity {eid!r} must have entityKind 'symbol', got {kind!r}.")

        target_entity_id: str | None = None
        target_external: ExternalNavigationTarget | None = None
        unsupported = analysis.unsupported_reason is not None
        if unsupported and raw_impl_ids:
            raise proto_err(method, "unsupported outcome forbids non-empty implementationIds.")
        if "target" in payload:
            target_entity_id, target_external = self._parse_implementation_target(payload["target"], files, method)
            if target_entity_id is not None:
                kind = files.entity(target_entity_id).entity_kind
                if kind not in (("symbol", "section", "file") if unsupported else ("symbol",)):
                    raise proto_err(method, f"invalid implementation target kind {kind!r} for {payload['outcome']}.")
        else:
            if raw_impl_ids or files:
                raise proto_err(method, "targetless outcome requires empty implementationIds and files.")
            if not unsupported and not unresolved_superclasses:
                raise proto_err(method, "targetless analysis requires at least one unresolvedSuperclasses diagnostic.")

        coverage_causes = analysis.causes(
            {
                "unresolved_superclasses": bool(unresolved_superclasses),
                "inheritance_cycles": bool(cycles),
            }
        )

        # verify exact 1-to-1 closure across file groups before project admission
        referenced_entity_ids: set[str] = set(cast(list[str], raw_impl_ids))
        if target_entity_id is not None:
            analysis.validate_named_target_uri(method, submitted_target, files.entity_uri(target_entity_id))
            referenced_entity_ids.add(target_entity_id)
        files.require_exact_coverage(referenced_entity_ids)

        # enforce project admission before reading any source file
        admission = MatlabNavigationAdmission(self._ls, files)

        resolved_target: AuthoritativeImplementationTarget | None = target_external
        if target_external is not None:
            admission.external.require(target_external, method, "target.externalTarget")
        if target_entity_id is not None:
            admission.require(target_entity_id, "Selected implementation target")
            resolved_target = admission.entity(target_entity_id)

        implementations_out: list[NavigationEntity] = []
        dropped_locations: list[DroppedReferenceLocation] = []

        for eid in raw_impl_ids:
            reason = admission.rejection(eid)
            if reason is not None:
                dropped_locations.append(DroppedReferenceLocation(uri="", reason=reason))
                continue
            implementations_out.append(admission.entity(eid, include_body=include_body))

        # admit diagnostic metadata separately from confirmed matches
        diagnostics = MatlabFileDiagnostics.admit(self._ls, analysis.failed_files, analysis.skipped_files)
        dropped_diagnostics = list(diagnostics.dropped)

        normalized_unresolved: list[NavigationUnresolvedSuperclass] = []
        for unresolved in unresolved_superclasses:
            _abs, rel_path, drop_reason = self._ls._normalize_workspace_file_uri(unresolved.subclass_uri, require_exists=True)
            if drop_reason is not None or rel_path is None:
                dropped_diagnostics.append(
                    DroppedNavigationDiagnostic(kind="unresolved_superclasses", reason=drop_reason or "invalid_item")
                )
                continue
            normalized_unresolved.append(
                NavigationUnresolvedSuperclass(
                    subclass_uri=unresolved.subclass_uri,
                    subclass_name=unresolved.subclass_name,
                    superclass_name=unresolved.superclass_name,
                    cause=unresolved.cause,
                    reason=unresolved.reason,
                    subclass_relative_path=rel_path,
                )
            )

        normalized_cycles: list[NavigationHierarchyCycle] = []
        for cycle in cycles:
            admitted_cycle_uris: list[str] = []
            seen_cycle_uris: set[str] = set()
            for cycle_uri in cycle.uris:
                _abs, rel_path, drop_reason = self._ls._normalize_workspace_file_uri(cycle_uri, require_exists=True)
                if drop_reason is not None or rel_path is None:
                    # cycle classes can identify the rejected member even without its URI
                    dropped_diagnostics.append(DroppedNavigationDiagnostic(kind="inheritance_cycles", reason=drop_reason or "invalid_item"))
                    break
                norm_key = os.path.normcase(rel_path)
                if norm_key not in seen_cycle_uris:
                    seen_cycle_uris.add(norm_key)
                    admitted_cycle_uris.append(cycle_uri)
            else:
                normalized_cycles.append(NavigationHierarchyCycle(classes=cycle.classes, uris=tuple(admitted_cycle_uris)))

        coverage = ImplementationCoverage(
            unsupported_reason=analysis.unsupported_reason,
            coverage_causes=coverage_causes,
            dropped_diagnostics=tuple(dropped_diagnostics),
            failed_files=diagnostics.failed_files,
            skipped_files=diagnostics.skipped_files,
            unresolved_superclasses=tuple(normalized_unresolved),
            cycles=tuple(normalized_cycles),
            dropped_locations=tuple(dropped_locations),
        )
        return AuthoritativeImplementationsResult(target=resolved_target, implementations=tuple(implementations_out), coverage=coverage)

    @classmethod
    def _parse_unresolved_superclasses(cls, raw: object, method: str) -> list[NavigationUnresolvedSuperclass]:
        if not isinstance(raw, list):
            raise proto_err(method, "'unresolvedSuperclasses' must be a list.")
        out: list[NavigationUnresolvedSuperclass] = []
        seen: set[tuple[str, str, str, str]] = set()
        expected_keys = {"subclassUri", "subclassName", "superclassName", "cause"}
        for idx, raw_item in enumerate(raw):
            if not isinstance(raw_item, dict):
                raise proto_err(method, f"unresolvedSuperclasses[{idx}] must be an object.")
            item = cast(dict[str, Any], raw_item)
            if set(item.keys()) != expected_keys:
                raise proto_err(method, f"unresolvedSuperclasses[{idx}] has invalid keys {sorted(item.keys())}.")
            subclass_uri = item["subclassUri"]
            subclass_name = item["subclassName"]
            superclass_name = item["superclassName"]
            cause = item["cause"]
            if (
                not isinstance(subclass_uri, str)
                or not isinstance(subclass_name, str)
                or not subclass_name.strip()
                or not isinstance(superclass_name, str)
                or not superclass_name.strip()
                or not isinstance(cause, str)
                or cause not in cls._UNRESOLVED_SUPERCLASS_REASONS
            ):
                raise proto_err(method, f"unresolvedSuperclasses[{idx}] has invalid field values.")
            try:
                uri_key = MatlabSourceTable.checked_file_key(subclass_uri)
            except (ValueError, OSError) as exc:
                raise proto_err(method, f"unresolvedSuperclasses[{idx}].subclassUri invalid: {exc}") from exc
            dedup_key = (uri_key, subclass_name, superclass_name, cause)
            if dedup_key in seen:
                raise proto_err(method, f"duplicate unresolved superclass at unresolvedSuperclasses[{idx}].")
            seen.add(dedup_key)
            typed_cause = cast(UnresolvedSuperclassCause, cause)
            out.append(
                NavigationUnresolvedSuperclass(
                    subclass_uri=subclass_uri,
                    subclass_name=subclass_name,
                    superclass_name=superclass_name,
                    cause=typed_cause,
                    reason=cls._UNRESOLVED_SUPERCLASS_REASONS[typed_cause],
                )
            )
        return out

    @classmethod
    def _parse_cycles(cls, raw: object, method: str) -> list[NavigationHierarchyCycle]:
        if not isinstance(raw, list):
            raise proto_err(method, "'cycles' must be a list.")
        out: list[NavigationHierarchyCycle] = []
        for idx, raw_item in enumerate(raw):
            if not isinstance(raw_item, dict):
                raise proto_err(method, f"cycles[{idx}] must be an object.")
            item = cast(dict[str, Any], raw_item)
            if set(item.keys()) != {"classes", "uris"}:
                raise proto_err(method, f"cycles[{idx}] has invalid keys {sorted(item.keys())}.")
            classes = tuple(parse_string_list(item["classes"], method, f"cycles[{idx}].classes"))
            if not classes or any(not c.strip() for c in classes):
                raise proto_err(method, f"cycles[{idx}].classes must be a non-empty list of non-blank strings.")
            uris = tuple(parse_string_list(item["uris"], method, f"cycles[{idx}].uris"))
            for uidx, uri in enumerate(uris):
                try:
                    MatlabSourceTable.checked_file_key(uri)
                except (ValueError, OSError) as exc:
                    raise proto_err(method, f"cycles[{idx}].uris[{uidx}] invalid: {exc}") from exc
            out.append(NavigationHierarchyCycle(classes=classes, uris=uris))
        return out

    @classmethod
    def _parse_implementation_target(
        cls,
        raw: object,
        files: MatlabNavigationFiles,
        method: str,
    ) -> tuple[str | None, ExternalNavigationTarget | None]:
        if not isinstance(raw, dict):
            raise proto_err(method, "'target' must be an object.")
        obj = cast(dict[str, Any], raw)
        kind = obj.get("kind")
        if kind == "entity":
            if set(obj.keys()) != {"kind", "entityId"}:
                raise proto_err(method, f"entity target has invalid keys {sorted(obj.keys())}.")
            eid = obj["entityId"]
            if not isinstance(eid, str) or eid not in files:
                raise proto_err(method, f"target.entityId {eid!r} not found in files.")
            return eid, None
        if kind == "external":
            if set(obj.keys()) != {"kind", "externalTarget"}:
                raise proto_err(method, f"external target has invalid keys {sorted(obj.keys())}.")
            ext = MatlabExternalTargets.parse(obj["externalTarget"], method, "target.externalTarget")
            return None, ext
        raise proto_err(method, f"target.kind must be 'entity' or 'external', got {kind!r}.")
