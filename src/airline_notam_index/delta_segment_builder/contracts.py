"""Contracts for immutable inverted delta segments and cache invalidation telemetry."""

from __future__ import annotations

from typing import Any, NamedTuple


class SegmentChainCycleError(ValueError):
    """Raised when epoch lineage links contain a cycle or invalid parent pointer."""

    def __init__(self, cycle_epochs: tuple[int, ...]) -> None:
        self.cycle_epochs = cycle_epochs
        super().__init__(f"Cyclic epoch parent lineage detected: {cycle_epochs}")


class CompiledIndexSegment(NamedTuple):
    """Immutable inverted postings structure compiled for a specific epoch and config digest."""

    epoch_id: int
    cache_signature: str
    snapshot_digest: str
    config_fingerprint: str
    grid_postings: dict[str, tuple[str, ...]]
    term_postings: dict[str, tuple[str, ...]]
    altitude_buckets: dict[int, tuple[str, ...]]
    records_by_id: dict[str, dict[str, Any]]
    tombstones: tuple[str, ...]
    cache_hit: bool

    def summary_dict(self) -> dict[str, Any]:
        return {
            "epoch_id": self.epoch_id,
            "cache_signature": self.cache_signature,
            "snapshot_digest": self.snapshot_digest,
            "config_fingerprint": self.config_fingerprint,
            "active_docs": len(self.records_by_id),
            "grid_keys": len(self.grid_postings),
            "term_keys": len(self.term_postings),
            "tombstones": list(self.tombstones),
            "cache_hit": self.cache_hit,
        }


class SegmentCacheTelemetry(NamedTuple):
    """Counters tracking segment builds, cache hits, and invalidations (TRAP-54)."""

    active_signature: str
    builds: int
    hits: int
    invalidations: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "active_signature": self.active_signature,
            "builds": self.builds,
            "hits": self.hits,
            "invalidations": self.invalidations,
        }


class SegmentDiffReport(NamedTuple):
    """Deterministic delta summary comparing two compiled NOTAM index segments."""

    from_epoch: int
    to_epoch: int
    added_ids: tuple[str, ...]
    removed_ids: tuple[str, ...]
    modified_ids: tuple[str, ...]
    grid_delta_count: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "from_epoch": self.from_epoch,
            "to_epoch": self.to_epoch,
            "added_ids": list(self.added_ids),
            "removed_ids": list(self.removed_ids),
            "modified_ids": list(self.modified_ids),
            "grid_delta_count": self.grid_delta_count,
        }
