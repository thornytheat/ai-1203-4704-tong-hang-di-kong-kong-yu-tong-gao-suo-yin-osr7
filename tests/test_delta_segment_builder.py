"""Unit tests for M3 delta_segment_builder (TRAP-54)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from airline_notam_index.airspace_grid_store import AirspaceGridStore, EpochCommitMeta
from airline_notam_index.delta_segment_builder import (
    DeltaSegmentBuilder,
    SegmentChainCycleError,
    compute_segment_diff,
)
from airline_notam_index.delta_segment_builder.service import verify_epoch_lineage_acyclic
from airline_notam_index.notam_parser import parse_single_notam


def _parsed(notam_id: str, action: str = "UPSERT", grid: str = "G31N-121E-L01"):
    rec, err = parse_single_notam(
        {
            "notam_id": notam_id,
            "action": action,
            "grid_cells": [grid],
            "lower_m": 100,
            "upper_m": 750,
            "effective_at": "2026-12-03T01:00:00Z",
            "expiry_at": "2026-12-03T05:00:00Z",
            "restriction_type": "RESTRICTED",
            "summary": f"低空管制 {notam_id}",
        }
    )
    assert err is None and rec is not None
    return rec


class TestDeltaSegmentBuilder(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = AirspaceGridStore(Path(self._tmp.name) / "seg.db")
        self.builder = DeltaSegmentBuilder(altitude_band_step_m=300)
        self.store.apply_delta_publish(0, "B1", "atc", [_parsed("A2026-0101")])

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_build_and_hit_segment_cache_on_same_epoch_and_config(self) -> None:
        """Repeated reads against identical epoch and config digest hit the compiled segment cache."""
        b1 = self.store.load_epoch_bundle(1)
        assert b1 is not None
        s1 = self.builder.build_or_get(b1, config_fingerprint="cfg-fp-1", epoch_headers=self.store.list_epochs())
        s2 = self.builder.build_or_get(b1, config_fingerprint="cfg-fp-1", epoch_headers=self.store.list_epochs())
        self.assertFalse(s1.cache_hit)
        self.assertTrue(s2.cache_hit)
        self.assertEqual(s1.cache_signature, s2.cache_signature)
        self.assertIn("A2026-0101", s1.grid_postings["G31N-121E-L01"])

    def test_trap54_cache_invalidates_when_epoch_advances(self) -> None:
        """TRAP-54: Publishing epoch 2 invalidates epoch 1 segment cache and exposes new NOTAM postings."""
        b1 = self.store.load_epoch_bundle(1)
        assert b1 is not None
        s1 = self.builder.build_or_get(b1, config_fingerprint="cfg-fp-1")

        self.store.apply_delta_publish(1, "B2", "atc", [_parsed("A2026-0102", grid="G31N-121E-L02")])
        b2 = self.store.load_epoch_bundle(2)
        assert b2 is not None
        s2 = self.builder.build_or_get(b2, config_fingerprint="cfg-fp-1")

        self.assertFalse(s2.cache_hit)
        self.assertNotEqual(s1.cache_signature, s2.cache_signature)
        self.assertIn("A2026-0102", s2.grid_postings["G31N-121E-L02"])
        self.assertEqual(self.builder.telemetry().invalidations, 1)

    def test_trap54_cache_invalidates_when_config_or_bucket_step_changes(self) -> None:
        """TRAP-54: Changing config fingerprint or altitude_band_step_m forces cache invalidation."""
        b1 = self.store.load_epoch_bundle(1)
        assert b1 is not None
        s1 = self.builder.build_or_get(b1, config_fingerprint="cfg-v1")
        s_cfg = self.builder.build_or_get(b1, config_fingerprint="cfg-v2")
        self.assertFalse(s_cfg.cache_hit)
        self.assertNotEqual(s1.cache_signature, s_cfg.cache_signature)

        self.builder.reconfigure(altitude_band_step_m=150)
        s_step = self.builder.build_or_get(b1, config_fingerprint="cfg-v2")
        self.assertFalse(s_step.cache_hit)
        self.assertNotEqual(s_cfg.cache_signature, s_step.cache_signature)
        self.assertGreater(len(s_step.altitude_buckets), len(s_cfg.altitude_buckets))

    def test_trap54_epoch_lineage_cycle_detection_blocks_corrupted_chain(self) -> None:
        """TRAP-54: Cyclic parent_epoch pointers raise SegmentChainCycleError."""
        cyclic_headers = [
            EpochCommitMeta(1, 2, "B1", "DELTA_PUBLISH", "u", "", "d1", 1, "2026-12-03T00:00:00Z"),
            EpochCommitMeta(2, 1, "B2", "DELTA_PUBLISH", "u", "", "d2", 1, "2026-12-03T00:01:00Z"),
        ]
        with self.assertRaises(SegmentChainCycleError) as ctx:
            verify_epoch_lineage_acyclic(cyclic_headers)
        self.assertEqual(ctx.exception.cycle_epochs[0], ctx.exception.cycle_epochs[-1])

    def test_cancel_delta_populates_tombstones_in_segment(self) -> None:
        """CANCEL delta records appear in compiled segment tombstones and disappear from postings."""
        self.store.apply_delta_publish(1, "B-CXL", "atc", [_parsed("A2026-0101", action="CANCEL")])
        b2 = self.store.load_epoch_bundle(2)
        assert b2 is not None
        seg = self.builder.build_or_get(b2, config_fingerprint="cfg-v1")
        self.assertEqual(seg.tombstones, ("A2026-0101",))
        self.assertNotIn("A2026-0101", seg.records_by_id)

    def test_reconfigure_out_of_bounds_raises_value_error(self) -> None:
        """Invalid altitude bucketing step outside [50, 1500] raises ValueError."""
        with self.assertRaises(ValueError):
            self.builder.reconfigure(altitude_band_step_m=10)

    def test_lookup_postings_and_segment_diff(self) -> None:
        """Posting lookup intersects grid/altitude filters and diff reports added/modified IDs."""
        bundle_first = self.store.load_epoch_bundle(1)
        assert bundle_first is not None
        seg_first = self.builder.build_or_get(bundle_first, config_fingerprint="cfg-v1")

        self.store.apply_delta_publish(
            1,
            "B-DIFF",
            "atc",
            [_parsed("A2026-0102", grid="G31N-121E-L02")],
        )
        bundle_second = self.store.load_epoch_bundle(2)
        assert bundle_second is not None
        seg_second = self.builder.build_or_get(bundle_second, config_fingerprint="cfg-v1")

        matched = self.builder.lookup_postings(
            seg_second,
            grid_cells=["G31N-121E-L02"],
            altitude_range_m=(200, 600),
        )
        self.assertEqual(matched, ("A2026-0102",))
        diff_report = compute_segment_diff(seg_first, seg_second)
        self.assertEqual(diff_report.added_ids, ("A2026-0102",))
        self.assertEqual(diff_report.removed_ids, ())
        self.assertEqual(diff_report.grid_delta_count, 1)


if __name__ == "__main__":
    unittest.main()
