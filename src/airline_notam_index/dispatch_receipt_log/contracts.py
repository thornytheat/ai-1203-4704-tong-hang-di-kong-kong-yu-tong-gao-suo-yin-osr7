"""Data contracts for flight dispatcher query receipts and atomic export bundles."""

from __future__ import annotations

from typing import Any, NamedTuple


class DispatchReceiptRecord(NamedTuple):
    """Auditable receipt linking a corridor NOTAM query to active epoch and rollback state."""

    receipt_id: str
    flight_plan_id: str
    dispatcher: str
    active_epoch: int
    epoch_operation: str
    reverted_batch: str
    cache_signature: str
    status_code: str
    hit_count: int
    logsumexp_z: float
    window_start_utc: str
    window_end_utc: str
    hits: tuple[dict[str, Any], ...]
    diagnostics: tuple[str, ...]
    issued_utc: str
    plan_version: int = 1
    request_id: str = ""
    segment_verdicts: tuple[dict[str, Any], ...] = ()
    segments_missing_evidence: tuple[str, ...] = ()
    evidence_budget: int = 0
    idempotent_replay: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "flight_plan_id": self.flight_plan_id,
            "dispatcher": self.dispatcher,
            "active_epoch": self.active_epoch,
            "epoch_operation": self.epoch_operation,
            "reverted_batch": self.reverted_batch,
            "cache_signature": self.cache_signature,
            "status_code": self.status_code,
            "hit_count": self.hit_count,
            "logsumexp_z": round(self.logsumexp_z, 6),
            "window_start_utc": self.window_start_utc,
            "window_end_utc": self.window_end_utc,
            "hits": list(self.hits),
            "diagnostics": list(self.diagnostics),
            "issued_utc": self.issued_utc,
            "plan_version": self.plan_version,
            "request_id": self.request_id,
            "segment_verdicts": list(self.segment_verdicts),
            "segments_missing_evidence": list(self.segments_missing_evidence),
            "evidence_budget": self.evidence_budget,
            "idempotent_replay": self.idempotent_replay,
        }


class ReceiptExportSummary(NamedTuple):
    """Metadata describing an atomically written dispatch receipt archive."""

    export_file: str
    receipt_count: int
    head_epoch: int
    sha256_digest: str
    exported_utc: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "export_file": self.export_file,
            "receipt_count": self.receipt_count,
            "head_epoch": self.head_epoch,
            "sha256_digest": self.sha256_digest,
            "exported_utc": self.exported_utc,
        }
