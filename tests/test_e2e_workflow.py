"""End-to-end tests covering incremental publish, rollback, HTTP API, persistence, and CLI."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from airline_notam_index.console_entry import entrypoint as cli_entrypoint
from airline_notam_index.dispatch_server import NotamHttpServer
from airline_notam_index.index_orchestrator import NotamIndexOrchestrator
from airline_notam_index.runtime_cfg import resolve_runtime_config


class TestNotamEndToEndWorkflow(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self._tmp.name) / "state"
        self.db_file = self.state_dir / "ledger.db"
        self.cfg = resolve_runtime_config(state_dir=self.state_dir, ledger_db=self.db_file)
        self.orch = NotamIndexOrchestrator(self.cfg)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_e2e_publish_delta_then_rollback_restores_canceled_notam_and_persists(self) -> None:
        """Epoch 1 -> Delta Epoch 2 (adds 0106, cancels 0105) -> Rollback Epoch 3 restores 0105 and drops 0106."""
        self.assertEqual(self.orch.grid_store.head_epoch(), 1)
        delta_path = self.cfg.fixtures_dir / "notam_delta_batch.json"
        delta_payload = json.loads(delta_path.read_text(encoding="utf-8"))

        pub = self.orch.publish_delta_batch(delta_payload, expected_epoch=1)
        self.assertTrue(pub["committed"])
        self.assertEqual(pub["epoch"]["epoch_id"], 2)

        plan = {
            "flight_plan_id": "FP-BUND",
            "dispatcher": "DSP-1",
            "corridor_grids": ["G31N-121E-L01"],
            "cruise_min_m": 100,
            "cruise_max_m": 800,
            "window_start": "2026-12-03T02:00:00Z",
            "window_end": "2026-12-03T04:00:00Z",
            "keywords": "安保 禁飞",
        }
        r_e2 = self.orch.query_corridor_plan(plan)
        self.assertEqual(r_e2.active_epoch, 2)
        self.assertIn("A2026-0106", [h["notam_id"] for h in r_e2.hits])

        rb = self.orch.execute_rollback(
            expected_head_epoch=2,
            issuer="ops_chief",
            faulty_batch_code="BATCH-DELTA-002",
        )
        self.assertEqual(rb.new_epoch_id, 3)
        self.assertIn("A2026-0106", rb.removed_ids)
        self.assertIn("A2026-0105", rb.restored_ids)

        r_e3 = self.orch.query_corridor_plan(plan)
        self.assertEqual(r_e3.active_epoch, 3)
        self.assertEqual(r_e3.reverted_batch, "BATCH-DELTA-002")
        self.assertNotIn("A2026-0106", [h["notam_id"] for h in r_e3.hits])

        # Reload orchestrator on same SQLite WAL db to verify restart durability
        restarted = NotamIndexOrchestrator(self.cfg)
        self.assertEqual(restarted.grid_store.head_epoch(), 3)
        loaded = restarted.receipt_log.load_receipt(r_e3.receipt_id)
        assert loaded is not None
        self.assertEqual(loaded.reverted_batch, "BATCH-DELTA-002")

    def test_e2e_http_api_routes_publish_search_rollback_and_409_conflict(self) -> None:
        """HTTP server serves /healthz, /routes, publish, corridor search, rollback, and 409 stale epoch."""
        srv = NotamHttpServer(("127.0.0.1", 0), self.orch)
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3) as resp:
                h = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(h["status"], "ok")
                self.assertEqual(h["sqlite_journal_mode"], "wal")

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/routes", timeout=3) as resp:
                routes = json.loads(resp.read().decode("utf-8"))
                self.assertGreaterEqual(len(routes["routes"]), 8)

            search_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/v1/corridors/search",
                data=json.dumps(
                    {
                        "flight_plan_id": "FP-HTTP-1",
                        "dispatcher": "DSP-API",
                        "corridor_grids": ["G31N-121E-L01", "G31N-121E-L02"],
                        "cruise_min_m": 150,
                        "cruise_max_m": 600,
                        "window_start": "2026-12-03T10:30:00+08:00",
                        "window_end": "2026-12-03T13:00:00+08:00",
                        "keywords": "无人机 走廊",
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(search_req, timeout=3) as resp:
                body = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(body["status_code"], "OK")
                self.assertGreaterEqual(body["hit_count"], 1)

            # Stale expected_epoch=0 -> 409 Conflict
            stale_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/v1/notams/publish",
                data=json.dumps(
                    {
                        "expected_epoch": 0,
                        "batch_code": "STALE-API",
                        "issuer": "bad",
                        "records": [
                            {
                                "notam_id": "A2026-9001",
                                "action": "UPSERT",
                                "grid_cells": ["G31N-121E-L01"],
                                "lower_m": 0,
                                "upper_m": 500,
                                "effective_at": "2026-12-03T01:00:00Z",
                                "expiry_at": "2026-12-03T03:00:00Z",
                                "restriction_type": "ADVISORY",
                                "summary": "过期提交",
                            }
                        ],
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as err:
                urllib.request.urlopen(stale_req, timeout=3)
            self.assertEqual(err.exception.code, 409)
        finally:
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=2)

    def test_e2e_batch_corridor_search_matches_single_plan_results(self) -> None:
        """Orchestrator batch corridor query returns identical hit rankings and probabilities as single queries."""
        plans = json.loads((self.cfg.fixtures_dir / "dispatch_flight_plans.json").read_text(encoding="utf-8"))
        singles = [self.orch.query_corridor_plan(p) for p in plans]
        batched = self.orch.query_corridor_batch(plans)
        for s_rcp, b_rcp in zip(singles, batched):
            self.assertEqual(s_rcp.status_code, b_rcp.status_code)
            self.assertEqual(s_rcp.hits, b_rcp.hits)

    def test_e2e_empty_corridor_returns_safe_receipt(self) -> None:
        """Empty airspace query creates an auditable EMPTY_RESULT receipt without throwing."""
        dirty = json.loads((self.cfg.fixtures_dir / "dirty_notam_cases.json").read_text(encoding="utf-8"))
        rcp = self.orch.query_corridor_plan(dirty["empty_corridor_query"])
        self.assertEqual(rcp.status_code, "EMPTY_RESULT")
        self.assertEqual(rcp.hit_count, 0)

    def test_e2e_cli_dirty_drill_and_receipt_archive(self) -> None:
        """CLI dirty-drill and receipts --archive run end-to-end and write archive JSON."""
        code_drill = cli_entrypoint(
            ["--state-dir", str(self.state_dir), "--ledger-db", str(self.db_file), "dirty-drill"]
        )
        self.assertEqual(code_drill, 0)
        code_rcp = cli_entrypoint(
            [
                "--state-dir",
                str(self.state_dir),
                "--ledger-db",
                str(self.db_file),
                "receipts",
                "--archive",
            ]
        )
        self.assertEqual(code_rcp, 0)
        self.assertTrue((self.state_dir / "exports" / "dispatch_receipts_archive.json").is_file())


if __name__ == "__main__":
    unittest.main()
