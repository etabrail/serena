"""MATLAB implementation of :class:`AuthoritativeTestImpact` for ``matlab/resolveTestImpact``."""

# SPDX-License-Identifier: MIT

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar, cast, get_args

from solidlsp.language_servers.matlab_diagnostics import MatlabEvidencePath, MatlabEvidencePaths, MatlabFileDiagnostics
from solidlsp.language_servers.matlab_navigation import MatlabAuthoritativeNavigation
from solidlsp.language_servers.matlab_navigation_files import MatlabNavigationFiles, parse_string_list, proto_err
from solidlsp.language_servers.matlab_selectors import MatlabSelectorEncoder
from solidlsp.language_servers.matlab_sources import MatlabSourceTable
from solidlsp.navigation import NavigationEntity
from solidlsp.symbol_source import SymbolSourceSnapshot, SymbolSourceVerifier, VerifiedSourceView
from solidlsp.test_impact import (
    AuthoritativeTestImpact,
    AuthoritativeTestImpactGap,
    AuthoritativeTestImpactGapCode,
    AuthoritativeTestImpactGapStage,
    AuthoritativeTestImpactLimitation,
    AuthoritativeTestImpactResult,
    AuthoritativeTestImpactSeedResult,
    AuthoritativeTestImpactSelection,
    AuthoritativeTestImpactUnsupportedCode,
    AuthoritativeTestSelectionKind,
    TestImpactSeedSpec,
)

if TYPE_CHECKING:
    from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer

_VALID_UNSUPPORTED_CODES = frozenset(get_args(AuthoritativeTestImpactUnsupportedCode))
_VALID_SELECTION_KINDS = frozenset(get_args(AuthoritativeTestSelectionKind))
_VALID_GAP_STAGES = frozenset(get_args(AuthoritativeTestImpactGapStage))
_VALID_GAP_CODES = frozenset(get_args(AuthoritativeTestImpactGapCode))
_VALID_LIMITATIONS = frozenset(get_args(AuthoritativeTestImpactLimitation))

_UNSUPPORTED_KEYS = frozenset({"outcome", "code"})
_ANALYZED_KEYS = frozenset(
    {
        "outcome",
        "files",
        "seedResults",
        "selections",
        "visitedSymbolCount",
        "analyzedNonTestCount",
        "gaps",
        "limitations",
        "failedFiles",
        "skippedFiles",
    }
)
_SEED_RESULT_KEYS = frozenset({"seedIndex", "rootIds"})
_BASE_SELECTION_KEYS = frozenset({"suiteId", "kind", "runnable", "chainIds"})
_METHOD_SELECTION_KEYS = _BASE_SELECTION_KEYS | {"procedure"}
_REQUIRED_GAP_KEYS = frozenset({"stage", "code"})
_GAP_ANCHOR_KEYS = frozenset({"seedIndex", "entityId", "uri"})
_ALLOWED_GAP_KEYS = _REQUIRED_GAP_KEYS | _GAP_ANCHOR_KEYS


@dataclass(frozen=True, kw_only=True)
class _ParsedSeedResult:
    seed_index: int
    root_ids: tuple[str, ...]


@dataclass(frozen=True, kw_only=True)
class _ParsedSelection:
    suite_id: str
    kind: AuthoritativeTestSelectionKind
    runnable: bool
    chain_ids: tuple[str, ...]
    procedure: str | None


@dataclass(frozen=True, kw_only=True)
class _ParsedGap:
    stage: AuthoritativeTestImpactGapStage
    code: AuthoritativeTestImpactGapCode
    seed_index: int | None
    entity_id: str | None
    uri: str | None


class MatlabAuthoritativeTestImpact(AuthoritativeTestImpact):
    """
    Executes ``matlab/resolveTestImpact`` with deduplicated source snapshots, strict closed-schema
    validation, 1-to-1 entity closure checks, and fail-closed project admission/redaction.
    """

    METHOD: ClassVar[str] = "matlab/resolveTestImpact"
    MAX_ALLOWED_DEPTH: ClassVar[int] = 12
    MAX_ALLOWED_NODES: ClassVar[int] = 1024
    _UNSUPPORTED_REASONS: ClassVar[dict[AuthoritativeTestImpactUnsupportedCode, str]] = {
        "matlab_unavailable": "MATLAB is unavailable; find_impacted_tests requires an active MATLAB analysis session.",
        "indexing_disabled": "MATLAB workspace indexing (index_workspace) is disabled; find_impacted_tests is unavailable.",
    }
    # static path-free explanations for gaps anchored to admitted project files or symbols
    _ADMITTED_GAP_REASONS: ClassVar[dict[AuthoritativeTestImpactGapCode, str]] = {
        "unresolved_seed": "No symbol matching the requested seed selector was found.",
        "no_symbols_in_file": "No named symbols were found in the seed file; callers cannot be statically traced.",
        "seed_failed": "The seed file failed to index.",
        "seed_skipped_size_limit": "The seed file exceeded the MATLAB analysis size limit.",
        "unsupported_script": "MATLAB scripts cannot be statically traced for top-level callers.",
        "unknown_class_attribute": "The MATLAB test class has undetermined classdef attributes.",
        "unknown_member_attribute": "The MATLAB class member has undetermined block attributes.",
        "unresolved_superclass": "A superclass could not be resolved in the workspace or MATLAB class metadata.",
        "hierarchy_cycle": "An inheritance cycle was detected in the class hierarchy.",
        "unknown_hierarchy_legality": "Subclass edge legality could not be proven in the class hierarchy.",
        "unresolved_function_test_dispatch": "Dynamic dispatch or non-primary functiontests usage prevents proving function-based test discovery.",
        "unsupported_symbol": "Cross-file reference analysis is unsupported for this symbol.",
        "unresolved_candidate": "MATLAB could not verify a reference candidate during reverse traversal.",
        "unresolved_owner": "MATLAB could not attribute a reference occurrence to a physical symbol owner.",
        "unsupported_implementation": "Implementation analysis is unsupported for this symbol.",
        "unverified_implementation": "An implementation or subclass declaration could not be verified.",
        "max_depth_reached": "Reverse traversal stopped at the configured max_depth limit.",
        "max_nodes_reached": "Reverse traversal stopped at the configured max_nodes limit.",
    }
    # static path-free explanations used whenever a server gap is unanchored or its anchor fails project admission
    _REDACTED_GAP_REASONS: ClassVar[dict[AuthoritativeTestImpactGapCode, str]] = {
        "unresolved_seed": "A requested seed symbol could not be resolved in an omitted file.",
        "no_symbols_in_file": "No named symbols were found in an omitted file.",
        "seed_failed": "An omitted seed file failed to index.",
        "seed_skipped_size_limit": "An omitted seed file exceeded the MATLAB analysis size limit.",
        "unsupported_script": "An omitted MATLAB script cannot be statically traced for top-level callers.",
        "unknown_class_attribute": "A MATLAB test class in an omitted file has undetermined classdef attributes.",
        "unknown_member_attribute": "A MATLAB class member in an omitted file has undetermined block attributes.",
        "unresolved_superclass": "A superclass could not be resolved for a class in an omitted file.",
        "hierarchy_cycle": "An inheritance cycle involves a class in an omitted file.",
        "unknown_hierarchy_legality": "Subclass edge legality could not be proven for a class in an omitted file.",
        "unresolved_function_test_dispatch": "Dynamic dispatch in an omitted function file prevents proving function-based test discovery.",
        "unsupported_symbol": "Cross-file reference analysis is unsupported for a symbol in an omitted file.",
        "unresolved_candidate": "MATLAB could not verify a reference candidate in an omitted file.",
        "unresolved_owner": "MATLAB could not attribute a reference occurrence in an omitted file to a physical symbol owner.",
        "unsupported_implementation": "Implementation analysis is unsupported for a symbol in an omitted file.",
        "unverified_implementation": "An implementation declaration in an omitted file could not be verified.",
        "max_depth_reached": "Reverse traversal stopped at the configured max_depth limit on a symbol in an omitted file.",
        "max_nodes_reached": "Reverse traversal stopped at the configured max_nodes limit on a symbol in an omitted file.",
    }

    def __init__(self, language_server: MatlabLanguageServer, navigation: MatlabAuthoritativeNavigation) -> None:
        self._ls = language_server
        self._nav = navigation

    def resolve_test_impact(
        self,
        seeds: Sequence[TestImpactSeedSpec],
        *,
        max_depth: int,
        max_nodes: int,
    ) -> AuthoritativeTestImpactResult:
        if not seeds:
            raise ValueError("seeds must be non-empty.")
        if type(max_depth) is not int or max_depth < 0 or max_depth > self.MAX_ALLOWED_DEPTH:
            raise ValueError(f"max_depth must be an integer between 0 and {self.MAX_ALLOWED_DEPTH}, got {max_depth!r}.")
        if type(max_nodes) is not int or max_nodes < 1 or max_nodes > self.MAX_ALLOWED_NODES:
            raise ValueError(f"max_nodes must be an integer between 1 and {self.MAX_ALLOWED_NODES}, got {max_nodes!r}.")

        session = self._ls._require_protocol_session()
        if not session.index_workspace:
            return AuthoritativeTestImpactResult(
                outcome="unsupported",
                unsupported_code="indexing_disabled",
                unsupported_reason=self._UNSUPPORTED_REASONS["indexing_disabled"],
            )

        # Deduplicate sources by canonical file key without opening closed files
        submitted_snapshots: list[SymbolSourceSnapshot] = []
        sources_wire: list[dict[str, Any]] = []
        source_id_by_file_key: dict[str, int] = {}
        seed_source_ids: list[int] = []
        seeds_wire: list[dict[str, Any]] = []

        for seed in seeds:
            if not isinstance(seed, TestImpactSeedSpec):
                raise TypeError(f"Expected TestImpactSeedSpec, got {type(seed).__name__}.")
            # Validate path and resolve canonical key once per unique file before capturing
            abs_path, clean_rel, admitted_uri = self._nav._admit_local_input_path(seed.relative_path)
            file_key = MatlabSourceTable.file_key(admitted_uri)
            source_id = source_id_by_file_key.get(file_key)
            if source_id is None:
                open_buf = self._ls.find_open_buffer_for_path(abs_path)
                snapshot, _view = SymbolSourceVerifier.capture_current_source(
                    uri=admitted_uri,
                    abs_path=abs_path,
                    relative_path=clean_rel,
                    open_buffer=open_buf,
                )
                source_id = len(submitted_snapshots)
                source_id_by_file_key[file_key] = source_id
                submitted_snapshots.append(snapshot)
                sources_wire.append(self._nav._encode_source_record(snapshot))
            seed_source_ids.append(source_id)

            if seed.name_path is None:
                seeds_wire.append({"kind": "file", "sourceId": source_id})
            else:
                selector = self._nav.parse_named_selector(seed.name_path)
                seeds_wire.append(
                    {
                        "kind": "name",
                        "sourceId": source_id,
                        "selector": MatlabSelectorEncoder.encode_action(selector),
                    }
                )

        payload = {
            "sources": sources_wire,
            "seeds": seeds_wire,
            "maxDepth": max_depth,
            "maxNodes": max_nodes,
        }
        raw_response = self._ls.server.send_request(self.METHOD, payload)
        return self._decode_and_admit_response(
            raw_response,
            submitted_snapshots=submitted_snapshots,
            seed_source_ids=seed_source_ids,
            max_nodes=max_nodes,
        )

    def _decode_and_admit_response(
        self,
        raw_response: object,
        *,
        submitted_snapshots: Sequence[SymbolSourceSnapshot],
        seed_source_ids: Sequence[int],
        max_nodes: int,
    ) -> AuthoritativeTestImpactResult:
        method = self.METHOD
        if not isinstance(raw_response, dict):
            raise proto_err(method, f"expected object, got {type(raw_response).__name__}.")
        payload = cast(dict[str, Any], raw_response)
        if any(value is None for value in payload.values()):
            raise proto_err(method, "top-level fields must not be null.")

        outcome = payload.get("outcome")
        if outcome == "unsupported":
            if payload.keys() != _UNSUPPORTED_KEYS:
                raise proto_err(method, f"unsupported outcome requires exact keys {sorted(_UNSUPPORTED_KEYS)}.")
            code = payload["code"]
            if not isinstance(code, str) or code not in _VALID_UNSUPPORTED_CODES:
                raise proto_err(method, f"invalid unsupported code {code!r}.")
            typed_code = cast(AuthoritativeTestImpactUnsupportedCode, code)
            return AuthoritativeTestImpactResult(
                outcome="unsupported",
                unsupported_code=typed_code,
                unsupported_reason=self._UNSUPPORTED_REASONS[typed_code],
            )

        if outcome != "analyzed":
            raise proto_err(method, f"invalid outcome {outcome!r}.")
        if payload.keys() != _ANALYZED_KEYS:
            raise proto_err(method, f"analyzed outcome requires exact keys {sorted(_ANALYZED_KEYS)}.")

        files = MatlabNavigationFiles(payload["files"], method, sources=submitted_snapshots, reference_mode=False)
        seed_count = len(seed_source_ids)
        parsed_seed_results = self._parse_seed_results(payload["seedResults"], files, seed_count, method)
        parsed_selections = self._parse_selections(payload["selections"], files, method)

        visited_symbol_count = payload["visitedSymbolCount"]
        if type(visited_symbol_count) is not int or visited_symbol_count < 0 or visited_symbol_count > max_nodes:
            raise proto_err(method, f"visitedSymbolCount must be an integer in 0..{max_nodes}, got {visited_symbol_count!r}.")

        analyzed_non_test_count = payload["analyzedNonTestCount"]
        if type(analyzed_non_test_count) is not int or analyzed_non_test_count < 0 or analyzed_non_test_count > visited_symbol_count:
            raise proto_err(
                method,
                f"analyzedNonTestCount must be an integer in 0..{visited_symbol_count}, got {analyzed_non_test_count!r}.",
            )

        parsed_gaps = self._parse_gaps(payload["gaps"], files, seed_count, method)
        limitations = self._parse_limitations(payload["limitations"], method)
        failed_files, skipped_files = self._parse_file_diagnostics(payload["failedFiles"], payload["skippedFiles"], method)

        # Enforce strict 1-to-1 entity closure, count bounds, and seed-root chain origin before project admission
        all_seed_root_ids: set[str] = set()
        referenced_ids: set[str] = set()
        for sr in parsed_seed_results:
            all_seed_root_ids.update(sr.root_ids)
            referenced_ids.update(sr.root_ids)
        if visited_symbol_count < len(all_seed_root_ids):
            raise proto_err(
                method,
                f"visitedSymbolCount ({visited_symbol_count}) cannot be less than distinct seed root count ({len(all_seed_root_ids)}).",
            )
        for idx, sel in enumerate(parsed_selections):
            if sel.chain_ids[0] not in all_seed_root_ids:
                raise proto_err(method, f"selections[{idx}].chainIds[0] {sel.chain_ids[0]!r} does not identify any seed root.")
            referenced_ids.add(sel.suite_id)
            referenced_ids.update(sel.chain_ids)
        for gap in parsed_gaps:
            if gap.entity_id is not None:
                referenced_ids.add(gap.entity_id)
        files.require_exact_coverage(referenced_ids)

        # Enforce project admission on all returned file groups and evidence paths
        admission = self._nav._admit_sources(files.sources)
        evidence_paths = MatlabEvidencePaths(self._ls, snapshots=admission.snapshots, rejected=admission.rejected)

        views_cache: dict[SymbolSourceSnapshot, VerifiedSourceView] = {}
        materialized_entities: dict[str, NavigationEntity] = {}

        def materialize_if_admitted(eid: str) -> NavigationEntity | None:
            ent_uri = files.entity_uri(eid)
            snapshot = admission.snapshots.get(ent_uri)
            if snapshot is None:
                return None
            cached = materialized_entities.get(eid)
            if cached is not None:
                return cached
            ent = self._nav._materialize_entity(
                files.entity(eid),
                snapshot,
                include_body=False,
                views_cache=views_cache,
            )
            materialized_entities[eid] = ent
            return ent

        omitted_roots_count = 0
        admitted_seed_results: list[AuthoritativeTestImpactSeedResult] = []
        for sr in parsed_seed_results:
            admitted_roots: list[NavigationEntity] = []
            for eid in sr.root_ids:
                ent = materialize_if_admitted(eid)
                if ent is None:
                    omitted_roots_count += 1
                    continue
                admitted_roots.append(ent)
            admitted_seed_results.append(AuthoritativeTestImpactSeedResult(seed_index=sr.seed_index, roots=tuple(admitted_roots)))

        omitted_selections_count = 0
        admitted_selections: list[AuthoritativeTestImpactSelection] = []
        for sel in parsed_selections:
            suite_ent = materialize_if_admitted(sel.suite_id)
            if suite_ent is None:
                omitted_selections_count += 1
                continue
            chain_ents: list[NavigationEntity] = []
            chain_excluded = False
            for cid in sel.chain_ids:
                c_ent = materialize_if_admitted(cid)
                if c_ent is None:
                    chain_excluded = True
                    break
                chain_ents.append(c_ent)
            if chain_excluded:
                omitted_selections_count += 1
                continue
            admitted_selections.append(
                AuthoritativeTestImpactSelection(
                    suite=suite_ent,
                    kind=sel.kind,
                    runnable=sel.runnable,
                    chain=tuple(chain_ents),
                    procedure=sel.procedure,
                )
            )

        admitted_gaps: list[AuthoritativeTestImpactGap] = []
        for gap in parsed_gaps:
            if gap.seed_index is not None:
                seed_snap = submitted_snapshots[seed_source_ids[gap.seed_index]]
                admitted_gaps.append(
                    AuthoritativeTestImpactGap(
                        stage=gap.stage,
                        code=gap.code,
                        reason=self._ADMITTED_GAP_REASONS[gap.code],
                        seed_index=gap.seed_index,
                        relative_path=seed_snap.relative_path,
                    )
                )
            elif gap.entity_id is not None:
                ent = materialize_if_admitted(gap.entity_id)
                if ent is not None:
                    admitted_gaps.append(
                        AuthoritativeTestImpactGap(
                            stage=gap.stage,
                            code=gap.code,
                            reason=self._ADMITTED_GAP_REASONS[gap.code],
                            entity=ent,
                            relative_path=ent.relative_path,
                        )
                    )
                else:
                    admitted_gaps.append(
                        AuthoritativeTestImpactGap(
                            stage=gap.stage,
                            code=gap.code,
                            reason=self._REDACTED_GAP_REASONS[gap.code],
                        )
                    )
            elif gap.uri is not None:
                decision = evidence_paths.resolve(gap.uri)
                if isinstance(decision, MatlabEvidencePath):
                    admitted_gaps.append(
                        AuthoritativeTestImpactGap(
                            stage=gap.stage,
                            code=gap.code,
                            reason=self._ADMITTED_GAP_REASONS[gap.code],
                            relative_path=decision.relative_path,
                        )
                    )
                else:
                    admitted_gaps.append(
                        AuthoritativeTestImpactGap(
                            stage=gap.stage,
                            code=gap.code,
                            reason=self._REDACTED_GAP_REASONS[gap.code],
                        )
                    )
            else:
                # unanchored gaps cannot be verified against project admission, so always use path-free static text
                admitted_gaps.append(
                    AuthoritativeTestImpactGap(
                        stage=gap.stage,
                        code=gap.code,
                        reason=self._REDACTED_GAP_REASONS[gap.code],
                    )
                )

        file_diagnostics = MatlabFileDiagnostics.admit(self._ls, failed_files, skipped_files)

        return AuthoritativeTestImpactResult(
            outcome="analyzed",
            seed_results=tuple(admitted_seed_results),
            selections=tuple(admitted_selections),
            visited_symbol_count=visited_symbol_count,
            analyzed_non_test_count=analyzed_non_test_count,
            gaps=tuple(admitted_gaps),
            limitations=limitations,
            failed_files=file_diagnostics.failed_files,
            skipped_files=file_diagnostics.skipped_files,
            dropped_diagnostics=file_diagnostics.dropped,
            omitted_roots_count=omitted_roots_count,
            omitted_selections_count=omitted_selections_count,
        )

    @staticmethod
    def _parse_seed_results(
        raw: object,
        files: MatlabNavigationFiles,
        expected_seed_count: int,
        method: str,
    ) -> list[_ParsedSeedResult]:
        if not isinstance(raw, list):
            raise proto_err(method, "'seedResults' must be a list.")
        if len(raw) != expected_seed_count:
            raise proto_err(method, f"seedResults length {len(raw)} does not match submitted seed count {expected_seed_count}.")
        out: list[_ParsedSeedResult] = []
        for idx, raw_item in enumerate(raw):
            ctx = f"seedResults[{idx}]"
            if not isinstance(raw_item, dict):
                raise proto_err(method, f"{ctx} must be an object.")
            item = cast(dict[str, Any], raw_item)
            if item.keys() != _SEED_RESULT_KEYS or any(v is None for v in item.values()):
                raise proto_err(method, f"{ctx} must contain exact non-null keys {sorted(_SEED_RESULT_KEYS)}.")
            seed_index = item["seedIndex"]
            if type(seed_index) is not int or seed_index != idx:
                raise proto_err(method, f"{ctx}.seedIndex must equal {idx}, got {seed_index!r}.")
            root_ids = parse_string_list(item["rootIds"], method, f"{ctx}.rootIds")
            seen_roots: set[str] = set()
            for ridx, rid in enumerate(root_ids):
                if not rid or rid not in files:
                    raise proto_err(method, f"{ctx}.rootIds[{ridx}] {rid!r} not found in files.")
                if rid in seen_roots:
                    raise proto_err(method, f"{ctx}.rootIds contains duplicate id {rid!r}.")
                seen_roots.add(rid)
            out.append(_ParsedSeedResult(seed_index=seed_index, root_ids=tuple(root_ids)))
        return out

    @staticmethod
    def _parse_selections(raw: object, files: MatlabNavigationFiles, method: str) -> list[_ParsedSelection]:
        if not isinstance(raw, list):
            raise proto_err(method, "'selections' must be a list.")
        out: list[_ParsedSelection] = []
        for idx, raw_item in enumerate(raw):
            ctx = f"selections[{idx}]"
            if not isinstance(raw_item, dict):
                raise proto_err(method, f"{ctx} must be an object.")
            item = cast(dict[str, Any], raw_item)
            if any(v is None for v in item.values()):
                raise proto_err(method, f"{ctx} fields must not be null.")
            kind = item.get("kind")
            if not isinstance(kind, str) or kind not in _VALID_SELECTION_KINDS:
                raise proto_err(method, f"{ctx}.kind invalid: {kind!r}.")
            expected_keys = _METHOD_SELECTION_KEYS if kind == "unittest_method" else _BASE_SELECTION_KEYS
            if item.keys() != expected_keys:
                raise proto_err(method, f"{ctx} ({kind}) must contain exact keys {sorted(expected_keys)}.")
            suite_id = item["suiteId"]
            if not isinstance(suite_id, str) or not suite_id or suite_id not in files:
                raise proto_err(method, f"{ctx}.suiteId {suite_id!r} not found in files.")
            runnable = item["runnable"]
            if type(runnable) is not bool:
                raise proto_err(method, f"{ctx}.runnable must be a boolean.")
            chain_ids = parse_string_list(item["chainIds"], method, f"{ctx}.chainIds")
            if not chain_ids:
                raise proto_err(method, f"{ctx}.chainIds must be non-empty.")
            seen_chain_ids: set[str] = set()
            for cidx, cid in enumerate(chain_ids):
                if not cid or cid not in files:
                    raise proto_err(method, f"{ctx}.chainIds[{cidx}] {cid!r} not found in files.")
                if cid in seen_chain_ids:
                    raise proto_err(method, f"{ctx}.chainIds contains duplicate id {cid!r}.")
                seen_chain_ids.add(cid)
            procedure: str | None = None
            if kind == "unittest_method":
                raw_proc = item["procedure"]
                if not isinstance(raw_proc, str) or not raw_proc.strip():
                    raise proto_err(method, f"{ctx}.procedure must be a non-blank string.")
                procedure = raw_proc
            out.append(
                _ParsedSelection(
                    suite_id=suite_id,
                    kind=cast(AuthoritativeTestSelectionKind, kind),
                    runnable=runnable,
                    chain_ids=tuple(chain_ids),
                    procedure=procedure,
                )
            )
        return out

    @staticmethod
    def _parse_gaps(
        raw: object,
        files: MatlabNavigationFiles,
        seed_count: int,
        method: str,
    ) -> list[_ParsedGap]:
        if not isinstance(raw, list):
            raise proto_err(method, "'gaps' must be a list.")
        out: list[_ParsedGap] = []
        seen_gaps: set[tuple[str, str, int | None, str | None, str | None]] = set()
        for idx, raw_item in enumerate(raw):
            ctx = f"gaps[{idx}]"
            if not isinstance(raw_item, dict):
                raise proto_err(method, f"{ctx} must be an object.")
            item = cast(dict[str, Any], raw_item)
            keys = item.keys()
            if not keys >= _REQUIRED_GAP_KEYS or not keys <= _ALLOWED_GAP_KEYS:
                raise proto_err(method, f"{ctx} has invalid keys {sorted(keys)}.")
            if any(v is None for v in item.values()):
                raise proto_err(method, f"{ctx} fields must not be null.")

            anchors = keys & _GAP_ANCHOR_KEYS
            if len(anchors) > 1:
                raise proto_err(method, f"{ctx} cannot carry multiple anchors {sorted(anchors)}.")

            stage = item["stage"]
            if not isinstance(stage, str) or stage not in _VALID_GAP_STAGES:
                raise proto_err(method, f"{ctx}.stage invalid: {stage!r}.")
            code = item["code"]
            if not isinstance(code, str) or code not in _VALID_GAP_CODES:
                raise proto_err(method, f"{ctx}.code invalid: {code!r}.")

            seed_index: int | None = None
            entity_id: str | None = None
            uri: str | None = None
            uri_key: str | None = None

            if "seedIndex" in item:
                si = item["seedIndex"]
                if type(si) is not int or si < 0 or si >= seed_count:
                    raise proto_err(method, f"{ctx}.seedIndex must be in 0..{seed_count - 1}, got {si!r}.")
                seed_index = si
            elif stage == "seed":
                raise proto_err(method, f"{ctx} with stage='seed' requires seedIndex.")

            if "entityId" in item:
                eid = item["entityId"]
                if not isinstance(eid, str) or not eid or eid not in files:
                    raise proto_err(method, f"{ctx}.entityId {eid!r} not found in files.")
                entity_id = eid

            if "uri" in item:
                raw_uri = item["uri"]
                if not isinstance(raw_uri, str):
                    raise proto_err(method, f"{ctx}.uri must be a file:// URI string.")
                try:
                    uri_key = MatlabSourceTable.checked_file_key(raw_uri)
                except (ValueError, OSError) as exc:
                    raise proto_err(method, f"{ctx}.uri invalid: {exc}") from exc
                uri = raw_uri

            dedup_key = (stage, code, seed_index, entity_id, uri_key)
            if dedup_key in seen_gaps:
                raise proto_err(method, f"duplicate gap at {ctx}.")
            seen_gaps.add(dedup_key)

            out.append(
                _ParsedGap(
                    stage=cast(AuthoritativeTestImpactGapStage, stage),
                    code=cast(AuthoritativeTestImpactGapCode, code),
                    seed_index=seed_index,
                    entity_id=entity_id,
                    uri=uri,
                )
            )
        return out

    @staticmethod
    def _parse_limitations(raw: object, method: str) -> tuple[AuthoritativeTestImpactLimitation, ...]:
        items = parse_string_list(raw, method, "limitations")
        if len(set(items)) != len(items) or items != sorted(items) or not set(items).issubset(_VALID_LIMITATIONS):
            raise proto_err(method, "limitations must be a distinct lexically sorted list of supported limitation codes.")
        return tuple(cast(AuthoritativeTestImpactLimitation, item) for item in items)

    @staticmethod
    def _parse_file_diagnostics(
        raw_failed: object,
        raw_skipped: object,
        method: str,
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        failed = parse_string_list(raw_failed, method, "failedFiles")
        skipped = parse_string_list(raw_skipped, method, "skippedFiles")
        if failed != sorted(failed) or skipped != sorted(skipped):
            raise proto_err(method, "failedFiles and skippedFiles must be lexically sorted.")
        failed_keys: set[str] = set()
        for idx, uri in enumerate(failed):
            try:
                key = MatlabSourceTable.checked_file_key(uri)
            except (ValueError, OSError) as exc:
                raise proto_err(method, f"failedFiles[{idx}] invalid URI: {exc}") from exc
            if key in failed_keys:
                raise proto_err(method, f"failedFiles contains duplicate file {uri!r}.")
            failed_keys.add(key)
        skipped_keys: set[str] = set()
        for idx, uri in enumerate(skipped):
            try:
                key = MatlabSourceTable.checked_file_key(uri)
            except (ValueError, OSError) as exc:
                raise proto_err(method, f"skippedFiles[{idx}] invalid URI: {exc}") from exc
            if key in skipped_keys:
                raise proto_err(method, f"skippedFiles contains duplicate file {uri!r}.")
            if key in failed_keys:
                raise proto_err(method, f"skippedFiles overlaps with failedFiles on {uri!r}.")
            skipped_keys.add(key)
        return tuple(failed), tuple(skipped)
