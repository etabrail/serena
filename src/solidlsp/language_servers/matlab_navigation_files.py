"""File-grouped local entity tables for MATLAB navigation responses."""

# SPDX-License-Identifier: MIT

from __future__ import annotations

from collections.abc import Collection, Iterator
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Literal, cast, get_args

from solidlsp.language_servers.matlab_sources import MatlabSourceTable
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.ls_types import Range, SymbolKind
from solidlsp.navigation import (
    REFERENCE_ROLES,
    NavigationDeclarationRole,
    NavigationEntityKind,
    NavigationPosition,
    NavigationRange,
    ReferenceOwnerIssue,
    ReferenceRole,
)
from solidlsp.symbol_source import SymbolSourceSnapshot

ReferenceFormat = Literal["sites", "runs", "rows"]

_VALID_DECLARATION_ROLES = frozenset(get_args(NavigationDeclarationRole))
_VALID_OCCURRENCE_ROLES = REFERENCE_ROLES
_VALID_OWNER_ISSUES = frozenset(get_args(ReferenceOwnerIssue))
_VALID_SYMBOL_KIND_VALUES = frozenset(int(k) for k in SymbolKind)
_POSITION_KEYS = frozenset({"line", "character"})
_RANGE_KEYS = frozenset({"start", "end"})
_NAVIGATION_GROUP_KEYS = frozenset({"revision", "entities"})
_REFERENCE_KEYS = {
    "sites": (frozenset({"span", "role", "ownerId"}), frozenset({"span", "role", "ownerIssue"})),
    "runs": (frozenset({"spans", "role", "ownerId"}), frozenset({"spans", "role", "ownerIssue"})),
}

# Local navigation entities never repeat the URI of their enclosing file revision.
_COMMON_ENTITY_KEYS = frozenset({"id", "entityKind", "name", "namePath", "containerName", "symbolKind", "range", "selectionRange"})
_OPTIONAL_ENTITY_KEYS_BY_KIND: dict[str, frozenset[str]] = {
    "symbol": frozenset({"qualifiedName", "overloadIndex", "declarationRole"}),
    "binding": frozenset(),
    "file": frozenset({"qualifiedName"}),
    "section": frozenset({"overloadIndex"}),
}
_ALLOWED_ENTITY_KEYS_BY_KIND = {kind: _COMMON_ENTITY_KEYS | optional for kind, optional in _OPTIONAL_ENTITY_KEYS_BY_KIND.items()}


def proto_err(method: str, detail: str) -> SolidLSPException:
    return SolidLSPException(f"Invalid {method} response: {detail}")


def validate_lsp_range(value: object, method: str, context: str, *, exact_keys: bool = True) -> Range:
    if not isinstance(value, dict) or (exact_keys and value.keys() != _RANGE_KEYS):
        raise proto_err(method, f"malformed range in {context}")
    range_dict = cast(dict[str, Any], value)
    coords: list[tuple[int, int]] = []
    for endpoint in ("start", "end"):
        pos = range_dict.get(endpoint)
        if not isinstance(pos, dict) or (exact_keys and pos.keys() != _POSITION_KEYS):
            raise proto_err(method, f"malformed range.{endpoint} in {context}")
        pos_dict = cast(dict[str, Any], pos)
        line = pos_dict.get("line")
        character = pos_dict.get("character")
        if type(line) is not int or line < 0 or type(character) is not int or character < 0:
            raise proto_err(method, f"invalid range.{endpoint} coordinates in {context}")
        coords.append((line, character))
    if coords[0] > coords[1]:
        raise proto_err(method, f"reversed range in {context}")
    return cast(Range, range_dict)


@lru_cache(maxsize=8192)
def _navigation_range(start_line: int, start_character: int, end_line: int, end_character: int) -> NavigationRange:
    """Share immutable UTF-16 coordinates across navigation responses."""
    return NavigationRange(
        start=NavigationPosition(line=start_line, character=start_character),
        end=NavigationPosition(line=end_line, character=end_character),
    )


def parse_range(raw: object, method: str, ctx: str) -> NavigationRange:
    valid = validate_lsp_range(raw, method, ctx, exact_keys=True)
    start, end = valid["start"], valid["end"]
    return _navigation_range(start["line"], start["character"], end["line"], end["character"])


def parse_string_list(value: object, method: str, field_name: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise proto_err(method, f"'{field_name}' must be a list of strings")
    return list(cast(list[str], value))


def range_within(inner: NavigationRange, outer: NavigationRange) -> bool:
    """Return whether both endpoints of a range lie inside another range."""
    return (outer.start.line, outer.start.character) <= (inner.start.line, inner.start.character) and (
        inner.end.line,
        inner.end.character,
    ) <= (outer.end.line, outer.end.character)


@dataclass(frozen=True, kw_only=True)
class MatlabNavigationEntity:
    """One local wire entity without a URI; its owning group supplies the revision URI."""

    id: str
    entity_kind: NavigationEntityKind
    name: str
    name_path: str
    container_name: str
    symbol_kind: SymbolKind
    range: NavigationRange
    selection_range: NavigationRange
    qualified_name: str | None = None
    overload_index: int | None = None
    declaration_role: NavigationDeclarationRole | None = None


@dataclass(frozen=True, kw_only=True)
class MatlabUnresolvedOwner:
    """Closed structural issue explaining why a verified reference has no physical owner."""

    issue: ReferenceOwnerIssue


@dataclass(frozen=True, kw_only=True, slots=True)
class MatlabReferenceRun:
    """Consecutive ranges with one role and one physical owner or unresolved issue."""

    ranges: tuple[NavigationRange, ...]
    role: ReferenceRole
    owner: str | MatlabUnresolvedOwner


@dataclass(frozen=True, kw_only=True)
class MatlabNavigationFileGroup:
    """One canonical file revision and the local entities and reference runs retained for it."""

    uri: str
    entities: tuple[MatlabNavigationEntity, ...]
    runs: tuple[MatlabReferenceRun, ...]


class MatlabNavigationFiles:
    """Decode and validate the file-grouped local entity table of one navigation response."""

    _COORDINATES_PER_BLOCK = 64 * 4
    _REUSED_ROWS = 1024

    def __init__(
        self,
        raw_files: object,
        method: str,
        source: SymbolSourceSnapshot | None = None,
        *,
        sources: Collection[SymbolSourceSnapshot] | None = None,
        reference_format: ReferenceFormat | None = None,
    ) -> None:
        self._method = method
        if not isinstance(raw_files, list):
            raise proto_err(method, "'files' must be a list.")

        raw_groups = cast(list[dict[str, Any]], raw_files)
        parse_entity = self._parse_entity_row if reference_format == "rows" else self._parse_entity
        records: Literal["sites", "runs"] | None = "runs" if reference_format == "rows" else reference_format
        expected_group_keys = _NAVIGATION_GROUP_KEYS | {records} if records else _NAVIGATION_GROUP_KEYS
        for idx, raw_group in enumerate(raw_files):
            if not isinstance(raw_group, dict):
                raise proto_err(method, f"files[{idx}] must be an object.")
            group = cast(dict[str, Any], raw_group)
            if group.keys() != expected_group_keys:
                raise proto_err(method, f"files[{idx}] must contain exactly {sorted(expected_group_keys)}.")
            if not isinstance(group["entities"], list):
                raise proto_err(method, f"files[{idx}].entities must be a list.")
            if records and not isinstance(group[records], list):
                raise proto_err(method, f"files[{idx}].{records} must be a list.")

        self._sources = MatlabSourceTable([group["revision"] for group in raw_groups], method, source, sources=sources)

        self._entities_by_id: dict[str, MatlabNavigationEntity] = {}
        self._group_uri_by_entity_id: dict[str, str] = {}
        groups: list[MatlabNavigationFileGroup] = []
        for idx, raw_group in enumerate(raw_groups):
            uri = cast(str, raw_group["revision"]["uri"])
            entities: list[MatlabNavigationEntity] = []
            for eidx, raw_ent in enumerate(raw_group["entities"]):
                entity = parse_entity(raw_ent, method, f"files[{idx}].entities[{eidx}]")
                if entity.id in self._entities_by_id:
                    raise proto_err(method, f"duplicate entity id {entity.id!r}.")
                self._entities_by_id[entity.id] = entity
                self._group_uri_by_entity_id[entity.id] = uri
                entities.append(entity)

            runs: tuple[MatlabReferenceRun, ...] = ()
            if records:
                runs = tuple(self._parse_reference_runs(raw_group[records], records, method, idx))
                if not entities and not runs:
                    raise proto_err(method, f"files[{idx}] has neither entities nor sites.")
            elif not entities:
                raise proto_err(method, f"files[{idx}].entities must not be empty.")
            if runs:
                seen_ranges: set[tuple[int, int, int, int]] = set()
                for run in runs:
                    for span in run.ranges:
                        range_key = (span.start.line, span.start.character, span.end.line, span.end.character)
                        if range_key in seen_ranges:
                            raise proto_err(method, f"duplicate reference range in files[{idx}] at site {len(seen_ranges)}.")
                        seen_ranges.add(range_key)
                    if isinstance(run.owner, str) and self._group_uri_by_entity_id.get(run.owner) != uri:
                        raise proto_err(method, f"reference owner {run.owner!r} must identify an entity in the same file group.")
            groups.append(MatlabNavigationFileGroup(uri=uri, entities=tuple(entities), runs=runs))
        self._groups = tuple(groups)

    @property
    def groups(self) -> tuple[MatlabNavigationFileGroup, ...]:
        """File groups in wire order."""
        return self._groups

    @property
    def sources(self) -> MatlabSourceTable:
        """Revision table reused for workspace admission."""
        return self._sources

    def __bool__(self) -> bool:
        return bool(self._groups)

    def __contains__(self, entity_id: str) -> bool:
        return entity_id in self._entities_by_id

    def entity(self, entity_id: str, context: str = "entityId") -> MatlabNavigationEntity:
        entity = self._entities_by_id.get(entity_id)
        if entity is None:
            raise proto_err(self._method, f"{context} {entity_id!r} not found in files.")
        return entity

    def entity_uri(self, entity_id: str) -> str:
        """Return the exact revision URI of the group owning the entity."""
        return self._group_uri_by_entity_id[entity_id]

    def require_exact_coverage(self, referenced_ids: Collection[str]) -> None:
        """Check before project filtering that emitted entities equal the referenced IDs exactly."""
        if set(referenced_ids) != self._entities_by_id.keys():
            raise proto_err(self._method, "file entities must match the referenced entity IDs 1-to-1.")

    def _parse_entity_row(self, raw: object, method: str, ctx: str) -> MatlabNavigationEntity:
        """Decode the fixed fields and two UTF-16 ranges of a reference entity."""
        if not isinstance(raw, list) or len(raw) != 17:
            raise proto_err(method, f"{ctx} must be a 17-element entity row.")

        # keep a scan larger than the cache from evicting its own prefix
        if len(self._entities_by_id) >= self._REUSED_ROWS:
            return self._expand_entity(method, ctx, *raw)
        try:
            return self._cached_entity(method, ctx, *raw)
        except TypeError as exc:
            raise proto_err(method, f"{ctx} must contain scalar fields.") from exc

    @staticmethod
    @lru_cache(maxsize=_REUSED_ROWS, typed=True)
    def _cached_entity(method: str, ctx: str, *row: Any) -> MatlabNavigationEntity:
        return MatlabNavigationFiles._expand_entity(method, ctx, *row)

    @staticmethod
    def _expand_entity(method: str, ctx: str, *row: Any) -> MatlabNavigationEntity:
        def span(i: int) -> Range:
            return {
                "start": {"line": row[i], "character": row[i + 1]},
                "end": {"line": row[i + 2], "character": row[i + 3]},
            }

        entity: dict[str, Any] = {
            "id": row[0],
            "entityKind": row[1],
            "name": row[2],
            "namePath": row[3],
            "containerName": row[4],
            "symbolKind": row[5],
            "range": span(9),
            "selectionRange": span(13),
        }
        for i, key in enumerate(("qualifiedName", "overloadIndex", "declarationRole"), 6):
            if row[i] is not None:
                entity[key] = row[i]
        return MatlabNavigationFiles._parse_entity(entity, method, ctx)

    @staticmethod
    def _parse_entity(raw_item: object, method: str, ctx: str) -> MatlabNavigationEntity:
        if not isinstance(raw_item, dict):
            raise proto_err(method, f"{ctx} must be an object.")
        item = cast(dict[str, Any], raw_item)
        kind = item.get("entityKind")
        if not isinstance(kind, str) or kind not in _OPTIONAL_ENTITY_KEYS_BY_KIND:
            raise proto_err(method, f"{ctx}.entityKind invalid: {kind!r}.")

        keys = item.keys()
        if not keys >= _COMMON_ENTITY_KEYS:
            missing = _COMMON_ENTITY_KEYS - keys
            raise proto_err(method, f"{ctx} missing required keys {sorted(missing)}.")
        if not keys <= _ALLOWED_ENTITY_KEYS_BY_KIND[kind]:
            extra = keys - _ALLOWED_ENTITY_KEYS_BY_KIND[kind]
            raise proto_err(method, f"{ctx} ({kind}) has disallowed keys {sorted(extra)}.")

        for key in keys:
            if item[key] is None:
                raise proto_err(method, f"{ctx}.{key} must not be null.")

        eid = item["id"]
        if not isinstance(eid, str) or not eid:
            raise proto_err(method, f"{ctx}.id must be a non-empty string.")
        name = item["name"]
        name_path = item["namePath"]
        container_name = item["containerName"]
        if not isinstance(name, str) or not name or not isinstance(name_path, str) or not name_path or not isinstance(container_name, str):
            raise proto_err(method, f"{ctx} has invalid name/namePath/containerName.")

        sym_kind = item["symbolKind"]
        if type(sym_kind) is not int or sym_kind not in _VALID_SYMBOL_KIND_VALUES:
            raise proto_err(method, f"{ctx}.symbolKind invalid: {sym_kind!r}.")

        ent_range = parse_range(item["range"], method, f"{ctx}.range")
        sel_range = parse_range(item["selectionRange"], method, f"{ctx}.selectionRange")
        if not range_within(sel_range, ent_range):
            raise proto_err(method, f"{ctx}.selectionRange must lie within range.")

        qual_name: str | None = None
        if "qualifiedName" in item:
            if not isinstance(item["qualifiedName"], str) or not item["qualifiedName"]:
                raise proto_err(method, f"{ctx}.qualifiedName must be a non-empty string.")
            qual_name = item["qualifiedName"]

        overload_idx: int | None = None
        if "overloadIndex" in item:
            ov = item["overloadIndex"]
            if type(ov) is not int or ov < 0:
                raise proto_err(method, f"{ctx}.overloadIndex must be a non-negative int.")
            overload_idx = ov

        decl_role: NavigationDeclarationRole | None = None
        if "declarationRole" in item:
            dr = item["declarationRole"]
            if not isinstance(dr, str) or dr not in _VALID_DECLARATION_ROLES:
                raise proto_err(method, f"{ctx}.declarationRole invalid: {dr!r}.")
            decl_role = cast(NavigationDeclarationRole, dr)

        return MatlabNavigationEntity(
            id=eid,
            entity_kind=cast(NavigationEntityKind, kind),
            name=name,
            name_path=name_path,
            container_name=container_name,
            symbol_kind=SymbolKind(sym_kind),
            range=ent_range,
            selection_range=sel_range,
            qualified_name=qual_name,
            overload_index=overload_idx,
            declaration_role=decl_role,
        )

    @classmethod
    def _parse_reference_runs(
        cls, records: list[object], reference_format: Literal["sites", "runs"], method: str, file_index: int
    ) -> Iterator[MatlabReferenceRun]:
        """Keep ranges in wire order and bind each owner within its file revision."""
        resolved, unresolved = _REFERENCE_KEYS[reference_format]
        for index, raw in enumerate(records):
            context = f"files[{file_index}].{reference_format}[{index}]"
            if not isinstance(raw, dict) or (raw.keys() != resolved and raw.keys() != unresolved):
                raise proto_err(method, f"{context} does not match the expected site keys.")
            item = cast(dict[str, Any], raw)
            role = item["role"]
            if not isinstance(role, str) or role not in _VALID_OCCURRENCE_ROLES:
                raise proto_err(method, f"{context}.role invalid: {role!r}.")

            # read the local owner ID or the reason for unresolved ownership
            owner: str | MatlabUnresolvedOwner
            if "ownerId" in item:
                owner_id = item["ownerId"]
                if not isinstance(owner_id, str) or not owner_id:
                    raise proto_err(method, f"{context}.ownerId must be a non-empty string.")
                owner = owner_id
            else:
                issue = item["ownerIssue"]
                if not isinstance(issue, str) or issue not in _VALID_OWNER_ISSUES:
                    raise proto_err(method, f"{context}.ownerIssue invalid: {issue!r}.")
                owner = MatlabUnresolvedOwner(issue=cast(ReferenceOwnerIssue, issue))

            # read one LSP range or a run of UTF-16 coordinate quadruples
            if reference_format == "sites":
                yield MatlabReferenceRun(
                    ranges=(parse_range(item["span"], method, f"{context}.span"),), role=cast(ReferenceRole, role), owner=owner
                )
                continue
            spans = item["spans"]
            if not isinstance(spans, list) or not spans or len(spans) % 4 or not all(type(n) is int for n in spans):
                raise proto_err(method, f"{context}.spans must contain integer coordinate quadruples.")
            size = cls._COORDINATES_PER_BLOCK
            try:
                for i in range(0, len(spans), size):
                    ranges = cls._expand_ranges(tuple(spans[i : i + size]))
                    yield MatlabReferenceRun(ranges=ranges, role=cast(ReferenceRole, role), owner=owner)
            except ValueError as exc:
                raise proto_err(method, f"invalid range in {context}: {exc}") from exc

    @staticmethod
    @lru_cache(maxsize=256)
    def _expand_ranges(spans: tuple[int, ...]) -> tuple[NavigationRange, ...]:
        """Share immutable coordinates across files without retaining response metadata."""
        return tuple(
            NavigationRange(
                start=NavigationPosition(line=spans[i], character=spans[i + 1]),
                end=NavigationPosition(line=spans[i + 2], character=spans[i + 3]),
            )
            for i in range(0, len(spans), 4)
        )
