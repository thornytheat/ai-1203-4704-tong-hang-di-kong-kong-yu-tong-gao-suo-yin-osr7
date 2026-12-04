"""Unit tests for M5 corridor_searcher (TRAP-31, TRAP-43, TRAP-50)."""

from __future__ import annotations

import json
import math
import tempfile
import unittest
from decimal import Decimal, getcontext
from pathlib import Path

from airline_notam_index.airspace_grid_store import AirspaceGridStore
from airline_notam_index.corridor_searcher import (
    CorridorSearcher,
    evaluate_retrieval_metrics_safe,
    logsumexp_stable,
    softmax_stable,
)
from airline_notam_index.delta_segment_builder import DeltaSegmentBuilder
from airline_notam_index.notam_parser import parse_notam_batch
from airline_notam_index.window_validity_eval import WindowValidityEvaluator
from airline_notam_index.window_validity_eval.service import build_flight_query


class TestCorridorSearcher(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        repo = Path(__file__).resolve().parents[1]
        self.airspace_cfg = json.loads((repo / "configs" / "airspace_grid.json").read_text(encoding="utf-8"))
        self.ranking_cfg = json.loads((repo / "configs" / "ranking_weights.json").read_text(encoding="utf-8"))
        self.store = AirspaceGridStore(Path(self._tmp.name) / "search.db")
        self.builder = DeltaSegmentBuilder()
        parsed = parse_notam_batch(
            json.loads((repo / "sample_data" / "notam_baseline_batch.json").read_text(encoding="utf-8"))
        )
        self.store.apply_delta_publish(0, parsed.batch_code, parsed.issuer, parsed.valid_records)
        bundle = self.store.load_epoch_bundle(1)
        assert bundle is not None
        self.segment = self.builder.build_or_get(bundle, "cfg-search")
        self.win_eval = WindowValidityEvaluator()
        self.searcher = CorridorSearcher(self.airspace_cfg, self.ranking_cfg)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_trap31_extreme_logits_logsumexp_and_softmax_match_decimal_reference(self) -> None:
        """TRAP-31: +-500 extreme logits produce finite softmax/LogSumExp matching high-precision Decimal."""
        extreme = [500.0, 499.0, 498.5, -500.0]
        lse = logsumexp_stable(extreme)
        probs = softmax_stable(extreme)
        self.assertTrue(math.isfinite(lse))
        self.assertTrue(all(math.isfinite(p) for p in probs))
        self.assertAlmostEqual(sum(probs), 1.0, places=12)

        # High-precision Decimal reference shifted by 500
        getcontext().prec = 50
        shifted_exp = [(Decimal(str(v)) - Decimal("500")).exp() for v in extreme]
        ref_lse = float(Decimal("500") + sum(shifted_exp).ln())
        ref_probs = [float(x / sum(shifted_exp)) for x in shifted_exp]
        self.assertLess(abs(lse - ref_lse), 1e-6)
        for p, rp in zip(probs, ref_probs):
            self.assertLess(abs(p - rp), 1e-6)

        neg_extreme = [-500.0, -501.0, -502.0]
        neg_probs = softmax_stable(neg_extreme)
        self.assertTrue(all(math.isfinite(p) and p > 0.0 for p in neg_probs))
        self.assertAlmostEqual(sum(neg_probs), 1.0, places=12)

    def test_trap50_channel_scaling_invariance_in_corridor_fusion(self) -> None:
        """TRAP-50: Multiplying any single channel score by 500x preserves fused NOTAM ranking."""
        query = build_flight_query(
            {
                "flight_plan_id": "FP-SCALE",
                "dispatcher": "DSP-1",
                "corridor_grids": ["G31N-121E-L01", "G31N-121E-L02", "G31N-120E-L01"],
                "cruise_min_m": 100,
                "cruise_max_m": 800,
                "window_start": "2026-12-03T01:30:00Z",
                "window_end": "2026-12-03T06:00:00Z",
                "keywords": "无人机 限飞 禁飞 走廊",
            }
        )
        win_matches = self.win_eval.evaluate_single(self.segment, query)
        base = self.searcher.search_corridor(self.segment, query, win_matches, channel_scales=(1.0, 1.0, 1.0))
        scaled = self.searcher.search_corridor(self.segment, query, win_matches, channel_scales=(1.0, 500.0, 1.0))
        self.assertEqual(base.status_code, "OK")
        self.assertGreaterEqual(len(base.hits), 2)
        self.assertEqual([h.notam_id for h in base.hits], [h.notam_id for h in scaled.hits])
        for hb, hs in zip(base.hits, scaled.hits):
            self.assertAlmostEqual(hb.fused_rank_score, hs.fused_rank_score, places=9)
            self.assertAlmostEqual(hb.urgency_probability, hs.urgency_probability, places=9)

    def test_trap43_empty_corridor_and_zero_positive_metrics_do_not_divide_by_zero(self) -> None:
        """TRAP-43: Empty hit set and empty ground-truth positive labels return safe status codes without 0/0."""
        empty_query = build_flight_query(
            {
                "flight_plan_id": "FP-EMPTY",
                "dispatcher": "DSP-E",
                "corridor_grids": ["G45N-088E-L09"],
                "cruise_min_m": 2400,
                "cruise_max_m": 2900,
                "window_start": "2026-12-03T02:00:00Z",
                "window_end": "2026-12-03T03:00:00Z",
                "keywords": "沙漠极光观测",
            }
        )
        win_matches = self.win_eval.evaluate_single(self.segment, empty_query)
        res = self.searcher.search_corridor(self.segment, empty_query, win_matches)
        self.assertEqual(res.status_code, "EMPTY_RESULT")
        self.assertEqual(res.hits, ())

        m_empty_both = evaluate_retrieval_metrics_safe([], set(), k=5)
        self.assertEqual(m_empty_both.status_code, "EMPTY_GROUND_TRUTH_AND_EMPTY_HITS")
        self.assertEqual(m_empty_both.empty_query_count, 1)

        m_no_pos = evaluate_retrieval_metrics_safe(["A2026-0101"], set(), k=5)
        self.assertEqual(m_no_pos.status_code, "NO_POSITIVE_LABELS")
        self.assertIsNone(m_no_pos.recall_at_k)

        m_no_hits = evaluate_retrieval_metrics_safe([], {"A2026-0101"}, k=5)
        self.assertEqual(m_no_hits.status_code, "EMPTY_RESULT")
        self.assertAlmostEqual(m_no_hits.pr_auc or 0.0, 0.0)

    def test_neighbor_grid_proximity_recalls_adjacent_corridor_notam(self) -> None:
        """Adjacent grid cell neighbor graph still recalls nearby airspace warnings."""
        q = build_flight_query(
            {
                "flight_plan_id": "FP-ADJ",
                "dispatcher": "DSP-A",
                "corridor_grids": ["G31N-121E-L03"],
                "cruise_min_m": 200,
                "cruise_max_m": 500,
                "window_start": "2026-12-03T02:00:00Z",
                "window_end": "2026-12-03T03:00:00Z",
                "keywords": "",
            }
        )
        win_matches = self.win_eval.evaluate_single(self.segment, q)
        res = self.searcher.search_corridor(self.segment, q, win_matches)
        self.assertEqual(res.status_code, "OK")
        hit_ids = {h.notam_id for h in res.hits}
        self.assertIn("A2026-0101", hit_ids)

    def test_retrieval_metrics_pr_auc_and_f1_normal_case(self) -> None:
        """Normal retrieval evaluation returns accurate Precision, Recall, PR-AUC, and F1."""
        metrics = evaluate_retrieval_metrics_safe(
            ["A2026-0101", "A2026-0104", "A2026-0102"],
            {"A2026-0101", "A2026-0102"},
            k=3,
        )
        self.assertEqual(metrics.status_code, "EVALUATED_OK")
        self.assertAlmostEqual(metrics.precision_at_k or 0.0, 2.0 / 3.0, places=6)
        self.assertAlmostEqual(metrics.recall_at_k or 0.0, 1.0, places=6)
        self.assertAlmostEqual(metrics.pr_auc or 0.0, (1.0 + 2.0 / 3.0) / 2.0, places=6)

    def test_empty_window_matches_returns_empty_result_status(self) -> None:
        """Passing empty window_matches returns EMPTY_RESULT with NO_TEMPORALLY_ACTIVE_NOTAM diagnostic."""
        q = build_flight_query(
            {
                "flight_plan_id": "FP-NOWIN",
                "corridor_grids": ["G31N-121E-L01"],
                "window_start": "2026-12-04T00:00:00Z",
                "window_end": "2026-12-04T01:00:00Z",
            }
        )
        res = self.searcher.search_corridor(self.segment, q, ())
        self.assertEqual(res.status_code, "EMPTY_RESULT")
        self.assertIn("NO_TEMPORALLY_ACTIVE_NOTAM", res.diagnostics)


if __name__ == "__main__":
    unittest.main()
