"""Receipt logging service backed by SQLite WAL and crash-safe atomic JSON exports."""

from __future__ import annotations

import hashlib
import json
import uuid
from pathlib import Path
from typing import Any

from ..airspace_grid_store.contracts import EpochCommitMeta
from ..corridor_searcher.contracts import CorridorSearchResult, SegmentedCorridorResult
from ..notam_ledger import (
    atomic_dump_json,
    bootstrap_ledger_schema,
    current_head_epoch,
    now_utc_iso,
    persist_receipt_row_idempotent,
    query_receipt_by_id,
    query_recent_receipts,
)
from ..window_validity_eval.contracts import FlightCorridorQuery
from .contracts import DispatchReceiptRecord, ReceiptExportSummary


class DispatchReceiptLogger:
    """Persists signed dispatcher query receipts and exports atomic JSON archives."""

    def __init__(self, db_file: str | Path, export_dir: str | Path) -> None:
        self._db_file = Path(db_file)
        self._export_dir = Path(export_dir)
        bootstrap_ledger_schema(self._db_file)
        self._export_dir.mkdir(parents=True, exist_ok=True)

    def issue_receipt(
        self,
        query: FlightCorridorQuery,
        epoch_meta: EpochCommitMeta,
        search_result: CorridorSearchResult | SegmentedCorridorResult,
    ) -> DispatchReceiptRecord:
        """Create and persist a flight dispatch receipt anchored to active epoch metadata.

        Requests carrying a request_id are idempotent: a timeout retry of the same
        (flight_plan_id, plan_version, request_id) returns the first persisted receipt
        flagged as idempotent_replay instead of writing a duplicate row.
        """
        plan_version = int(getattr(query, "plan_version", 1))
        request_id = str(getattr(query, "request_id", ""))
        segment_verdicts = tuple(
            v.as_dict() for v in getattr(search_result, "segment_verdicts", ())
        )
        missing = tuple(getattr(search_result, "segments_missing_evidence", ()))
        evidence_budget = int(getattr(search_result, "evidence_budget", 0))

        record = DispatchReceiptRecord(
            receipt_id=f"RCP-{uuid.uuid4().hex[:12].upper()}",
            flight_plan_id=query.flight_plan_id,
            dispatcher=query.dispatcher,
            active_epoch=epoch_meta.epoch_id,
            epoch_operation=epoch_meta.operation_kind,
            reverted_batch=epoch_meta.reverted_batch,
            cache_signature=search_result.cache_signature,
            status_code=search_result.status_code,
            hit_count=len(search_result.hits),
            logsumexp_z=search_result.logsumexp_z,
            window_start_utc=query.window_start_utc,
            window_end_utc=query.window_end_utc,
            hits=tuple(h.as_dict() for h in search_result.hits),
            diagnostics=tuple(search_result.diagnostics),
            issued_utc=now_utc_iso(),
            plan_version=plan_version,
            request_id=request_id,
            segment_verdicts=segment_verdicts,
            segments_missing_evidence=missing,
            evidence_budget=evidence_budget,
        )
        inserted, existing = persist_receipt_row_idempotent(
            self._db_file,
            {
                "receipt_id": record.receipt_id,
                "flight_plan_id": record.flight_plan_id,
                "dispatcher": record.dispatcher,
                "active_epoch": record.active_epoch,
                "status_code": record.status_code,
                "hit_count": record.hit_count,
                "rollback_origin": record.reverted_batch,
                "payload": record.as_dict(),
                "issued_utc": record.issued_utc,
                "plan_version": record.plan_version,
                "request_id": record.request_id,
            },
        )
        if not inserted and existing is not None:
            return self._record_from_payload(existing, idempotent_replay=True)
        return record

    @staticmethod
    def _record_from_payload(
        raw: dict[str, Any],
        idempotent_replay: bool = False,
    ) -> DispatchReceiptRecord:
        return DispatchReceiptRecord(
            receipt_id=str(raw["receipt_id"]),
            flight_plan_id=str(raw["flight_plan_id"]),
            dispatcher=str(raw["dispatcher"]),
            active_epoch=int(raw["active_epoch"]),
            epoch_operation=str(raw["epoch_operation"]),
            reverted_batch=str(raw.get("reverted_batch", "")),
            cache_signature=str(raw["cache_signature"]),
            status_code=str(raw["status_code"]),
            hit_count=int(raw["hit_count"]),
            logsumexp_z=float(raw["logsumexp_z"]),
            window_start_utc=str(raw["window_start_utc"]),
            window_end_utc=str(raw["window_end_utc"]),
            hits=tuple(raw.get("hits", [])),
            diagnostics=tuple(raw.get("diagnostics", [])),
            issued_utc=str(raw["issued_utc"]),
            plan_version=int(raw.get("plan_version", 1)),
            request_id=str(raw.get("request_id", "")),
            segment_verdicts=tuple(raw.get("segment_verdicts", [])),
            segments_missing_evidence=tuple(raw.get("segments_missing_evidence", [])),
            evidence_budget=int(raw.get("evidence_budget", 0)),
            idempotent_replay=idempotent_replay,
        )

    def load_receipt(self, receipt_id: str) -> DispatchReceiptRecord | None:
        raw = query_receipt_by_id(self._db_file, receipt_id)
        if raw is None:
            return None
        return self._record_from_payload(raw)

    def recent_summaries(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = query_recent_receipts(self._db_file, limit=limit)
        return [
            {
                "receipt_id": r["receipt_id"],
                "flight_plan_id": r["flight_plan_id"],
                "dispatcher": r["dispatcher"],
                "active_epoch": r["active_epoch"],
                "epoch_operation": r["epoch_operation"],
                "reverted_batch": r.get("reverted_batch", ""),
                "status_code": r["status_code"],
                "hit_count": r["hit_count"],
                "issued_utc": r["issued_utc"],
                "plan_version": r.get("plan_version", 1),
                "request_id": r.get("request_id", ""),
                "segments_missing_evidence": r.get("segments_missing_evidence", []),
            }
            for r in rows
        ]

    def dump_atomic_archive(
        self,
        archive_name: str = "dispatch_receipts_archive.json",
        limit: int = 200,
    ) -> ReceiptExportSummary:
        """Atomically persist recent dispatch receipts to JSON with integrity SHA-256."""
        rows = query_recent_receipts(self._db_file, limit=limit)
        head_ep = current_head_epoch(self._db_file)
        exported_utc = now_utc_iso()
        envelope: dict[str, Any] = {
            "exported_utc": exported_utc,
            "head_epoch": head_ep,
            "receipt_count": len(rows),
            "receipts": rows,
        }
        digest = hashlib.sha256(
            json.dumps(envelope, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        envelope["sha256_digest"] = digest
        out_path = atomic_dump_json(self._export_dir / archive_name, envelope)
        return ReceiptExportSummary(
            export_file=str(out_path),
            receipt_count=len(rows),
            head_epoch=head_ep,
            sha256_digest=digest,
            exported_utc=exported_utc,
        )
