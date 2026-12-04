"""Top-level NOTAM indexing, rollback, and corridor search orchestrator."""

from __future__ import annotations

import json
from typing import Any, Iterable

from .airspace_grid_store import AirspaceGridStore, EpochCommitMeta
from .corridor_searcher import CorridorSearcher, SegmentedCorridorResult
from .delta_segment_builder import DeltaSegmentBuilder
from .dispatch_receipt_log import DispatchReceiptLogger, DispatchReceiptRecord
from .epoch_rollback_ctl import EpochRollbackController, RollbackExecutionReport
from .notam_ledger import advance_plan_version
from .notam_parser import parse_notam_batch
from .runtime_cfg import NotamRuntimeConfig, resolve_runtime_config
from .window_validity_eval import WindowValidityEvaluator
from .window_validity_eval.contracts import FlightCorridorQuery
from .window_validity_eval.service import build_flight_query, fingerprint_segments


class NotamIndexOrchestrator:
    """Coordinates NOTAM parsing, epoch publishing, rollback, corridor retrieval, and receipts."""

    def __init__(self, cfg: NotamRuntimeConfig | None = None) -> None:
        self.cfg = cfg or resolve_runtime_config()
        self.grid_store = AirspaceGridStore(self.cfg.ledger_db)
        self.segment_builder = DeltaSegmentBuilder(altitude_band_step_m=300)
        self.rollback_ctl = EpochRollbackController(self.grid_store, self.segment_builder)
        self.window_eval = WindowValidityEvaluator(
            bucket_minutes=int(self.cfg.airspace_grid.get("bucket_minutes", 15))
        )
        self.searcher = CorridorSearcher(
            airspace_cfg=self.cfg.airspace_grid,
            ranking_cfg=self.cfg.ranking_weights,
        )
        self.receipt_log = DispatchReceiptLogger(
            db_file=self.cfg.ledger_db,
            export_dir=self.cfg.state_dir / "exports",
        )
        self._seed_initial_epoch_if_empty()

    def _seed_initial_epoch_if_empty(self) -> None:
        if self.grid_store.head_epoch() > 0:
            return
        baseline_file = self.cfg.fixtures_dir / "notam_baseline_batch.json"
        if baseline_file.is_file():
            payload = json.loads(baseline_file.read_text(encoding="utf-8"))
            self.publish_delta_batch(payload, expected_epoch=0)

    def publish_delta_batch(
        self,
        batch_payload: dict[str, Any],
        expected_epoch: int,
    ) -> dict[str, Any]:
        """Parse batch, isolate dirty records, commit new epoch, and refresh segment cache."""
        parsed = parse_notam_batch(
            batch_payload,
            bucket_minutes=int(self.cfg.airspace_grid.get("bucket_minutes", 15)),
            altitude_ceiling_m=int(self.cfg.airspace_grid.get("altitude_ceiling_m", 3000)),
        )
        if not parsed.valid_records:
            return {
                "committed": False,
                "reason": "ALL_RECORDS_QUARANTINED",
                "head_epoch": self.grid_store.head_epoch(),
                "quarantined": [q.as_dict() for q in parsed.quarantined],
            }

        meta = self.grid_store.apply_delta_publish(
            expected_epoch=expected_epoch,
            batch_code=parsed.batch_code,
            issuer=parsed.issuer,
            parsed_records=parsed.valid_records,
        )
        segment = self.rollback_ctl.active_segment(
            config_fingerprint=self.cfg.fingerprint(),
            epoch_id=meta.epoch_id,
        )
        return {
            "committed": True,
            "epoch": meta.as_dict(),
            "segment": segment.summary_dict(),
            "quarantined": [q.as_dict() for q in parsed.quarantined],
        }

    def execute_rollback(
        self,
        expected_head_epoch: int,
        issuer: str,
        target_epoch_id: int | None = None,
        faulty_batch_code: str | None = None,
    ) -> RollbackExecutionReport:
        """Roll back to target epoch or cancel faulty batch, creating a monotonic new epoch."""
        if faulty_batch_code:
            report = self.rollback_ctl.rollback_batch(
                faulty_batch_code=faulty_batch_code,
                expected_head_epoch=expected_head_epoch,
                issuer=issuer,
            )
        elif target_epoch_id is not None:
            report = self.rollback_ctl.rollback_to_epoch(
                target_epoch_id=target_epoch_id,
                expected_head_epoch=expected_head_epoch,
                issuer=issuer,
            )
        else:
            raise ValueError("Must provide either target_epoch_id or faulty_batch_code")

        # Refresh compiled inverted segment so stale epoch cache is immediately invalidated
        self.rollback_ctl.active_segment(
            config_fingerprint=self.cfg.fingerprint(),
            epoch_id=report.new_epoch_id,
        )
        return report

    def reassign_plan_segments(
        self,
        flight_plan_id: str,
        new_plan_version: int,
        issuer: str = "dispatch_api",
        segment_fingerprint: str = "",
    ) -> dict[str, Any]:
        """Register a segment reassignment by monotonically advancing the plan's version.

        A version at or below the registered current one is a late old-version record:
        equal versions are idempotent no-ops, lower versions raise StalePlanVersionError.
        """
        return advance_plan_version(
            self.cfg.ledger_db,
            str(flight_plan_id),
            int(new_plan_version),
            segment_fingerprint=segment_fingerprint,
            issuer=issuer,
        )

    def _advance_plan_registry(self, flight_query: FlightCorridorQuery) -> None:
        """Bind the query's plan version to the registry before any receipt is signed.

        Unknown plans register at their version; higher versions advance the registry
        (inline reassignment); a lower version raises StalePlanVersionError so a late
        old-version record can never be signed into a current receipt.
        """
        advance_plan_version(
            self.cfg.ledger_db,
            flight_query.flight_plan_id,
            flight_query.plan_version,
            segment_fingerprint=fingerprint_segments(flight_query.effective_segments()),
            issuer=flight_query.dispatcher,
        )

    def _default_evidence_budget(self) -> int:
        rank_cfg = self.cfg.ranking_weights
        return int(
            rank_cfg.get("default_evidence_budget", rank_cfg.get("default_top_n", 10))
        )

    def _execute_segmented_search(
        self,
        segment: Any,
        flight_query: FlightCorridorQuery,
    ) -> SegmentedCorridorResult:
        """Evaluate each route leg independently, then let retrieval pick receipt evidence."""
        per_segment: list[tuple[str, Any]] = []
        for leg in flight_query.effective_segments():
            leg_view = flight_query.segment_view(leg)
            window_hits = self.window_eval.evaluate_single(segment, leg_view)
            leg_result = self.searcher.search_corridor(segment, leg_view, window_hits)
            per_segment.append((leg.segment_id, leg_result))
        budget = flight_query.evidence_budget or self._default_evidence_budget()
        return self.searcher.select_segment_evidence(flight_query, per_segment, budget)

    def query_corridor_plan(
        self,
        plan_payload: dict[str, Any],
        epoch_id: int | None = None,
    ) -> DispatchReceiptRecord:
        """Evaluate one flight plan against active (or specified) epoch and persist receipt."""
        flight_query = build_flight_query(
            plan_payload,
            default_top_n=int(self.cfg.ranking_weights.get("default_top_n", 10)),
        )
        self._advance_plan_registry(flight_query)
        bundle = self.grid_store.load_epoch_bundle(epoch_id=epoch_id)
        if bundle is None:
            raise RuntimeError("No active NOTAM epoch available")
        segment = self.rollback_ctl.active_segment(
            config_fingerprint=self.cfg.fingerprint(),
            epoch_id=bundle.meta.epoch_id,
        )
        search_res = self._execute_segmented_search(segment, flight_query)
        return self.receipt_log.issue_receipt(flight_query, bundle.meta, search_res)

    def query_corridor_batch(
        self,
        plan_payloads: Iterable[dict[str, Any]],
        epoch_id: int | None = None,
    ) -> list[DispatchReceiptRecord]:
        """Run batch-invariant corridor NOTAM retrieval for multiple flight plans."""
        bundle = self.grid_store.load_epoch_bundle(epoch_id=epoch_id)
        if bundle is None:
            raise RuntimeError("No active NOTAM epoch available")
        segment = self.rollback_ctl.active_segment(
            config_fingerprint=self.cfg.fingerprint(),
            epoch_id=bundle.meta.epoch_id,
        )
        default_top_n = int(self.cfg.ranking_weights.get("default_top_n", 10))
        queries = [build_flight_query(p, default_top_n=default_top_n) for p in plan_payloads]

        receipts: list[DispatchReceiptRecord] = []
        for q in queries:
            self._advance_plan_registry(q)
            res = self._execute_segmented_search(segment, q)
            receipts.append(self.receipt_log.issue_receipt(q, bundle.meta, res))
        return receipts

    def health_summary(self) -> dict[str, Any]:
        integrity = self.rollback_ctl.verify_history_integrity()
        return {
            "service": "airline_notam_index",
            "sqlite_journal_mode": self.grid_store.wal_mode(),
            "head_epoch": self.grid_store.head_epoch(),
            "config_fingerprint": self.cfg.fingerprint(),
            "integrity": integrity.as_dict(),
            "segment_cache": self.segment_builder.telemetry().as_dict(),
        }
