"""Builds immutable inverted delta segments with digest-bound cache invalidation (TRAP-54)."""

from __future__ import annotations

import hashlib
from typing import Iterable

from ..airspace_grid_store.contracts import EpochCommitMeta, EpochSnapshotBundle
from .contracts import (
    CompiledIndexSegment,
    SegmentCacheTelemetry,
    SegmentChainCycleError,
    SegmentDiffReport,
)


def verify_epoch_lineage_acyclic(headers: Iterable[EpochCommitMeta]) -> None:
    """Validate parent_epoch pointers form a strict DAG without cycles (TRAP-54)."""
    parent_map = {h.epoch_id: h.parent_epoch for h in headers}
    for epoch_id in sorted(parent_map):
        visited: list[int] = []
        seen: set[int] = set()
        cursor = epoch_id
        while cursor > 0:
            if cursor in seen:
                idx = visited.index(cursor)
                raise SegmentChainCycleError(tuple(visited[idx:] + [cursor]))
            seen.add(cursor)
            visited.append(cursor)
            cursor = parent_map.get(cursor, 0)


class DeltaSegmentBuilder:
    """Compiles active NOTAM epoch snapshots into inverted segments with strict cache invalidation."""

    def __init__(self, altitude_band_step_m: int = 300) -> None:
        self._alt_step_m = max(50, int(altitude_band_step_m))
        self._cached_segment: CompiledIndexSegment | None = None
        self._builds = 0
        self._hits = 0
        self._invalidations = 0

    def reconfigure(self, altitude_band_step_m: int) -> None:
        """Adjust altitude bucketing granularity; invalidates stale cached segments on next build."""
        step = int(altitude_band_step_m)
        if step < 50 or step > 1500:
            raise ValueError(f"altitude_band_step_m out of valid range [50, 1500]: {step}")
        self._alt_step_m = step

    def derive_signature(self, bundle: EpochSnapshotBundle, config_fingerprint: str) -> str:
        """Combine epoch ID, snapshot digest, config fingerprint, and bucketing step (TRAP-54)."""
        raw = (
            f"ep={bundle.meta.epoch_id}|snap={bundle.meta.snapshot_digest}|"
            f"op={bundle.meta.operation_kind}|cfg={config_fingerprint}|alt_step={self._alt_step_m}"
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]

    def build_or_get(
        self,
        bundle: EpochSnapshotBundle,
        config_fingerprint: str,
        epoch_headers: Iterable[EpochCommitMeta] = (),
    ) -> CompiledIndexSegment:
        """Return cached segment iff signature matches; otherwise invalidate and rebuild."""
        header_list = list(epoch_headers)
        if header_list:
            verify_epoch_lineage_acyclic(header_list)

        signature = self.derive_signature(bundle, config_fingerprint)
        if self._cached_segment is not None and self._cached_segment.cache_signature == signature:
            self._hits += 1
            return self._cached_segment._replace(cache_hit=True)

        if self._cached_segment is not None:
            self._invalidations += 1

        grid_map: dict[str, list[str]] = {}
        term_map: dict[str, list[str]] = {}
        alt_map: dict[int, list[str]] = {}
        records_by_id: dict[str, dict[str, object]] = {}

        for rec in bundle.active_records:
            nid = str(rec["notam_id"])
            records_by_id[nid] = dict(rec)

            for cell in rec.get("grid_cells", []):
                code = str(cell).upper()
                grid_map.setdefault(code, []).append(nid)

            for tok in rec.get("tokens", []):
                term = str(tok).lower()
                term_map.setdefault(term, []).append(nid)

            low_bucket = int(rec["lower_m"]) // self._alt_step_m
            high_bucket = max(low_bucket, (int(rec["upper_m"]) - 1) // self._alt_step_m)
            for b_idx in range(low_bucket, high_bucket + 1):
                alt_map.setdefault(b_idx, []).append(nid)

        tombstones = tuple(
            sorted(
                str(delta["notam_id"])
                for delta in bundle.delta_entries
                if str(delta.get("action", "")).upper() == "CANCEL"
            )
        )

        compiled = CompiledIndexSegment(
            epoch_id=bundle.meta.epoch_id,
            cache_signature=signature,
            snapshot_digest=bundle.meta.snapshot_digest,
            config_fingerprint=config_fingerprint,
            grid_postings={k: tuple(sorted(set(v))) for k, v in sorted(grid_map.items())},
            term_postings={k: tuple(sorted(set(v))) for k, v in sorted(term_map.items())},
            altitude_buckets={k: tuple(sorted(set(v))) for k, v in sorted(alt_map.items())},
            records_by_id=records_by_id,
            tombstones=tombstones,
            cache_hit=False,
        )
        self._cached_segment = compiled
        self._builds += 1
        return compiled

    def telemetry(self) -> SegmentCacheTelemetry:
        return SegmentCacheTelemetry(
            active_signature=self._cached_segment.cache_signature if self._cached_segment else "",
            builds=self._builds,
            hits=self._hits,
            invalidations=self._invalidations,
        )

    def lookup_postings(
        self,
        segment: CompiledIndexSegment,
        grid_cells: Iterable[str] = (),
        terms: Iterable[str] = (),
        altitude_range_m: tuple[int, int] | None = None,
    ) -> tuple[str, ...]:
        """Resolve deterministic candidate NOTAM IDs matching optional grid, term, and altitude filters."""
        candidate_sets: list[set[str]] = []

        normalized_cells = [str(cell).strip().upper() for cell in grid_cells if str(cell).strip()]
        if normalized_cells:
            grid_hits: set[str] = set()
            for cell_code in normalized_cells:
                grid_hits.update(segment.grid_postings.get(cell_code, ()))
            candidate_sets.append(grid_hits)

        normalized_terms = [str(term).strip().lower() for term in terms if str(term).strip()]
        if normalized_terms:
            term_hits: set[str] = set()
            for term_key in normalized_terms:
                term_hits.update(segment.term_postings.get(term_key, ()))
            candidate_sets.append(term_hits)

        if altitude_range_m is not None:
            min_alt, max_alt = int(altitude_range_m[0]), int(altitude_range_m[1])
            if min_alt > max_alt:
                min_alt, max_alt = max_alt, min_alt
            low_bucket = max(0, min_alt // self._alt_step_m)
            high_bucket = max(low_bucket, max(0, max_alt - 1) // self._alt_step_m)
            alt_hits: set[str] = set()
            for bucket_idx in range(low_bucket, high_bucket + 1):
                alt_hits.update(segment.altitude_buckets.get(bucket_idx, ()))
            candidate_sets.append(alt_hits)

        if not candidate_sets:
            return tuple(sorted(segment.records_by_id.keys()))

        merged = set.intersection(*candidate_sets)
        return tuple(sorted(merged))


def compute_segment_diff(previous: CompiledIndexSegment, current: CompiledIndexSegment) -> SegmentDiffReport:
    """Compare active document sets and grid postings between two compiled epoch segments."""
    prev_ids = set(previous.records_by_id.keys())
    curr_ids = set(current.records_by_id.keys())
    added = tuple(sorted(curr_ids - prev_ids))
    removed = tuple(sorted(prev_ids - curr_ids))
    common_ids = sorted(prev_ids & curr_ids)
    modified = tuple(
        notam_id
        for notam_id in common_ids
        if previous.records_by_id.get(notam_id) != current.records_by_id.get(notam_id)
    )
    all_grid_keys = set(previous.grid_postings.keys()) | set(current.grid_postings.keys())
    changed_grids = sum(
        1
        for grid_key in all_grid_keys
        if previous.grid_postings.get(grid_key) != current.grid_postings.get(grid_key)
    )
    return SegmentDiffReport(
        from_epoch=previous.epoch_id,
        to_epoch=current.epoch_id,
        added_ids=added,
        removed_ids=removed,
        modified_ids=modified,
        grid_delta_count=changed_grids,
    )
