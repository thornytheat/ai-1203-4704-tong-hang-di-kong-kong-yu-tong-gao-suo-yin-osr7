"""Unit tests for M7 dispatch_receipt_log."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from airline_notam_index.airspace_grid_store import EpochCommitMeta
from airline_notam_index.corridor_searcher import CorridorSearchResult, RankedNotamHit
from airline_notam_index.dispatch_receipt_log import DispatchReceiptLogger
from airline_notam_index.window_validity_eval.service import build_flight_query


class TestDispatchReceiptLog(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db = self.root / "receipts.db"
        self.export_dir = self.root / "exports"
        self.logger = DispatchReceiptLogger(self.db, self.export_dir)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _issue_sample(self, plan_id: str, reverted: str = "", empty: bool = False):
        q = build_flight_query(
            {
                "flight_plan_id": plan_id,
                "dispatcher": "DSP-ZHANG",
                "corridor_grids": ["G31N-121E-L01"],
                "window_start": "2026-12-03T02:00:00Z",
                "window_end": "2026-12-03T04:00:00Z",
            }
        )
        meta = EpochCommitMeta(
            epoch_id=3 if reverted else 1,
            parent_epoch=2 if reverted else 0,
            batch_code="REVERT-B2" if reverted else "B1",
            operation_kind="ROLLBACK_EPOCH" if reverted else "DELTA_PUBLISH",
            issuer="ops",
            reverted_batch=reverted,
            snapshot_digest="dig-abc",
            active_count=5,
            created_utc="2026-12-03T00:00:00Z",
        )
        hits = () if empty else (
            RankedNotamHit(
                rank=1,
                notam_id="A2026-0101",
                restriction_type="RESTRICTED",
                grid_cells=("G31N-121E-L01",),
                lower_m=0,
                upper_m=600,
                effective_utc="2026-12-03T00:00:00Z",
                expiry_utc="2026-12-03T04:00:00Z",
                summary="黄浦江限飞",
                grid_proximity_raw=1.0,
                term_relevance_raw=3.5,
                altitude_overlap_raw=1.0,
                fused_rank_score=0.91,
                urgency_logit=3.4,
                urgency_probability=1.0,
                overlap_seconds=7200,
            ),
        )
        res = CorridorSearchResult(
            flight_plan_id=plan_id,
            epoch_id=meta.epoch_id,
            cache_signature="sig-123",
            status_code="EMPTY_RESULT" if empty else "OK",
            hits=hits,
            logsumexp_z=0.0 if empty else 3.4,
            diagnostics=("NO_TEMPORALLY_ACTIVE_NOTAM",) if empty else (),
        )
        return self.logger.issue_receipt(q, meta, res)

    def test_receipt_persists_rollback_metadata_and_survives_reopen(self) -> None:
        """Persisted receipt keeps active_epoch and reverted_batch across fresh logger instance."""
        rcp = self._issue_sample("FP-RB-1", reverted="BATCH-DELTA-002")
        self.assertEqual(rcp.active_epoch, 3)
        self.assertEqual(rcp.reverted_batch, "BATCH-DELTA-002")

        reopened = DispatchReceiptLogger(self.db, self.export_dir)
        loaded = reopened.load_receipt(rcp.receipt_id)
        assert loaded is not None
        self.assertEqual(loaded.flight_plan_id, "FP-RB-1")
        self.assertEqual(loaded.reverted_batch, "BATCH-DELTA-002")

    def test_unknown_receipt_id_returns_none(self) -> None:
        """Loading an absent receipt_id returns None cleanly."""
        self.assertIsNone(self.logger.load_receipt("RCP-MISSING"))

    def test_recent_summaries_returns_latest_entries(self) -> None:
        """recent_summaries captures status_code and hit_count for multiple issued receipts."""
        self._issue_sample("FP-1", empty=False)
        self._issue_sample("FP-2", empty=True)
        summaries = self.logger.recent_summaries(limit=10)
        self.assertEqual(len(summaries), 2)
        by_plan = {s["flight_plan_id"]: s for s in summaries}
        self.assertEqual(by_plan["FP-1"]["status_code"], "OK")
        self.assertEqual(by_plan["FP-2"]["status_code"], "EMPTY_RESULT")

    def test_atomic_archive_dump_leaves_no_temp_files_and_valid_sha256(self) -> None:
        """dump_atomic_archive writes complete JSON via os.replace with zero leftover .tmp files."""
        self._issue_sample("FP-ARC-1")
        summary = self.logger.dump_atomic_archive("dispatch_test.json")
        out_file = Path(summary.export_file)
        self.assertTrue(out_file.is_file())
        self.assertEqual(list(self.export_dir.glob("*.tmp")), [])
        doc = json.loads(out_file.read_text(encoding="utf-8"))
        self.assertEqual(doc["receipt_count"], 1)
        self.assertEqual(doc["sha256_digest"], summary.sha256_digest)

    def test_atomic_archive_overwrite_updates_digest(self) -> None:
        """Re-dumping archive atomically updates count and SHA-256 digest."""
        self._issue_sample("FP-1")
        s1 = self.logger.dump_atomic_archive("rolling_archive.json")
        self._issue_sample("FP-2")
        s2 = self.logger.dump_atomic_archive("rolling_archive.json")
        self.assertEqual(s1.receipt_count, 1)
        self.assertEqual(s2.receipt_count, 2)
        self.assertNotEqual(s1.sha256_digest, s2.sha256_digest)

    def test_empty_result_receipt_stores_diagnostics(self) -> None:
        """Empty search receipt persists status_code=EMPTY_RESULT and diagnostic reason."""
        rcp = self._issue_sample("FP-EMPTY", empty=True)
        self.assertEqual(rcp.hit_count, 0)
        self.assertIn("NO_TEMPORALLY_ACTIVE_NOTAM", rcp.diagnostics)


if __name__ == "__main__":
    unittest.main()
