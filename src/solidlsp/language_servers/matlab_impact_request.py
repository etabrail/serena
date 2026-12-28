"""Source binding for MATLAB test-impact requests."""

# SPDX-License-Identifier: MIT

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, ClassVar

from solidlsp.language_servers.matlab_selectors import MatlabSelectorEncoder, MatlabSelectorParser
from solidlsp.language_servers.matlab_sources import MatlabSourceTable
from solidlsp.language_servers.matlab_targets import MatlabTargets
from solidlsp.navigation import NamedNavigationSelector
from solidlsp.symbol_source import SymbolSourceSnapshot
from solidlsp.test_impact import TestImpactSeedSpec


@dataclass(frozen=True, kw_only=True)
class _BoundSeed:
    source_id: int
    selector: NamedNavigationSelector | None

    def encode(self) -> dict[str, Any]:
        if self.selector is None:
            return {"kind": "file", "sourceId": self.source_id}
        return {"kind": "name", "sourceId": self.source_id, "selector": MatlabSelectorEncoder.encode_action(self.selector)}


@dataclass(frozen=True, kw_only=True)
class MatlabImpactRequest:
    """Ordered seeds bound to one snapshot per physical source file."""

    METHOD: ClassVar[str] = "matlab/resolveTestImpact"

    sources: tuple[SymbolSourceSnapshot, ...]
    _seeds: tuple[_BoundSeed, ...]
    max_depth: int
    max_nodes: int

    @classmethod
    def bind(cls, targets: MatlabTargets, seeds: Sequence[TestImpactSeedSpec], *, max_depth: int, max_nodes: int) -> MatlabImpactRequest:
        """Capture each file once and retain every selection in request order."""
        sources: list[SymbolSourceSnapshot] = []
        source_ids_by_file: dict[str, int] = {}
        source_ids_by_path: dict[str, int] = {}
        bound: list[_BoundSeed] = []
        for seed in seeds:
            if not isinstance(seed, TestImpactSeedSpec):
                raise TypeError(f"Expected TestImpactSeedSpec, got {type(seed).__name__}.")

            # share a snapshot across file and name selections
            source_id = source_ids_by_path.get(seed.relative_path)
            if source_id is None:
                path = targets.resolve(seed.relative_path)
                file_key = MatlabSourceTable.file_key(path.uri)
                source_id = source_ids_by_file.get(file_key)
                if source_id is None:
                    snapshot, _ = targets.capture(path)
                    source_id = len(sources)
                    source_ids_by_file[file_key] = source_id
                    sources.append(snapshot)
                source_ids_by_path[seed.relative_path] = source_id

            # keep each selector with its source index
            selector = None if seed.name_path is None else MatlabSelectorParser.parse_action(seed.name_path)
            bound.append(_BoundSeed(source_id=source_id, selector=selector))
        return cls(sources=tuple(sources), _seeds=tuple(bound), max_depth=max_depth, max_nodes=max_nodes)

    @property
    def seed_count(self) -> int:
        return len(self._seeds)

    def source_for_seed(self, seed_index: int) -> SymbolSourceSnapshot:
        """Return the submitted source for a seed position."""
        return self.sources[self._seeds[seed_index].source_id]

    def encode(self) -> dict[str, Any]:
        """Encode source indices in the same order as the submitted snapshots."""
        return {
            "sources": [MatlabTargets.encode_source_record(snapshot) for snapshot in self.sources],
            "seeds": [seed.encode() for seed in self._seeds],
            "maxDepth": self.max_depth,
            "maxNodes": self.max_nodes,
        }
