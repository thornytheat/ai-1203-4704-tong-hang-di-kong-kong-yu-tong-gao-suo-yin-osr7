"""Unit tests for M6 window_validity_eval (TRAP-23, TRAP-53)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from airline_notam_index.airspace_grid_store import AirspaceGridStore
from airline_notam_index.delta_segment_builder import DeltaSegmentBuilder
from airline_notam_index.notam_parser import parse_notam_batch
from airline_notam_index.window_validity_eval import (
    WindowValidityEvaluator,
    evaluate_half_open_overlap,
)
from airline_notam_index.window_validity_eval.service import (
    build_flight_query,
    enumerate_half_open_buckets,
)


class TestWindowValidityEval(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = AirspaceGridStore(Path(self._tmp.name) / "win.db")
        self.builder = DeltaSegmentBuilder()
        seed_path = Path(__file__).resolve().parents[1] / "sample_data" / "notam_baseline_batch.json"
        parsed = parse_notam_batch(json.loads(seed_path.read_text(encoding="utf-8")))
        self.store.apply_delta_publish(0, parsed.batch_code, parsed.issuer, parsed.valid_records)
        bundle = self.store.load_epoch_bundle(1)
        assert bundle is not None
        self.segment = self.builder.build_or_get(bundle, "cfg-win")
        self.evaluator = WindowValidityEvaluator(bucket_minutes=15)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_trap23_adjacent_half_open_intervals_have_zero_overlap(self) -> None:
        """TRAP-23: [00:00Z, 04:00Z) and [04:00Z, 08:00Z) share boundary 04:00Z with zero overlap."""
        self.assertEqual(evaluate_half_open_overlap(1000, 2000, 2000, 3000), 0)
        self.assertEqual(evaluate_half_open_overlap(1000, 2000, 1999, 3000), 1)
        # A2026-0101 is [00:00Z, 04:00Z), A2026-0102 is [04:00Z, 08:00Z)
        q_after = build_flight_query(
            {
                "flight_plan_id": "FP-BOUNDARY",
                "dispatcher": "DSP-1",
                "corridor_grids": ["G31N-121E-L02"],
                "cruise_min_m": 200,
                "cruise_max_m": 500,
                "window_start": "2026-12-03T04:00:00Z",
                "window_end": "2026-12-03T05:00:00Z",
            }
        )
        hits = {m.notam_id for m in self.evaluator.evaluate_single(self.segment, q_after)}
        self.assertNotIn("A2026-0101", hits)
        self.assertIn("A2026-0102", hits)

    def test_trap53_batch1_equals_mixed_duration_batch_evaluation(self) -> None:
        """TRAP-53: Single flight plan evaluation matches mixed-length batch evaluation within 1e-9."""
        plans = [
            build_flight_query(
                {
                    "flight_plan_id": "FP-SHORT-15M",
                    "dispatcher": "D1",
                    "corridor_grids": ["G31N-121E-L01"],
                    "cruise_min_m": 100,
                    "cruise_max_m": 400,
                    "window_start": "2026-12-03T02:00:00Z",
                    "window_end": "2026-12-03T02:15:00Z",
                    "keywords": "无人机",
                }
            ),
            build_flight_query(
                {
                    "flight_plan_id": "FP-LONG-8H",
                    "dispatcher": "D2",
                    "corridor_grids": ["G31N-121E-L01", "G31N-121E-L02", "G31N-120E-L01"],
                    "cruise_min_m": 0,
                    "cruise_max_m": 1500,
                    "window_start": "2026-12-03T08:00:00+08:00",
                    "window_end": "2026-12-03T16:00:00+08:00",
                    "keywords": "无人机 医疗救援 太湖 禁飞",
                }
            ),
            build_flight_query(
                {
                    "flight_plan_id": "FP-FUTURE-EMPTY",
                    "dispatcher": "D3",
                    "corridor_grids": ["G31N-121E-L01"],
                    "cruise_min_m": 100,
                    "cruise_max_m": 500,
                    "window_start": "2026-12-05T00:00:00Z",
                    "window_end": "2026-12-05T02:00:00Z",
                }
            ),
        ]

        singles = {p.flight_plan_id: self.evaluator.evaluate_single(self.segment, p) for p in plans}
        batched = self.evaluator.evaluate_batch(self.segment, plans)
        self.assertEqual(batched.batch_count, len(plans))

        for p in plans:
            s_list = singles[p.flight_plan_id]
            b_list = batched.matches_by_plan_id[p.flight_plan_id]
            self.assertEqual([x.notam_id for x in s_list], [x.notam_id for x in b_list])
            for s_item, b_item in zip(s_list, b_list):
                self.assertEqual(s_item.overlap_seconds, b_item.overlap_seconds)
                self.assertAlmostEqual(s_item.overlap_ratio, b_item.overlap_ratio, places=9)
                self.assertAlmostEqual(s_item.altitude_overlap_ratio, b_item.altitude_overlap_ratio, places=9)

    def test_bucket_enumeration_excludes_right_endpoint(self) -> None:
        """[01:00Z, 01:30Z) with 15-minute buckets yields exactly 2 slots (01:00Z and 01:15Z)."""
        q = build_flight_query(
            {
                "flight_plan_id": "FP-BKT",
                "corridor_grids": ["G31N-121E-L01"],
                "window_start": "2026-12-03T01:00:00Z",
                "window_end": "2026-12-03T01:30:00Z",
            }
        )
        buckets = enumerate_half_open_buckets(q.window_start_s, q.window_end_s, bucket_minutes=15)
        self.assertEqual(buckets, ("20261203T0100Z", "20261203T0115Z"))

    def test_altitude_overlap_disjoint_returns_zero(self) -> None:
        """Flight above NOTAM ceiling reports zero altitude_overlap_m while preserving temporal match."""
        q = build_flight_query(
            {
                "flight_plan_id": "FP-HIGH",
                "corridor_grids": ["G31N-121E-L01"],
                "cruise_min_m": 2000,
                "cruise_max_m": 2500,
                "window_start": "2026-12-03T01:00:00Z",
                "window_end": "2026-12-03T02:00:00Z",
            }
        )
        matches = self.evaluator.evaluate_single(self.segment, q)
        target = next(m for m in matches if m.notam_id == "A2026-0101")
        self.assertEqual(target.altitude_overlap_m, 0)
        self.assertAlmostEqual(target.altitude_overlap_ratio, 0.0)

    def test_invalid_flight_window_or_altitude_raises_value_error(self) -> None:
        """Inverted flight window or altitude band is rejected on query construction."""
        with self.assertRaises(ValueError):
            build_flight_query(
                {
                    "flight_plan_id": "BAD-WIN",
                    "window_start": "2026-12-03T05:00:00Z",
                    "window_end": "2026-12-03T05:00:00Z",
                }
            )
        with self.assertRaises(ValueError):
            build_flight_query(
                {
                    "flight_plan_id": "BAD-ALT",
                    "cruise_min_m": 800,
                    "cruise_max_m": 400,
                    "window_start": "2026-12-03T01:00:00Z",
                    "window_end": "2026-12-03T02:00:00Z",
                }
            )

    def test_mixed_timezone_flight_plan_matches_utc_equivalent_identically(self) -> None:
        """Flight plan specified in +08:00 yields identical window overlap as equivalent Z plan."""
        q_z = build_flight_query(
            {
                "flight_plan_id": "FP-Z",
                "corridor_grids": ["G31N-121E-L01"],
                "window_start": "2026-12-03T02:00:00Z",
                "window_end": "2026-12-03T04:00:00Z",
            }
        )
        q_bj = build_flight_query(
            {
                "flight_plan_id": "FP-BJ",
                "corridor_grids": ["G31N-121E-L01"],
                "window_start": "2026-12-03T10:00:00+08:00",
                "window_end": "2026-12-03T12:00:00+08:00",
            }
        )
        m_z = self.evaluator.evaluate_single(self.segment, q_z)
        m_bj = self.evaluator.evaluate_single(self.segment, q_bj)
        self.assertEqual([x.notam_id for x in m_z], [x.notam_id for x in m_bj])
        self.assertEqual([x.overlap_seconds for x in m_z], [x.overlap_seconds for x in m_bj])


if __name__ == "__main__":
    unittest.main()
