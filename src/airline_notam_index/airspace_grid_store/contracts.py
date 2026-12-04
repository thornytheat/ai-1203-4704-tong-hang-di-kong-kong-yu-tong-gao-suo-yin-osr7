"""Data contracts for SQLite WAL airspace epoch storage and optimistic concurrency."""

from __future__ import annotations

from typing import Any, NamedTuple


class StaleEpochWriteError(RuntimeError):
    """Raised when a publish or rollback carries an outdated expected_epoch (TRAP-26)."""

    def __init__(self, expected_epoch: int, head_epoch: int, action: str) -> None:
        self.expected_epoch = expected_epoch
        self.head_epoch = head_epoch
        self.action = action
        super().__init__(
            f"Optimistic lock rejected {action}: expected_epoch={expected_epoch}, head_epoch={head_epoch}"
        )


class EpochCommitMeta(NamedTuple):
    """Persisted metadata header for one immutable index epoch."""

    epoch_id: int
    parent_epoch: int
    batch_code: str
    operation_kind: str
    issuer: str
    reverted_batch: str
    snapshot_digest: str
    active_count: int
    created_utc: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "epoch_id": self.epoch_id,
            "parent_epoch": self.parent_epoch,
            "batch_code": self.batch_code,
            "operation_kind": self.operation_kind,
            "issuer": self.issuer,
            "reverted_batch": self.reverted_batch,
            "snapshot_digest": self.snapshot_digest,
            "active_count": self.active_count,
            "created_utc": self.created_utc,
        }


class EpochSnapshotBundle(NamedTuple):
    """Complete materialized active NOTAM snapshot associated with a specific epoch."""

    meta: EpochCommitMeta
    active_records: tuple[dict[str, Any], ...]
    delta_entries: tuple[dict[str, Any], ...]
    digest_verified: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "meta": self.meta.as_dict(),
            "active_count": len(self.active_records),
            "delta_count": len(self.delta_entries),
            "digest_verified": self.digest_verified,
            "active_records": list(self.active_records),
        }
