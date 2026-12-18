"""Decode a MATLAB struct shape relative to the selected variable or substructure."""

# SPDX-License-Identifier: MIT

from dataclasses import dataclass
from typing import Any, Protocol, cast

from solidlsp.ls import (
    FieldCoverageCause,
    FieldPathCompletenessStatus,
    FieldSite,
    StructFieldConsumption,
    StructFieldPresence,
    StructShapeFieldNode,
    StructShapeSiteMode,
)
from solidlsp.ls_exceptions import SolidLSPException


class StructShapeSources(Protocol):
    """Bind each contributing source and verify its sampled sites."""

    def admit_shape_source(self, source_id: int) -> bool: ...

    def read_shape_site(self, raw: object, label: str) -> FieldSite | None: ...


@dataclass(kw_only=True)
class _OmittedCounts:
    """Confirmed occurrences without a sampled location for this field."""

    producers: int = 0
    readers: int = 0
    checks: int = 0


@dataclass(frozen=True, kw_only=True)
class DecodedStructShape:
    """Tree and occurrence totals after project filtering."""

    fields: dict[str, StructShapeFieldNode]
    field_count: int
    dropped_producers: int
    dropped_consumers: int


@dataclass(frozen=True, kw_only=True)
class _SiteGroup:
    """Total occurrences before sampling and the sites retained after filtering."""

    count: int
    filtered_samples: int
    sites: list[FieldSite]


class MatlabStructShapeDecoder:
    """Resolve context references and derive field identities in one depth-first traversal."""

    RPC_NAME = "matlab/structShapeWithStatus"
    _MAX_NODE_CAP = 500
    _NODE_KEYS = frozenset(
        {
            "produced",
            "consumed",
            "hasExistenceCheck",
            "status",
            "children",
        }
    )
    _SITE_KEYS = frozenset({"producers", "readers", "existenceChecks"})
    _VALID_NODE_STATUSES = frozenset({"complete", "partial"})
    _VALID_PRESENCE = frozenset({"always", "conditional", "never"})
    _VALID_CONSUMPTION = frozenset({"required", "optional", "never"})

    def __init__(
        self,
        sources: StructShapeSources,
        max_depth: int,
        *,
        site_mode: StructShapeSiteMode,
    ) -> None:
        self._sampled = site_mode == "sampled"
        self._allowed_keys = self._NODE_KEYS | {"truncatedByDepth", "omittedBySource"} | (self._SITE_KEYS if self._sampled else frozenset())
        self._sources = sources
        self._max_depth = max_depth
        self._field_count = 0
        self._dropped_producers = 0
        self._dropped_consumers = 0
        self._has_partial_node = False

    def decode(self, raw_fields: object, causes: tuple[FieldCoverageCause, ...]) -> DecodedStructShape:
        """Check all nodes and context references in one response."""
        fields = self._parse_fields(raw_fields, ())
        if not causes and self._has_partial_node:
            raise SolidLSPException(f"Invalid {self.RPC_NAME} response: complete results cannot contain partial field nodes.")
        if any(c.kind == "field_limit" for c in causes) and self._field_count != self._MAX_NODE_CAP:
            raise SolidLSPException(f"Invalid {self.RPC_NAME} response: field_limit requires {self._MAX_NODE_CAP} fields.")
        return DecodedStructShape(
            fields=fields,
            field_count=self._field_count,
            dropped_producers=self._dropped_producers,
            dropped_consumers=self._dropped_consumers,
        )

    def _parse_omissions(self, node: dict[str, Any], path: str) -> _OmittedCounts:
        """Sum unsampled occurrences and account for excluded sources."""
        counts = _OmittedCounts()
        if "omittedBySource" not in node:
            return counts
        raw = node["omittedBySource"]
        error = f"Invalid {self.RPC_NAME} response: invalid omittedBySource at {path!r}."
        if not isinstance(raw, list) or not raw:
            raise SolidLSPException(error)

        # register each contributor even when none of its sites were sampled
        seen: set[int] = set()
        for item in raw:
            if (
                not isinstance(item, dict)
                or "sourceId" not in item
                or not item.keys() <= {"sourceId", "producers", "readers", "existenceChecks"}
            ):
                raise SolidLSPException(error)
            row = cast(dict[str, object], item)
            source_id = row["sourceId"]
            if type(source_id) is not int or source_id in seen:
                raise SolidLSPException(error)
            producers, readers, checks = row.get("producers", 0), row.get("readers", 0), row.get("existenceChecks", 0)
            if type(producers) is not int or type(readers) is not int or type(checks) is not int:
                raise SolidLSPException(error)
            if min(producers, readers, checks) < 0 or producers + readers + checks == 0:
                raise SolidLSPException(error)
            seen.add(source_id)
            counts.producers += producers
            counts.readers += readers
            counts.checks += checks
            if not self._sources.admit_shape_source(source_id):
                self._dropped_producers += producers
                self._dropped_consumers += readers + checks
        return counts

    def _parse_sites(self, node: dict[str, Any], role: str, omitted: int, path: str, *, allowed: bool, limit: int) -> _SiteGroup:
        """Account for every occurrence before filtering the requested samples."""
        label = f"{path}.{role}"
        raw_sites = node.get(role, []) if self._sampled else []
        if self._sampled and (not isinstance(raw_sites, list) or len(raw_sites) > limit or (omitted and len(raw_sites) < limit)):
            raise SolidLSPException(f"Invalid {self.RPC_NAME} response: invalid site sample for {label}.")
        count = len(raw_sites) + omitted
        if not allowed and count:
            raise SolidLSPException(f"Invalid {self.RPC_NAME} response: field metadata forbids occurrences in {label}.")

        # retain only admitted sites and count each filtered sample once
        sites: list[FieldSite] = []
        for raw_item in raw_sites:
            site = self._sources.read_shape_site(raw_item, label)
            if site is not None:
                sites.append(site)
        return _SiteGroup(count=count, filtered_samples=len(raw_sites) - len(sites), sites=sites)

    def _parse_fields(self, raw_fields: object, prefix: tuple[str, ...]) -> dict[str, StructShapeFieldNode]:
        if not isinstance(raw_fields, dict):
            raise SolidLSPException(f"Invalid {self.RPC_NAME} response: 'fields'/'children' must be an object")
        if raw_fields and len(prefix) >= self._max_depth:
            raise SolidLSPException(f"Invalid {self.RPC_NAME} response: field tree exceeds maximum depth {self._max_depth}")

        parsed: dict[str, StructShapeFieldNode] = {}
        for key, raw_node in raw_fields.items():
            if not isinstance(key, str) or not key:
                raise SolidLSPException(f"Invalid {self.RPC_NAME} response: field map key must be a non-empty string")
            self._field_count += 1
            if self._field_count > self._MAX_NODE_CAP:
                raise SolidLSPException(f"Invalid {self.RPC_NAME} response: field node count exceeds cap ({self._MAX_NODE_CAP})")
            path = (*prefix, key)
            parsed[key] = self._parse_node(raw_node, path)
        return parsed

    def _parse_node(self, raw: object, path: tuple[str, ...]) -> StructShapeFieldNode:
        relative_path = ".".join(path)
        if not isinstance(raw, dict) or not raw.keys() <= self._allowed_keys:
            raise SolidLSPException(f"Invalid {self.RPC_NAME} response: unexpected field node keys at {relative_path!r}")
        node = cast(dict[str, Any], raw)
        raw_produced = node.get("produced", "never")
        raw_consumed = node.get("consumed", "never")
        has_existence_check = node.get("hasExistenceCheck", False)
        raw_node_status = node.get("status", "complete")
        if (
            not isinstance(raw_produced, str)
            or raw_produced not in self._VALID_PRESENCE
            or not isinstance(raw_consumed, str)
            or raw_consumed not in self._VALID_CONSUMPTION
            or type(has_existence_check) is not bool
            or not isinstance(raw_node_status, str)
            or raw_node_status not in self._VALID_NODE_STATUSES
        ):
            raise SolidLSPException(f"Invalid {self.RPC_NAME} response: malformed field node metadata at {relative_path!r}")

        truncated_by_depth = node.get("truncatedByDepth", False)
        if type(truncated_by_depth) is not bool:
            raise SolidLSPException(f"Invalid {self.RPC_NAME} response: {relative_path}.truncatedByDepth must be a boolean")

        # a filtered descendant also makes each of its ancestors partial
        before = self._dropped_producers + self._dropped_consumers
        omitted = self._parse_omissions(node, relative_path)
        producers = self._parse_sites(node, "producers", omitted.producers, relative_path, allowed=raw_produced != "never", limit=3)
        readers = self._parse_sites(node, "readers", omitted.readers, relative_path, allowed=raw_consumed != "never", limit=3)
        checks = self._parse_sites(node, "existenceChecks", omitted.checks, relative_path, allowed=has_existence_check, limit=2)
        self._dropped_producers += producers.filtered_samples
        self._dropped_consumers += readers.filtered_samples + checks.filtered_samples
        children = self._parse_fields(node.get("children", {}), path)
        self._has_partial_node |= raw_node_status == "partial"
        filtered = self._dropped_producers + self._dropped_consumers > before
        effective_node_status: FieldPathCompletenessStatus = "partial" if filtered or raw_node_status == "partial" else "complete"
        return StructShapeFieldNode(
            name=path[-1],
            path=relative_path,
            produced=cast(StructFieldPresence, raw_produced),
            consumed=cast(StructFieldConsumption, raw_consumed),
            has_existence_check=has_existence_check,
            status=effective_node_status,
            truncated_by_depth=truncated_by_depth,
            producer_count=producers.count,
            reader_count=readers.count,
            existence_check_count=checks.count,
            producers=producers.sites,
            readers=readers.sites,
            existence_checks=checks.sites,
            children=children,
        )
