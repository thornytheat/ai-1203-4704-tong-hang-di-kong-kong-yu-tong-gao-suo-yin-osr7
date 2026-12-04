"""Contracts for index epoch switching, rollback execution, and history verification."""

from __future__ import annotations

from typing import Any, NamedTuple


class RollbackTargetError(ValueError):
    """Raised when requested rollback target epoch or batch cannot be resolved safely."""


class RollbackExecutionReport(NamedTuple):
    """Result emitted when rolling back a faulty epoch or batch into a new monotonic epoch."""

    new_epoch_id: int
    previous_head_epoch: int
    restored_from_epoch: int
    reverted_batch_code: str
    active_notam_count: int
    snapshot_digest: str
    restored_ids: tuple[str, ...]
    removed_ids: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "new_epoch_id": self.new_epoch_id,
            "previous_head_epoch": self.previous_head_epoch,
            "restored_from_epoch": self.restored_from_epoch,
            "reverted_batch_code": self.reverted_batch_code,
            "active_notam_count": self.active_notam_count,
            "snapshot_digest": self.snapshot_digest,
            "restored_ids": list(self.restored_ids),
            "removed_ids": list(self.removed_ids),
        }


class EpochIntegrityReport(NamedTuple):
    """Audit result verifying digest integrity across persisted epoch history."""

    checked_epochs: int
    head_epoch: int
    all_digests_valid: bool
    corrupted_epochs: tuple[int, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "checked_epochs": self.checked_epochs,
            "head_epoch": self.head_epoch,
            "all_digests_valid": self.all_digests_valid,
            "corrupted_epochs": list(self.corrupted_epochs),
        }
