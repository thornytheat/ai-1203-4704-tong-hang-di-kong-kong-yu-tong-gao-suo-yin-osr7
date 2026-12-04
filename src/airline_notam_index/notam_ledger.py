"""Functional SQLite WAL ledger and atomic JSON dump helpers for NOTAM indexing."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_LEDGER_LOCKS: dict[str, threading.RLock] = {}
_LOCK_REGISTRY_GUARD = threading.Lock()


class EpochConflictError(RuntimeError):
    """Raised when an optimistic-lock mutation targets an outdated index epoch."""

    def __init__(self, expected_epoch: int, actual_epoch: int, operation: str) -> None:
        self.expected_epoch = expected_epoch
        self.actual_epoch = actual_epoch
        self.operation = operation
        super().__init__(
            f"Epoch mismatch during {operation}: expected={expected_epoch}, actual={actual_epoch}"
        )


class StalePlanVersionError(RuntimeError):
    """Raised when a dispatch request carries a plan version older than the registered current one."""

    def __init__(self, flight_plan_id: str, plan_version: int, current_version: int) -> None:
        self.flight_plan_id = flight_plan_id
        self.plan_version = plan_version
        self.current_version = current_version
        super().__init__(
            f"Stale plan version for {flight_plan_id}: "
            f"request_version={plan_version}, current_version={current_version}"
        )


def ledger_lock_for(db_file: Path) -> threading.RLock:
    """Return process-level reentrant lock keyed by canonical SQLite file path."""
    key = str(db_file.resolve())
    with _LOCK_REGISTRY_GUARD:
        lock = _LEDGER_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _LEDGER_LOCKS[key] = lock
        return lock


def now_utc_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def open_wal_connection(db_file: str | Path) -> sqlite3.Connection:
    """Open SQLite connection configured with WAL mode, foreign keys, and busy timeout."""
    path = Path(db_file)
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(path), timeout=25.0, isolation_level=None)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode = WAL;")
    connection.execute("PRAGMA synchronous = NORMAL;")
    connection.execute("PRAGMA foreign_keys = ON;")
    connection.execute("PRAGMA busy_timeout = 5000;")
    return connection


def bootstrap_ledger_schema(db_file: str | Path) -> None:
    """Create SQLite tables for epochs, delta segments, materialized snapshots, and receipts."""
    path = Path(db_file)
    with ledger_lock_for(path):
        conn = open_wal_connection(path)
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS index_epochs (
                    epoch_id INTEGER PRIMARY KEY,
                    parent_epoch INTEGER NOT NULL,
                    batch_code TEXT NOT NULL,
                    operation_kind TEXT NOT NULL,
                    issuer TEXT NOT NULL,
                    reverted_batch TEXT NOT NULL DEFAULT '',
                    snapshot_digest TEXT NOT NULL,
                    active_count INTEGER NOT NULL,
                    created_utc TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS epoch_delta_items (
                    epoch_id INTEGER NOT NULL,
                    notam_id TEXT NOT NULL,
                    action TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    PRIMARY KEY (epoch_id, notam_id),
                    FOREIGN KEY (epoch_id) REFERENCES index_epochs(epoch_id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS epoch_active_snapshot (
                    epoch_id INTEGER NOT NULL,
                    notam_id TEXT NOT NULL,
                    grid_cells_json TEXT NOT NULL,
                    lower_m INTEGER NOT NULL,
                    upper_m INTEGER NOT NULL,
                    effective_epoch_s INTEGER NOT NULL,
                    expiry_epoch_s INTEGER NOT NULL,
                    restriction_type TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    slot_rank INTEGER NOT NULL,
                    record_json TEXT NOT NULL,
                    PRIMARY KEY (epoch_id, notam_id),
                    FOREIGN KEY (epoch_id) REFERENCES index_epochs(epoch_id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS dispatch_receipts (
                    receipt_id TEXT PRIMARY KEY,
                    flight_plan_id TEXT NOT NULL,
                    dispatcher TEXT NOT NULL,
                    active_epoch INTEGER NOT NULL,
                    status_code TEXT NOT NULL,
                    hit_count INTEGER NOT NULL,
                    rollback_origin TEXT NOT NULL,
                    receipt_json TEXT NOT NULL,
                    issued_utc TEXT NOT NULL,
                    plan_version INTEGER NOT NULL DEFAULT 1,
                    request_id TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS flight_plan_registry (
                    flight_plan_id TEXT PRIMARY KEY,
                    current_version INTEGER NOT NULL,
                    segment_fingerprint TEXT NOT NULL DEFAULT '',
                    issuer TEXT NOT NULL DEFAULT '',
                    updated_utc TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_snapshot_epoch ON epoch_active_snapshot(epoch_id);
                CREATE INDEX IF NOT EXISTS idx_receipt_issued ON dispatch_receipts(issued_utc DESC);
                """
            )
            # Legacy databases created before plan versioning: add missing columns in place.
            receipt_cols = {
                str(r["name"]) for r in conn.execute("PRAGMA table_info(dispatch_receipts)")
            }
            if "plan_version" not in receipt_cols:
                conn.execute(
                    "ALTER TABLE dispatch_receipts ADD COLUMN plan_version INTEGER NOT NULL DEFAULT 1;"
                )
            if "request_id" not in receipt_cols:
                conn.execute(
                    "ALTER TABLE dispatch_receipts ADD COLUMN request_id TEXT NOT NULL DEFAULT '';"
                )
            # Idempotency guard: one persisted receipt per (plan, version, request_id).
            # Rows without a request_id (legacy fire-and-forget queries) are excluded.
            conn.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS ux_receipt_idempotent_key
                ON dispatch_receipts(flight_plan_id, plan_version, request_id)
                WHERE request_id <> '';
                """
            )
        finally:
            conn.close()


def query_wal_mode(db_file: str | Path) -> str:
    conn = open_wal_connection(db_file)
    try:
        row = conn.execute("PRAGMA journal_mode;").fetchone()
        return str(row[0]).lower() if row else ""
    finally:
        conn.close()


def current_head_epoch(db_file: str | Path) -> int:
    conn = open_wal_connection(db_file)
    try:
        row = conn.execute("SELECT COALESCE(MAX(epoch_id), 0) AS head FROM index_epochs;").fetchone()
        return int(row["head"]) if row else 0
    finally:
        conn.close()


def compute_snapshot_digest(active_records: list[dict[str, Any]]) -> str:
    """Compute canonical SHA-256 integrity hash over sorted active NOTAM records."""
    ordered = sorted(active_records, key=lambda rec: str(rec["notam_id"]))
    encoded = json.dumps(ordered, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def commit_new_epoch(
    db_file: str | Path,
    expected_epoch: int,
    batch_code: str,
    operation_kind: str,
    issuer: str,
    delta_items: list[tuple[str, str, dict[str, Any]]],
    active_records: list[dict[str, Any]],
    reverted_batch: str = "",
) -> dict[str, Any]:
    """Atomically commit next monotonic epoch after verifying expected_epoch lock."""
    path = Path(db_file)
    snapshot_digest = compute_snapshot_digest(active_records)
    created_utc = now_utc_iso()

    with ledger_lock_for(path):
        conn = open_wal_connection(path)
        try:
            conn.execute("BEGIN IMMEDIATE;")
            row = conn.execute("SELECT COALESCE(MAX(epoch_id), 0) AS head FROM index_epochs;").fetchone()
            actual_head = int(row["head"]) if row else 0
            if actual_head != expected_epoch:
                conn.execute("ROLLBACK;")
                raise EpochConflictError(expected_epoch, actual_head, operation_kind)

            next_epoch = actual_head + 1
            conn.execute(
                """
                INSERT INTO index_epochs (
                    epoch_id, parent_epoch, batch_code, operation_kind, issuer,
                    reverted_batch, snapshot_digest, active_count, created_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    next_epoch,
                    actual_head,
                    batch_code,
                    operation_kind,
                    issuer,
                    reverted_batch,
                    snapshot_digest,
                    len(active_records),
                    created_utc,
                ),
            )
            if delta_items:
                conn.executemany(
                    """
                    INSERT INTO epoch_delta_items (epoch_id, notam_id, action, payload_json)
                    VALUES (?, ?, ?, ?);
                    """,
                    [
                        (next_epoch, nid, act, json.dumps(payload, ensure_ascii=False))
                        for nid, act, payload in delta_items
                    ],
                )
            if active_records:
                conn.executemany(
                    """
                    INSERT INTO epoch_active_snapshot (
                        epoch_id, notam_id, grid_cells_json, lower_m, upper_m,
                        effective_epoch_s, expiry_epoch_s, restriction_type,
                        summary, slot_rank, record_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    [
                        (
                            next_epoch,
                            str(rec["notam_id"]),
                            json.dumps(list(rec["grid_cells"]), ensure_ascii=False),
                            int(rec["lower_m"]),
                            int(rec["upper_m"]),
                            int(rec["effective_epoch_s"]),
                            int(rec["expiry_epoch_s"]),
                            str(rec["restriction_type"]),
                            str(rec["summary"]),
                            int(rec.get("slot_rank", 1)),
                            json.dumps(rec, ensure_ascii=False),
                        )
                        for rec in active_records
                    ],
                )
            conn.execute("COMMIT;")
            return {
                "epoch_id": next_epoch,
                "parent_epoch": actual_head,
                "batch_code": batch_code,
                "operation_kind": operation_kind,
                "issuer": issuer,
                "reverted_batch": reverted_batch,
                "snapshot_digest": snapshot_digest,
                "active_count": len(active_records),
                "created_utc": created_utc,
            }
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()


def fetch_epoch_header(db_file: str | Path, epoch_id: int | None = None) -> dict[str, Any] | None:
    conn = open_wal_connection(db_file)
    try:
        if epoch_id is None:
            row = conn.execute("SELECT * FROM index_epochs ORDER BY epoch_id DESC LIMIT 1;").fetchone()
        else:
            row = conn.execute("SELECT * FROM index_epochs WHERE epoch_id = ?;", (epoch_id,)).fetchone()
        return dict(row) if row is not None else None
    finally:
        conn.close()


def fetch_all_epoch_headers(db_file: str | Path) -> list[dict[str, Any]]:
    conn = open_wal_connection(db_file)
    try:
        rows = conn.execute("SELECT * FROM index_epochs ORDER BY epoch_id ASC;").fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def fetch_epoch_snapshot_records(db_file: str | Path, epoch_id: int) -> list[dict[str, Any]]:
    conn = open_wal_connection(db_file)
    try:
        rows = conn.execute(
            "SELECT record_json FROM epoch_active_snapshot WHERE epoch_id = ? ORDER BY notam_id ASC;",
            (epoch_id,),
        ).fetchall()
        return [json.loads(str(r["record_json"])) for r in rows]
    finally:
        conn.close()


def fetch_epoch_deltas(db_file: str | Path, epoch_id: int) -> list[dict[str, Any]]:
    conn = open_wal_connection(db_file)
    try:
        rows = conn.execute(
            "SELECT notam_id, action, payload_json FROM epoch_delta_items WHERE epoch_id = ? ORDER BY notam_id ASC;",
            (epoch_id,),
        ).fetchall()
        return [
            {
                "notam_id": str(r["notam_id"]),
                "action": str(r["action"]),
                "payload": json.loads(str(r["payload_json"])),
            }
            for r in rows
        ]
    finally:
        conn.close()


def persist_receipt_row(db_file: str | Path, row: dict[str, Any]) -> None:
    path = Path(db_file)
    with ledger_lock_for(path):
        conn = open_wal_connection(path)
        try:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                INSERT OR REPLACE INTO dispatch_receipts (
                    receipt_id, flight_plan_id, dispatcher, active_epoch,
                    status_code, hit_count, rollback_origin, receipt_json, issued_utc,
                    plan_version, request_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    row["receipt_id"],
                    row["flight_plan_id"],
                    row["dispatcher"],
                    int(row["active_epoch"]),
                    row["status_code"],
                    int(row["hit_count"]),
                    row["rollback_origin"],
                    json.dumps(row["payload"], ensure_ascii=False),
                    row["issued_utc"],
                    int(row.get("plan_version", 1)),
                    str(row.get("request_id", "")),
                ),
            )
            conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()


def persist_receipt_row_idempotent(
    db_file: str | Path,
    row: dict[str, Any],
) -> tuple[bool, dict[str, Any] | None]:
    """Insert a receipt row, deduplicating on (flight_plan_id, plan_version, request_id).

    Returns (True, None) when the row was persisted. When a receipt already exists for
    the same idempotency key (a timeout retry of the same dispatch request), no new row
    is written and the first persisted receipt payload is returned as (False, payload).
    Requests without request_id are always persisted as fresh rows.
    """
    request_id = str(row.get("request_id", ""))
    if not request_id:
        persist_receipt_row(db_file, row)
        return True, None

    path = Path(db_file)
    with ledger_lock_for(path):
        conn = open_wal_connection(path)
        try:
            conn.execute("BEGIN IMMEDIATE;")
            existing = conn.execute(
                """
                SELECT receipt_json FROM dispatch_receipts
                WHERE flight_plan_id = ? AND plan_version = ? AND request_id = ?;
                """,
                (row["flight_plan_id"], int(row.get("plan_version", 1)), request_id),
            ).fetchone()
            if existing is not None:
                conn.execute("ROLLBACK;")
                return False, json.loads(str(existing["receipt_json"]))
            try:
                conn.execute(
                    """
                    INSERT INTO dispatch_receipts (
                        receipt_id, flight_plan_id, dispatcher, active_epoch,
                        status_code, hit_count, rollback_origin, receipt_json, issued_utc,
                        plan_version, request_id
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        row["receipt_id"],
                        row["flight_plan_id"],
                        row["dispatcher"],
                        int(row["active_epoch"]),
                        row["status_code"],
                        int(row["hit_count"]),
                        row["rollback_origin"],
                        json.dumps(row["payload"], ensure_ascii=False),
                        row["issued_utc"],
                        int(row.get("plan_version", 1)),
                        request_id,
                    ),
                )
            except sqlite3.IntegrityError:
                # Lost a cross-process race on the idempotency key: replay the winner's receipt.
                conn.execute("ROLLBACK;")
                conn.execute("BEGIN;")
                winner = conn.execute(
                    """
                    SELECT receipt_json FROM dispatch_receipts
                    WHERE flight_plan_id = ? AND plan_version = ? AND request_id = ?;
                    """,
                    (row["flight_plan_id"], int(row.get("plan_version", 1)), request_id),
                ).fetchone()
                conn.execute("COMMIT;")
                if winner is not None:
                    return False, json.loads(str(winner["receipt_json"]))
                raise
            conn.execute("COMMIT;")
            return True, None
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()


def advance_plan_version(
    db_file: str | Path,
    flight_plan_id: str,
    new_version: int,
    segment_fingerprint: str = "",
    issuer: str = "",
) -> dict[str, Any]:
    """Register or monotonically advance the current dispatched version of a flight plan.

    First sight of a plan registers its version; a higher version (segment reassignment)
    advances the registry; an equal version is an idempotent no-op; a lower version is a
    late old-version record and raises StalePlanVersionError so it can never be signed
    into a current receipt.
    """
    path = Path(db_file)
    plan_id = str(flight_plan_id)
    version = int(new_version)
    with ledger_lock_for(path):
        conn = open_wal_connection(path)
        try:
            conn.execute("BEGIN IMMEDIATE;")
            row = conn.execute(
                "SELECT * FROM flight_plan_registry WHERE flight_plan_id = ?;",
                (plan_id,),
            ).fetchone()
            now = now_utc_iso()
            if row is None:
                conn.execute(
                    """
                    INSERT INTO flight_plan_registry (
                        flight_plan_id, current_version, segment_fingerprint, issuer, updated_utc
                    ) VALUES (?, ?, ?, ?, ?);
                    """,
                    (plan_id, version, segment_fingerprint, issuer, now),
                )
                conn.execute("COMMIT;")
                return {
                    "flight_plan_id": plan_id,
                    "previous_version": 0,
                    "current_version": version,
                    "segment_fingerprint": segment_fingerprint,
                    "issuer": issuer,
                    "updated_utc": now,
                    "unchanged": False,
                }
            current = int(row["current_version"])
            if version < current:
                conn.execute("ROLLBACK;")
                raise StalePlanVersionError(plan_id, version, current)
            if version == current:
                conn.execute("COMMIT;")
                return {
                    "flight_plan_id": plan_id,
                    "previous_version": current,
                    "current_version": current,
                    "segment_fingerprint": str(row["segment_fingerprint"]),
                    "issuer": str(row["issuer"]),
                    "updated_utc": str(row["updated_utc"]),
                    "unchanged": True,
                }
            conn.execute(
                """
                UPDATE flight_plan_registry
                SET current_version = ?, segment_fingerprint = ?, issuer = ?, updated_utc = ?
                WHERE flight_plan_id = ?;
                """,
                (version, segment_fingerprint, issuer, now, plan_id),
            )
            conn.execute("COMMIT;")
            return {
                "flight_plan_id": plan_id,
                "previous_version": current,
                "current_version": version,
                "segment_fingerprint": segment_fingerprint,
                "issuer": issuer,
                "updated_utc": now,
                "unchanged": False,
            }
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()


def fetch_plan_registry(db_file: str | Path, flight_plan_id: str) -> dict[str, Any] | None:
    conn = open_wal_connection(db_file)
    try:
        row = conn.execute(
            "SELECT * FROM flight_plan_registry WHERE flight_plan_id = ?;",
            (str(flight_plan_id),),
        ).fetchone()
        return dict(row) if row is not None else None
    finally:
        conn.close()


def query_receipt_by_id(db_file: str | Path, receipt_id: str) -> dict[str, Any] | None:
    conn = open_wal_connection(db_file)
    try:
        row = conn.execute(
            "SELECT receipt_json FROM dispatch_receipts WHERE receipt_id = ?;",
            (receipt_id,),
        ).fetchone()
        return json.loads(str(row["receipt_json"])) if row is not None else None
    finally:
        conn.close()


def query_recent_receipts(db_file: str | Path, limit: int = 30) -> list[dict[str, Any]]:
    conn = open_wal_connection(db_file)
    try:
        rows = conn.execute(
            "SELECT receipt_json FROM dispatch_receipts ORDER BY issued_utc DESC, receipt_id DESC LIMIT ?;",
            (max(1, int(limit)),),
        ).fetchall()
        return [json.loads(str(r["receipt_json"])) for r in rows]
    finally:
        conn.close()


def atomic_dump_json(destination: Path, document: dict[str, Any]) -> Path:
    """Write JSON atomically via sibling temporary file + fsync + os.replace."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    fd, tmp_file = tempfile.mkstemp(prefix=".notam_dump_", suffix=".tmp", dir=str(destination.parent))
    tmp_path = Path(tmp_file)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_path, destination)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return destination
