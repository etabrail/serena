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
)
from solidlsp.ls_exceptions import SolidLSPException


class StructShapeSources(Protocol):
    """Register a site for verification against its admitted source."""

    def read_shape_site(self, raw: object, label: str) -> FieldSite | None: ...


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
            "producerCount",
            "readerCount",
            "existenceCheckCount",
            "producers",
            "readers",
            "existenceChecks",
            "children",
        }
    )
    _TRUNCATION_KEYS = _NODE_KEYS | {"truncatedByDepth"}
    _VALID_NODE_STATUSES = frozenset({"complete", "partial"})
    _VALID_PRESENCE = frozenset({"always", "conditional", "never"})
    _VALID_CONSUMPTION = frozenset({"required", "optional", "never"})

    def __init__(
        self,
        sources: StructShapeSources,
        max_depth: int,
    ) -> None:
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

    def _parse_sites(self, raw_sites: object, count: object, label: str, *, allowed: bool, producer: bool = False) -> _SiteGroup:
        """Resolve references in first-use order and account for each excluded occurrence."""
        if type(count) is not int or count < 0:
            raise SolidLSPException(f"Invalid {self.RPC_NAME} response: invalid occurrence count for {label}.")
        if not isinstance(raw_sites, list) or len(raw_sites) > count:
            raise SolidLSPException(f"Invalid {self.RPC_NAME} response: invalid site sample for {label}.")
        if not allowed and count:
            raise SolidLSPException(f"Invalid {self.RPC_NAME} response: field metadata forbids occurrences in {label}.")

        sites: list[FieldSite] = []
        for raw_item in raw_sites:
            site = self._sources.read_shape_site(raw_item, label)
            if site is not None:
                sites.append(site)
            elif producer:
                self._dropped_producers += 1
            else:
                self._dropped_consumers += 1
        return _SiteGroup(count=count, sites=sites)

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
        if not isinstance(raw, dict) or raw.keys() not in (self._NODE_KEYS, self._TRUNCATION_KEYS):
            raise SolidLSPException(f"Invalid {self.RPC_NAME} response: unexpected field node keys at {relative_path!r}")
        node = cast(dict[str, Any], raw)
        raw_produced = node["produced"]
        raw_consumed = node["consumed"]
        has_existence_check = node["hasExistenceCheck"]
        raw_node_status = node["status"]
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
        producers = self._parse_sites(
            node["producers"], node["producerCount"], f"{relative_path}.producers", allowed=raw_produced != "never", producer=True
        )
        readers = self._parse_sites(node["readers"], node["readerCount"], f"{relative_path}.readers", allowed=raw_consumed != "never")
        checks = self._parse_sites(
            node["existenceChecks"], node["existenceCheckCount"], f"{relative_path}.existenceChecks", allowed=has_existence_check
        )
        children = self._parse_fields(node["children"], path)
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
