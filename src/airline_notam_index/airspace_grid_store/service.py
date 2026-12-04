"""Airspace grid store managing incremental NOTAM epochs with SQLite WAL optimistic locking."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable

from ..notam_ledger import (
    EpochConflictError,
    bootstrap_ledger_schema,
    commit_new_epoch,
    compute_snapshot_digest,
    current_head_epoch,
    fetch_all_epoch_headers,
    fetch_epoch_deltas,
    fetch_epoch_header,
    fetch_epoch_snapshot_records,
    query_wal_mode,
)
from ..notam_parser.contracts import ParsedNotamRecord
from .contracts import EpochCommitMeta, EpochSnapshotBundle, StaleEpochWriteError


def _row_to_meta(row: dict[str, Any]) -> EpochCommitMeta:
    return EpochCommitMeta(
        epoch_id=int(row["epoch_id"]),
        parent_epoch=int(row["parent_epoch"]),
        batch_code=str(row["batch_code"]),
        operation_kind=str(row["operation_kind"]),
        issuer=str(row["issuer"]),
        reverted_batch=str(row.get("reverted_batch", "")),
        snapshot_digest=str(row["snapshot_digest"]),
        active_count=int(row["active_count"]),
        created_utc=str(row["created_utc"]),
    )


class AirspaceGridStore:
    """Stores low-altitude NOTAM snapshots and enforces optimistic epoch locking (TRAP-26)."""

    def __init__(self, db_file: str | Path) -> None:
        self._db_file = Path(db_file)
        bootstrap_ledger_schema(self._db_file)

    @property
    def db_file(self) -> Path:
        return self._db_file

    def wal_mode(self) -> str:
        return query_wal_mode(self._db_file)

    def head_epoch(self) -> int:
        return current_head_epoch(self._db_file)

    def list_epochs(self) -> list[EpochCommitMeta]:
        return [_row_to_meta(row) for row in fetch_all_epoch_headers(self._db_file)]

    def load_epoch_bundle(self, epoch_id: int | None = None) -> EpochSnapshotBundle | None:
        header = fetch_epoch_header(self._db_file, epoch_id=epoch_id)
        if header is None:
            return None
        meta = _row_to_meta(header)
        records = fetch_epoch_snapshot_records(self._db_file, meta.epoch_id)
        deltas = fetch_epoch_deltas(self._db_file, meta.epoch_id)
        computed = compute_snapshot_digest(records)
        return EpochSnapshotBundle(
            meta=meta,
            active_records=tuple(records),
            delta_entries=tuple(deltas),
            digest_verified=(computed == meta.snapshot_digest),
        )

    def apply_delta_publish(
        self,
        expected_epoch: int,
        batch_code: str,
        issuer: str,
        parsed_records: Iterable[ParsedNotamRecord],
    ) -> EpochCommitMeta:
        """Apply incremental UPSERT/CANCEL batch onto expected_epoch under optimistic lock (TRAP-26)."""
        record_list = list(parsed_records)
        if not record_list:
            raise ValueError("Cannot commit an empty delta batch")

        actual_head = self.head_epoch()
        if actual_head != expected_epoch:
            raise StaleEpochWriteError(expected_epoch, actual_head, "DELTA_PUBLISH")

        active_map: dict[str, dict[str, Any]] = {}
        if expected_epoch > 0:
            for existing in fetch_epoch_snapshot_records(self._db_file, expected_epoch):
                active_map[str(existing["notam_id"])] = existing

        delta_rows: list[tuple[str, str, dict[str, Any]]] = []
        for item in record_list:
            serialized = item.as_storage_dict()
            delta_rows.append((item.notam_id, item.action, serialized))
            if item.action == "CANCEL":
                active_map.pop(item.notam_id, None)
            else:
                active_map[item.notam_id] = serialized

        next_snapshot = [active_map[nid] for nid in sorted(active_map)]
        try:
            committed = commit_new_epoch(
                db_file=self._db_file,
                expected_epoch=expected_epoch,
                batch_code=batch_code,
                operation_kind="DELTA_PUBLISH",
                issuer=issuer,
                delta_items=delta_rows,
                active_records=next_snapshot,
            )
        except EpochConflictError as exc:
            raise StaleEpochWriteError(exc.expected_epoch, exc.actual_epoch, exc.operation) from exc
        return _row_to_meta(committed)

    def commit_reconstructed_epoch(
        self,
        expected_epoch: int,
        batch_code: str,
        issuer: str,
        reverted_batch: str,
        active_records: list[dict[str, Any]],
        delta_items: list[tuple[str, str, dict[str, Any]]],
    ) -> EpochCommitMeta:
        """Persist a new monotonically increasing rollback epoch guarded by optimistic lock."""
        try:
            committed = commit_new_epoch(
                db_file=self._db_file,
                expected_epoch=expected_epoch,
                batch_code=batch_code,
                operation_kind="ROLLBACK_EPOCH",
                issuer=issuer,
                delta_items=delta_items,
                active_records=active_records,
                reverted_batch=reverted_batch,
            )
        except EpochConflictError as exc:
            raise StaleEpochWriteError(exc.expected_epoch, exc.actual_epoch, exc.operation) from exc
        return _row_to_meta(committed)

    def list_grid_notam_ids(self, grid_code: str, epoch_id: int | None = None) -> list[str]:
        """Retrieve active NOTAM IDs intersecting a specific airspace grid cell."""
        bundle = self.load_epoch_bundle(epoch_id=epoch_id)
        if bundle is None:
            return []
        target = grid_code.strip().upper()
        matched = [
            str(rec["notam_id"])
            for rec in bundle.active_records
            if target in rec.get("grid_cells", [])
        ]
        return sorted(matched)
