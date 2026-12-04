"""Controller for atomic epoch switching and monotonic rollback with snapshot hash checks."""

from __future__ import annotations

from typing import Any

from ..airspace_grid_store.contracts import EpochSnapshotBundle
from ..airspace_grid_store.service import AirspaceGridStore
from ..delta_segment_builder.contracts import CompiledIndexSegment
from ..delta_segment_builder.service import DeltaSegmentBuilder
from .contracts import (
    EpochIntegrityReport,
    RollbackExecutionReport,
    RollbackTargetError,
)


class EpochRollbackController:
    """Orchestrates monotonic rollback epochs without mutating historical snapshots."""

    def __init__(self, store: AirspaceGridStore, segment_builder: DeltaSegmentBuilder) -> None:
        self._store = store
        self._builder = segment_builder

    def active_segment(self, config_fingerprint: str, epoch_id: int | None = None) -> CompiledIndexSegment:
        """Load verified epoch snapshot and return its compiled inverted delta segment."""
        bundle = self._store.load_epoch_bundle(epoch_id=epoch_id)
        if bundle is None:
            raise RollbackTargetError("No committed NOTAM epoch exists in ledger")
        if not bundle.digest_verified:
            raise RollbackTargetError(
                f"Snapshot digest verification failed for epoch {bundle.meta.epoch_id}"
            )
        headers = self._store.list_epochs()
        return self._builder.build_or_get(
            bundle=bundle,
            config_fingerprint=config_fingerprint,
            epoch_headers=headers,
        )

    def verify_history_integrity(self) -> EpochIntegrityReport:
        """Re-hash every stored epoch snapshot and report any tampered or missing epoch."""
        headers = self._store.list_epochs()
        corrupted: list[int] = []
        for header in headers:
            bundle = self._store.load_epoch_bundle(header.epoch_id)
            if bundle is None or not bundle.digest_verified:
                corrupted.append(header.epoch_id)
        return EpochIntegrityReport(
            checked_epochs=len(headers),
            head_epoch=headers[-1].epoch_id if headers else 0,
            all_digests_valid=(len(corrupted) == 0),
            corrupted_epochs=tuple(corrupted),
        )

    def rollback_to_epoch(
        self,
        target_epoch_id: int,
        expected_head_epoch: int,
        issuer: str,
        reason_code: str = "DISPATCH_ROLLBACK",
    ) -> RollbackExecutionReport:
        """Roll back active state to target_epoch_id by committing a strictly newer epoch."""
        current_bundle = self._store.load_epoch_bundle()
        if current_bundle is None:
            raise RollbackTargetError("Cannot rollback an empty ledger")

        if target_epoch_id <= 0 or target_epoch_id >= current_bundle.meta.epoch_id:
            raise RollbackTargetError(
                f"target_epoch_id={target_epoch_id} must be in [1, {current_bundle.meta.epoch_id - 1}]"
            )

        target_bundle = self._store.load_epoch_bundle(target_epoch_id)
        if target_bundle is None:
            raise RollbackTargetError(f"Target epoch {target_epoch_id} does not exist")
        if not target_bundle.digest_verified:
            raise RollbackTargetError(f"Target epoch {target_epoch_id} failed snapshot digest check")

        return self._commit_rollback_diff(
            current_bundle=current_bundle,
            target_bundle=target_bundle,
            expected_head_epoch=expected_head_epoch,
            reverted_batch_code=current_bundle.meta.batch_code,
            issuer=issuer,
            batch_code=f"ROLLBACK-TO-E{target_epoch_id}-{reason_code}",
        )

    def rollback_batch(
        self,
        faulty_batch_code: str,
        expected_head_epoch: int,
        issuer: str,
    ) -> RollbackExecutionReport:
        """Cancel a faulty published batch by restoring its pre-batch epoch into a new epoch."""
        headers = self._store.list_epochs()
        matching = [h for h in headers if h.batch_code == faulty_batch_code]
        if not matching:
            raise RollbackTargetError(f"Batch code not found in epoch history: {faulty_batch_code}")
        faulty_epoch = matching[-1]
        if faulty_epoch.parent_epoch <= 0:
            raise RollbackTargetError(
                f"Batch {faulty_batch_code} at epoch {faulty_epoch.epoch_id} has no prior baseline epoch"
            )
        current_bundle = self._store.load_epoch_bundle()
        target_bundle = self._store.load_epoch_bundle(faulty_epoch.parent_epoch)
        if current_bundle is None or target_bundle is None or not target_bundle.digest_verified:
            raise RollbackTargetError("Unable to load verified pre-batch snapshot for rollback")

        return self._commit_rollback_diff(
            current_bundle=current_bundle,
            target_bundle=target_bundle,
            expected_head_epoch=expected_head_epoch,
            reverted_batch_code=faulty_batch_code,
            issuer=issuer,
            batch_code=f"REVERT-{faulty_batch_code}",
        )

    def _commit_rollback_diff(
        self,
        current_bundle: EpochSnapshotBundle,
        target_bundle: EpochSnapshotBundle,
        expected_head_epoch: int,
        reverted_batch_code: str,
        issuer: str,
        batch_code: str,
    ) -> RollbackExecutionReport:
        curr_map: dict[str, dict[str, Any]] = {
            str(r["notam_id"]): r for r in current_bundle.active_records
        }
        targ_map: dict[str, dict[str, Any]] = {
            str(r["notam_id"]): r for r in target_bundle.active_records
        }

        removed_ids = sorted(set(curr_map) - set(targ_map))
        restored_ids = sorted(
            nid for nid in targ_map if nid not in curr_map or curr_map[nid] != targ_map[nid]
        )

        delta_items: list[tuple[str, str, dict[str, Any]]] = []
        for nid in removed_ids:
            delta_items.append((nid, "CANCEL", curr_map[nid]))
        for nid in restored_ids:
            delta_items.append((nid, "UPSERT", targ_map[nid]))

        committed = self._store.commit_reconstructed_epoch(
            expected_epoch=expected_head_epoch,
            batch_code=batch_code,
            issuer=issuer,
            reverted_batch=reverted_batch_code,
            active_records=[targ_map[nid] for nid in sorted(targ_map)],
            delta_items=delta_items,
        )
        return RollbackExecutionReport(
            new_epoch_id=committed.epoch_id,
            previous_head_epoch=current_bundle.meta.epoch_id,
            restored_from_epoch=target_bundle.meta.epoch_id,
            reverted_batch_code=reverted_batch_code,
            active_notam_count=committed.active_count,
            snapshot_digest=committed.snapshot_digest,
            restored_ids=tuple(restored_ids),
            removed_ids=tuple(removed_ids),
        )
