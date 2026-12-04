"""Unit tests for M2 airspace_grid_store (TRAP-26)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from airline_notam_index.airspace_grid_store import (
    AirspaceGridStore,
    StaleEpochWriteError,
)
from airline_notam_index.notam_parser import parse_single_notam


def _parsed(notam_id: str, action: str = "UPSERT", grid: str = "G31N-121E-L01"):
    rec, err = parse_single_notam(
        {
            "notam_id": notam_id,
            "action": action,
            "grid_cells": [grid],
            "lower_m": 0,
            "upper_m": 600,
            "effective_at": "2026-12-03T01:00:00Z",
            "expiry_at": "2026-12-03T05:00:00Z",
            "restriction_type": "RESTRICTED",
            "summary": f"通告 {notam_id}",
        }
    )
    assert err is None and rec is not None
    return rec


class TestAirspaceGridStore(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Path(self._tmp.name) / "grid.db"
        self.store = AirspaceGridStore(self.db)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_wal_mode_enabled_and_epoch_persists_across_reopen(self) -> None:
        """WAL mode is active and committed epoch snapshot reloads cleanly on new store instance."""
        self.assertEqual(self.store.wal_mode(), "wal")
        meta = self.store.apply_delta_publish(0, "B1", "atc", [_parsed("A2026-0001")])
        self.assertEqual(meta.epoch_id, 1)

        reopened = AirspaceGridStore(self.db)
        self.assertEqual(reopened.head_epoch(), 1)
        bundle = reopened.load_epoch_bundle(1)
        assert bundle is not None
        self.assertTrue(bundle.digest_verified)
        self.assertEqual(len(bundle.active_records), 1)

    def test_trap26_stale_expected_epoch_rejected_by_optimistic_lock(self) -> None:
        """TRAP-26: Stale expected_epoch publish raises StaleEpochWriteError and preserves head epoch."""
        e1 = self.store.apply_delta_publish(0, "B1", "atc", [_parsed("A2026-0001")])
        e2 = self.store.apply_delta_publish(1, "B2", "atc", [_parsed("A2026-0002")])
        self.assertEqual((e1.epoch_id, e2.epoch_id), (1, 2))

        with self.assertRaises(StaleEpochWriteError) as ctx:
            self.store.apply_delta_publish(1, "B_STALE", "late_worker", [_parsed("A2026-9999")])
        self.assertEqual(ctx.exception.expected_epoch, 1)
        self.assertEqual(ctx.exception.head_epoch, 2)
        self.assertEqual(self.store.head_epoch(), 2)
        self.assertEqual(self.store.list_grid_notam_ids("G31N-121E-L01"), ["A2026-0001", "A2026-0002"])

    def test_cancel_delta_removes_notam_from_new_epoch_while_preserving_old_epoch(self) -> None:
        """CANCEL action removes target NOTAM in epoch 2 while epoch 1 snapshot stays intact."""
        self.store.apply_delta_publish(0, "B1", "atc", [_parsed("A2026-0001"), _parsed("A2026-0002")])
        self.store.apply_delta_publish(1, "B2", "atc", [_parsed("A2026-0002", action="CANCEL")])

        self.assertEqual(self.store.list_grid_notam_ids("G31N-121E-L01", epoch_id=1), ["A2026-0001", "A2026-0002"])
        self.assertEqual(self.store.list_grid_notam_ids("G31N-121E-L01", epoch_id=2), ["A2026-0001"])

    def test_empty_delta_publish_raises_value_error(self) -> None:
        """Attempting to commit an empty delta list is rejected cleanly."""
        with self.assertRaises(ValueError):
            self.store.apply_delta_publish(0, "EMPTY", "atc", [])

    def test_list_epochs_preserves_monotonic_order(self) -> None:
        """Epoch history lists all committed headers in strictly increasing epoch_id order."""
        self.store.apply_delta_publish(0, "B1", "atc", [_parsed("A2026-0001")])
        self.store.apply_delta_publish(1, "B2", "atc", [_parsed("A2026-0002")])
        self.store.apply_delta_publish(2, "B3", "atc", [_parsed("A2026-0003")])
        self.assertEqual([h.epoch_id for h in self.store.list_epochs()], [1, 2, 3])

    def test_missing_epoch_returns_none(self) -> None:
        """Querying nonexistent epoch_id returns None."""
        self.assertIsNone(self.store.load_epoch_bundle(99))


if __name__ == "__main__":
    unittest.main()
