"""Unit tests for M4 epoch_rollback_ctl."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from airline_notam_index.airspace_grid_store import AirspaceGridStore, StaleEpochWriteError
from airline_notam_index.delta_segment_builder import DeltaSegmentBuilder
from airline_notam_index.epoch_rollback_ctl import (
    EpochRollbackController,
    RollbackTargetError,
)
from airline_notam_index.notam_ledger import open_wal_connection
from airline_notam_index.notam_parser import parse_single_notam


def _parsed(notam_id: str, action: str = "UPSERT"):
    rec, err = parse_single_notam(
        {
            "notam_id": notam_id,
            "action": action,
            "grid_cells": ["G31N-121E-L01"],
            "lower_m": 0,
            "upper_m": 600,
            "effective_at": "2026-12-03T01:00:00Z",
            "expiry_at": "2026-12-03T06:00:00Z",
            "restriction_type": "PROHIBITED",
            "summary": f"限飞 {notam_id}",
        }
    )
    assert err is None and rec is not None
    return rec


class TestEpochRollbackController(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Path(self._tmp.name) / "rb.db"
        self.store = AirspaceGridStore(self.db)
        self.builder = DeltaSegmentBuilder()
        self.ctl = EpochRollbackController(self.store, self.builder)

        self.store.apply_delta_publish(0, "BATCH-1", "atc", [_parsed("A2026-0001"), _parsed("A2026-0002")])
        self.store.apply_delta_publish(
            1,
            "BATCH-2",
            "atc",
            [_parsed("A2026-0003"), _parsed("A2026-0002", action="CANCEL")],
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_rollback_batch_creates_monotonic_new_epoch_and_restores_snapshot(self) -> None:
        """Reverting BATCH-2 generates epoch 3 with identical snapshot digest to epoch 1."""
        e1_digest = self.store.load_epoch_bundle(1).meta.snapshot_digest  # type: ignore[union-attr]
        report = self.ctl.rollback_batch("BATCH-2", expected_head_epoch=2, issuer="ops_lead")
        self.assertEqual(report.new_epoch_id, 3)
        self.assertEqual(report.restored_from_epoch, 1)
        self.assertEqual(report.snapshot_digest, e1_digest)
        self.assertEqual(report.removed_ids, ("A2026-0003",))
        self.assertEqual(report.restored_ids, ("A2026-0002",))

        seg = self.ctl.active_segment("cfg-1")
        self.assertEqual(seg.epoch_id, 3)
        self.assertEqual(sorted(seg.records_by_id), ["A2026-0001", "A2026-0002"])

    def test_rollback_to_epoch_invalidates_cached_segment(self) -> None:
        """Rolling back from epoch 2 to epoch 1 changes segment cache signature cleanly."""
        seg_before = self.ctl.active_segment("cfg-1")
        self.ctl.rollback_to_epoch(target_epoch_id=1, expected_head_epoch=2, issuer="ops")
        seg_after = self.ctl.active_segment("cfg-1")
        self.assertEqual(seg_after.epoch_id, 3)
        self.assertFalse(seg_after.cache_hit)
        self.assertNotEqual(seg_before.cache_signature, seg_after.cache_signature)

    def test_rollback_with_stale_expected_head_raises_conflict(self) -> None:
        """Stale expected_head_epoch during rollback is rejected by optimistic lock."""
        with self.assertRaises(StaleEpochWriteError):
            self.ctl.rollback_to_epoch(target_epoch_id=1, expected_head_epoch=1, issuer="stale")

    def test_rollback_unknown_batch_or_invalid_target_epoch_rejected(self) -> None:
        """Unknown batch code or out-of-range target epoch raises RollbackTargetError."""
        with self.assertRaises(RollbackTargetError):
            self.ctl.rollback_batch("BATCH-MISSING", expected_head_epoch=2, issuer="ops")
        with self.assertRaises(RollbackTargetError):
            self.ctl.rollback_to_epoch(target_epoch_id=2, expected_head_epoch=2, issuer="ops")

    def test_history_integrity_detects_tampered_snapshot(self) -> None:
        """verify_history_integrity detects altered snapshot payload against stored digest."""
        self.assertTrue(self.ctl.verify_history_integrity().all_digests_valid)
        conn = open_wal_connection(self.db)
        try:
            conn.execute(
                "UPDATE epoch_active_snapshot SET record_json = replace(record_json, 'A2026-0001', 'A2026-TAMPER') WHERE epoch_id = 1;"
            )
        finally:
            conn.close()
        audit = self.ctl.verify_history_integrity()
        self.assertFalse(audit.all_digests_valid)
        self.assertIn(1, audit.corrupted_epochs)
        with self.assertRaises(RollbackTargetError):
            self.ctl.rollback_to_epoch(target_epoch_id=1, expected_head_epoch=2, issuer="ops")

    def test_rollback_baseline_epoch_without_parent_rejected(self) -> None:
        """Cannot rollback initial baseline batch that has parent_epoch=0."""
        with self.assertRaises(RollbackTargetError):
            self.ctl.rollback_batch("BATCH-1", expected_head_epoch=2, issuer="ops")


if __name__ == "__main__":
    unittest.main()
