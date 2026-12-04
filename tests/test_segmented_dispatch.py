"""Unit and integration tests for segmented dispatch receipts (M8).

Covers: per-leg no-fly verdicts in one receipt, stale plan-version rejection after
segment reassignment, idempotent timeout retries, budgeted evidence selection with
per-leg coverage fairness, shared NOTAMs covering multiple legs, and the
EVIDENCE_INCOMPLETE status that must never read as "no restriction".
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from airline_notam_index.corridor_searcher import (
    CorridorSearcher,
    CorridorSearchResult,
    RankedNotamHit,
)
from airline_notam_index.dispatch_server import NotamHttpServer
from airline_notam_index.index_orchestrator import NotamIndexOrchestrator
from airline_notam_index.notam_ledger import StalePlanVersionError
from airline_notam_index.runtime_cfg import resolve_runtime_config
from airline_notam_index.window_validity_eval.service import build_flight_query


def _ranked_hit(notam_id: str, rank: int, fused: float) -> RankedNotamHit:
    return RankedNotamHit(
        rank=rank,
        notam_id=notam_id,
        restriction_type="RESTRICTED",
        grid_cells=("G31N-121E-L01",),
        lower_m=0,
        upper_m=600,
        effective_utc="2026-12-03T00:00:00Z",
        expiry_utc="2026-12-03T04:00:00Z",
        summary="合成通告",
        grid_proximity_raw=1.0,
        term_relevance_raw=1.0,
        altitude_overlap_raw=1.0,
        fused_rank_score=fused,
        urgency_logit=fused * 3.0,
        urgency_probability=0.5,
        overlap_seconds=3600,
    )


def _seg_result(hits: list[tuple[str, float]]) -> CorridorSearchResult:
    ranked = tuple(
        _ranked_hit(nid, idx, fused) for idx, (nid, fused) in enumerate(hits, start=1)
    )
    return CorridorSearchResult(
        flight_plan_id="FP-SEL",
        epoch_id=1,
        cache_signature="sig-test",
        status_code="OK" if ranked else "EMPTY_RESULT",
        hits=ranked,
        logsumexp_z=0.0,
        diagnostics=() if ranked else ("NO_TEMPORALLY_ACTIVE_NOTAM",),
    )


def _selector_query() -> object:
    return build_flight_query(
        {
            "flight_plan_id": "FP-SEL",
            "dispatcher": "DSP-T",
            "corridor_grids": ["G31N-121E-L01"],
            "window_start": "2026-12-03T01:00:00Z",
            "window_end": "2026-12-03T03:00:00Z",
        }
    )


class TestSegmentEvidenceSelection(unittest.TestCase):
    """Pure selection logic: retrieval decides which NOTAMs enter the receipt."""

    def setUp(self) -> None:
        self.searcher = CorridorSearcher()
        self.query = _selector_query()

    def test_clustered_relevance_does_not_starve_other_legs(self) -> None:
        """Top-fused NOTAMs cluster in SEG-A, but SEG-B's evidence is still listed."""
        per_segment = [
            ("SEG-A", _seg_result([("N1", 0.90), ("N2", 0.80), ("N3", 0.70)])),
            ("SEG-B", _seg_result([("N4", 0.10)])),
        ]
        result = self.searcher.select_segment_evidence(self.query, per_segment, 2)
        selected_ids = [h.notam_id for h in result.hits]
        # Naive global top-2 by fused score would have been [N1, N2].
        self.assertNotIn("N2", selected_ids)
        self.assertIn("N1", selected_ids)
        self.assertIn("N4", selected_ids)
        self.assertEqual(result.status_code, "OK")
        self.assertEqual(result.segments_missing_evidence, ())
        verdict_b = next(v for v in result.segment_verdicts if v.segment_id == "SEG-B")
        self.assertEqual(verdict_b.verdict, "NO_FLY")
        self.assertEqual(verdict_b.evidence_notam_ids, ("N4",))

    def test_shared_notam_covers_multiple_legs_with_one_budget_slot(self) -> None:
        """One NOTAM explaining several legs is credited to all of them at once."""
        per_segment = [
            ("SEG-A", _seg_result([("N1", 0.90)])),
            ("SEG-B", _seg_result([("N1", 0.85)])),
            ("SEG-C", _seg_result([("N2", 0.80)])),
        ]
        result = self.searcher.select_segment_evidence(self.query, per_segment, 2)
        self.assertEqual(result.status_code, "OK")
        self.assertEqual(len(result.hits), 2)
        shared = next(h for h in result.hits if h.notam_id == "N1")
        self.assertEqual(shared.covers_segments, ("SEG-A", "SEG-B"))
        self.assertEqual(shared.selection_reason, "SEGMENT_COVERAGE")
        for verdict in result.segment_verdicts:
            self.assertEqual(verdict.verdict, "NO_FLY")
            self.assertTrue(verdict.evidence_notam_ids)

    def test_exhausted_budget_flags_missing_legs_and_never_reports_clear(self) -> None:
        """Budget too small: uncovered NO_FLY leg is flagged, status is not EMPTY_RESULT."""
        per_segment = [
            ("SEG-A", _seg_result([("N1", 0.90)])),
            ("SEG-B", _seg_result([("N2", 0.80)])),
        ]
        result = self.searcher.select_segment_evidence(self.query, per_segment, 1)
        self.assertEqual(result.status_code, "EVIDENCE_INCOMPLETE")
        self.assertNotEqual(result.status_code, "EMPTY_RESULT")
        self.assertEqual(result.segments_missing_evidence, ("SEG-B",))
        self.assertIn("EVIDENCE_BUDGET_EXHAUSTED", result.diagnostics)
        verdict_b = next(v for v in result.segment_verdicts if v.segment_id == "SEG-B")
        self.assertEqual(verdict_b.verdict, "NO_FLY")
        self.assertEqual(verdict_b.candidate_count, 1)
        self.assertEqual(verdict_b.evidence_notam_ids, ())
        self.assertEqual(len(result.hits), 1)

    def test_zero_budget_marks_every_no_fly_leg_missing(self) -> None:
        per_segment = [("SEG-A", _seg_result([("N1", 0.90)]))]
        result = self.searcher.select_segment_evidence(self.query, per_segment, 0)
        self.assertEqual(result.status_code, "EVIDENCE_INCOMPLETE")
        self.assertEqual(result.hits, ())
        self.assertEqual(result.segments_missing_evidence, ("SEG-A",))

    def test_all_clear_legs_yield_empty_result(self) -> None:
        per_segment = [("SEG-A", _seg_result([])), ("SEG-B", _seg_result([]))]
        result = self.searcher.select_segment_evidence(self.query, per_segment, 3)
        self.assertEqual(result.status_code, "EMPTY_RESULT")
        self.assertEqual(result.hits, ())
        self.assertTrue(all(v.verdict == "CLEAR" for v in result.segment_verdicts))


class TestSegmentedDispatchOrchestrator(unittest.TestCase):
    """End-to-end receipt behavior through the orchestrator and SQLite WAL ledger."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self._tmp.name) / "state"
        self.db_file = self.state_dir / "ledger.db"
        self.cfg = resolve_runtime_config(state_dir=self.state_dir, ledger_db=self.db_file)
        self.orch = NotamIndexOrchestrator(self.cfg)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _receipts_for(self, plan_id: str) -> list[dict]:
        return [
            s
            for s in self.orch.receipt_log.recent_summaries(limit=50)
            if s["flight_plan_id"] == plan_id
        ]

    def test_segmented_plan_yields_per_leg_verdicts_in_single_receipt(self) -> None:
        plan = {
            "flight_plan_id": "FP-SEG-A",
            "dispatcher": "DSP-ZHANG",
            "plan_version": 1,
            "request_id": "REQ-A-001",
            "evidence_budget": 3,
            "keywords": "无人机 限飞 禁飞",
            "segments": [
                {
                    "segment_id": "LEG-1",
                    "corridor_grids": ["G31N-121E-L01"],
                    "cruise_min_m": 100,
                    "cruise_max_m": 500,
                    "window_start": "2026-12-03T01:00:00Z",
                    "window_end": "2026-12-03T03:00:00Z",
                },
                {
                    "segment_id": "LEG-2",
                    "corridor_grids": ["G31N-121E-L02"],
                    "cruise_min_m": 100,
                    "cruise_max_m": 500,
                    "window_start": "2026-12-03T02:00:00Z",
                    "window_end": "2026-12-03T04:00:00Z",
                },
                {
                    "segment_id": "LEG-3",
                    "corridor_grids": ["G31N-120E-L01"],
                    "cruise_min_m": 100,
                    "cruise_max_m": 800,
                    "window_start": "2026-12-03T02:00:00Z",
                    "window_end": "2026-12-03T05:00:00Z",
                },
            ],
        }
        rcp = self.orch.query_corridor_plan(plan)
        self.assertEqual(rcp.status_code, "OK")
        self.assertEqual(rcp.plan_version, 1)
        self.assertEqual(rcp.request_id, "REQ-A-001")
        self.assertEqual(rcp.evidence_budget, 3)
        self.assertEqual(len(rcp.segment_verdicts), 3)
        self.assertEqual(rcp.segments_missing_evidence, ())

        listed_ids = {h["notam_id"] for h in rcp.hits}
        for verdict in rcp.segment_verdicts:
            self.assertEqual(verdict["verdict"], "NO_FLY")
            self.assertTrue(verdict["evidence_notam_ids"])
            # Every piece of per-leg evidence is actually listed in the receipt.
            self.assertTrue(set(verdict["evidence_notam_ids"]) <= listed_ids)
        # Shared NOTAM A2026-0101 explains LEG-1 and LEG-2 with one budget slot.
        shared = next(h for h in rcp.hits if h["notam_id"] == "A2026-0101")
        self.assertIn("LEG-1", shared["covers_segments"])
        self.assertIn("LEG-2", shared["covers_segments"])

    def test_reclustered_budget_still_lists_far_leg_evidence(self) -> None:
        """High-relevance NOTAMs crowd LEG-1; LEG-2's sole basis is still listed."""
        cluster_batch = {
            "batch_code": "BATCH-SEG-CLUSTER",
            "issuer": "ops_test",
            "records": [
                {
                    "notam_id": f"A2026-020{i}",
                    "action": "UPSERT",
                    "grid_cells": ["G31N-121E-L01"],
                    "lower_m": 0,
                    "upper_m": 600,
                    "effective_at": "2026-12-03T00:00:00Z",
                    "expiry_at": "2026-12-03T04:00:00Z",
                    "restriction_type": "PROHIBITED",
                    "summary": f"无人机 限飞 集群{i}号通告",
                    "slot_rank": i,
                }
                for i in (1, 2, 3)
            ],
        }
        pub = self.orch.publish_delta_batch(cluster_batch, expected_epoch=1)
        self.assertTrue(pub["committed"])

        plan = {
            "flight_plan_id": "FP-SEG-B",
            "dispatcher": "DSP-LIN",
            "plan_version": 1,
            "evidence_budget": 2,
            "keywords": "无人机 限飞",
            "segments": [
                {
                    "segment_id": "LEG-1",
                    "corridor_grids": ["G31N-121E-L01"],
                    "cruise_min_m": 100,
                    "cruise_max_m": 500,
                    "window_start": "2026-12-03T01:00:00Z",
                    "window_end": "2026-12-03T02:00:00Z",
                },
                {
                    "segment_id": "LEG-2",
                    "corridor_grids": ["G30N-121E-L03"],
                    "cruise_min_m": 300,
                    "cruise_max_m": 1200,
                    "window_start": "2026-12-03T01:00:00Z",
                    "window_end": "2026-12-03T02:00:00Z",
                    "keywords": "风切变 绕飞",
                },
            ],
        }
        rcp = self.orch.query_corridor_plan(plan)
        self.assertEqual(rcp.status_code, "OK")
        self.assertLessEqual(len(rcp.hits), 2)
        verdict_2 = next(v for v in rcp.segment_verdicts if v["segment_id"] == "LEG-2")
        self.assertEqual(verdict_2["verdict"], "NO_FLY")
        # LEG-2's only basis (A2026-0104 wind-shear) survives the LEG-1 cluster.
        self.assertEqual(verdict_2["evidence_notam_ids"], ["A2026-0104"])
        self.assertIn("A2026-0104", [h["notam_id"] for h in rcp.hits])

    def test_insufficient_budget_marks_missing_leg_never_clear(self) -> None:
        plan = {
            "flight_plan_id": "FP-SEG-C",
            "dispatcher": "DSP-WU",
            "plan_version": 1,
            "evidence_budget": 1,
            "segments": [
                {
                    "segment_id": "LEG-A",
                    "corridor_grids": ["G31N-121E-L03"],
                    "cruise_min_m": 200,
                    "cruise_max_m": 1200,
                    "window_start": "2026-12-03T04:30:00Z",
                    "window_end": "2026-12-03T05:30:00Z",
                },
                {
                    "segment_id": "LEG-B",
                    "corridor_grids": ["G31N-120E-L01"],
                    "cruise_min_m": 100,
                    "cruise_max_m": 800,
                    "window_start": "2026-12-03T01:00:00Z",
                    "window_end": "2026-12-03T03:00:00Z",
                },
            ],
        }
        rcp = self.orch.query_corridor_plan(plan)
        self.assertEqual(rcp.status_code, "EVIDENCE_INCOMPLETE")
        self.assertNotEqual(rcp.status_code, "EMPTY_RESULT")
        self.assertEqual(len(rcp.segments_missing_evidence), 1)
        self.assertIn("EVIDENCE_BUDGET_EXHAUSTED", rcp.diagnostics)
        missing_id = rcp.segments_missing_evidence[0]
        missing_verdict = next(
            v for v in rcp.segment_verdicts if v["segment_id"] == missing_id
        )
        self.assertEqual(missing_verdict["verdict"], "NO_FLY")
        self.assertGreaterEqual(missing_verdict["candidate_count"], 1)
        self.assertEqual(missing_verdict["evidence_notam_ids"], [])
        self.assertEqual(rcp.hit_count, 1)

    def test_timeout_retry_returns_first_receipt_without_duplicate_row(self) -> None:
        plan = {
            "flight_plan_id": "FP-SEG-D",
            "dispatcher": "DSP-QIAN",
            "plan_version": 1,
            "request_id": "REQ-D-RETRY",
            "corridor_grids": ["G31N-121E-L01"],
            "cruise_min_m": 100,
            "cruise_max_m": 500,
            "window_start": "2026-12-03T01:00:00Z",
            "window_end": "2026-12-03T03:00:00Z",
        }
        first = self.orch.query_corridor_plan(plan)
        self.assertFalse(first.idempotent_replay)
        retry = self.orch.query_corridor_plan(plan)
        self.assertTrue(retry.idempotent_replay)
        self.assertEqual(retry.receipt_id, first.receipt_id)
        self.assertEqual(retry.issued_utc, first.issued_utc)
        self.assertEqual(len(self._receipts_for("FP-SEG-D")), 1)
        # A genuinely new request (different request_id) must book a fresh receipt.
        other = self.orch.query_corridor_plan({**plan, "request_id": "REQ-D-NEW"})
        self.assertFalse(other.idempotent_replay)
        self.assertNotEqual(other.receipt_id, first.receipt_id)
        self.assertEqual(len(self._receipts_for("FP-SEG-D")), 2)

    def test_stale_plan_version_after_reassignment_is_rejected_and_not_persisted(self) -> None:
        plan_v1 = {
            "flight_plan_id": "FP-SEG-E",
            "dispatcher": "DSP-SUN",
            "plan_version": 1,
            "corridor_grids": ["G31N-121E-L01"],
            "cruise_min_m": 100,
            "cruise_max_m": 500,
            "window_start": "2026-12-03T01:00:00Z",
            "window_end": "2026-12-03T03:00:00Z",
        }
        rcp_v1 = self.orch.query_corridor_plan(plan_v1)
        self.assertEqual(rcp_v1.plan_version, 1)

        registry = self.orch.reassign_plan_segments("FP-SEG-E", 2, issuer="ops_chief")
        self.assertEqual(registry["current_version"], 2)
        self.assertEqual(registry["previous_version"], 1)

        # Late old-version record: even though retrieval would find NOTAMs, it must
        # not be signed into a current receipt.
        with self.assertRaises(StalePlanVersionError) as ctx:
            self.orch.query_corridor_plan(plan_v1)
        self.assertEqual(ctx.exception.plan_version, 1)
        self.assertEqual(ctx.exception.current_version, 2)
        self.assertEqual(len(self._receipts_for("FP-SEG-E")), 1)

        # Reassignment itself is monotonic: re-submitting an older version fails.
        with self.assertRaises(StalePlanVersionError):
            self.orch.reassign_plan_segments("FP-SEG-E", 1, issuer="ops_chief")

        # The current version signs normally; an even newer search auto-advances.
        rcp_v2 = self.orch.query_corridor_plan({**plan_v1, "plan_version": 2})
        self.assertEqual(rcp_v2.plan_version, 2)
        rcp_v3 = self.orch.query_corridor_plan({**plan_v1, "plan_version": 3})
        self.assertEqual(rcp_v3.plan_version, 3)
        with self.assertRaises(StalePlanVersionError):
            self.orch.query_corridor_plan({**plan_v1, "plan_version": 2})
        self.assertEqual(len(self._receipts_for("FP-SEG-E")), 3)

    def test_flat_plan_backward_compatible_single_leg(self) -> None:
        plan = {
            "flight_plan_id": "FP-SEG-F",
            "dispatcher": "DSP-ZHAO",
            "corridor_grids": ["G31N-121E-L01"],
            "cruise_min_m": 100,
            "cruise_max_m": 500,
            "window_start": "2026-12-03T01:00:00Z",
            "window_end": "2026-12-03T03:00:00Z",
        }
        rcp = self.orch.query_corridor_plan(plan)
        self.assertEqual(rcp.status_code, "OK")
        self.assertEqual(rcp.plan_version, 1)
        self.assertEqual(len(rcp.segment_verdicts), 1)
        self.assertEqual(rcp.segment_verdicts[0]["segment_id"], "LEG-1")
        self.assertEqual(rcp.segment_verdicts[0]["verdict"], "NO_FLY")

        empty = self.orch.query_corridor_plan(
            {
                "flight_plan_id": "FP-SEG-G",
                "dispatcher": "DSP-ZHAO",
                "corridor_grids": ["G45N-088E-L09"],
                "cruise_min_m": 2500,
                "cruise_max_m": 2900,
                "window_start": "2026-12-04T00:00:00Z",
                "window_end": "2026-12-04T02:00:00Z",
            }
        )
        self.assertEqual(empty.status_code, "EMPTY_RESULT")
        self.assertEqual(empty.segment_verdicts[0]["verdict"], "CLEAR")

    def test_http_reassign_and_stale_search_409(self) -> None:
        srv = NotamHttpServer(("127.0.0.1", 0), self.orch)
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()

        def _post(path: str, payload: dict) -> tuple[int, dict]:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}{path}",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=3) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as err:
                return err.code, json.loads(err.read().decode("utf-8"))

        try:
            plan = {
                "flight_plan_id": "FP-SEG-HTTP",
                "dispatcher": "DSP-API",
                "plan_version": 1,
                "corridor_grids": ["G31N-121E-L01"],
                "cruise_min_m": 100,
                "cruise_max_m": 500,
                "window_start": "2026-12-03T01:00:00Z",
                "window_end": "2026-12-03T03:00:00Z",
            }
            code, body = _post("/api/v1/corridors/search", plan)
            self.assertEqual(code, 200)
            self.assertEqual(body["plan_version"], 1)

            code, body = _post(
                "/api/v1/plans/reassign",
                {"flight_plan_id": "FP-SEG-HTTP", "new_plan_version": 2, "issuer": "ops"},
            )
            self.assertEqual(code, 200)
            self.assertEqual(body["current_version"], 2)

            code, body = _post("/api/v1/corridors/search", plan)
            self.assertEqual(code, 409)
            self.assertEqual(body["error"], "stale_plan_version")
            self.assertEqual(body["current_version"], 2)

            code, body = _post(
                "/api/v1/plans/reassign",
                {"flight_plan_id": "FP-SEG-HTTP", "new_plan_version": 1},
            )
            self.assertEqual(code, 409)
            self.assertEqual(body["error"], "stale_plan_version")
        finally:
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
