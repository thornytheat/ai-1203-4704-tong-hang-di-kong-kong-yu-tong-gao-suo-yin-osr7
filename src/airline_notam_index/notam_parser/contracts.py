"""Contracts for parsed low-altitude NOTAM bulletins and quarantine diagnostics."""

from __future__ import annotations

from typing import Any, NamedTuple


class UtcHalfOpenWindow(NamedTuple):
    """Half-open UTC effective interval [start_epoch_s, end_epoch_s)."""

    start_epoch_s: int
    end_epoch_s: int
    start_utc_iso: str
    end_utc_iso: str
    start_bucket_id: str

    def contains_instant(self, instant_epoch_s: int) -> bool:
        """Return True iff instant falls inside half-open [start, end) (TRAP-23)."""
        return self.start_epoch_s <= instant_epoch_s < self.end_epoch_s

    def duration_seconds(self) -> int:
        return max(0, self.end_epoch_s - self.start_epoch_s)


class ParsedNotamRecord(NamedTuple):
    """Validated low-altitude airspace bulletin normalized to UTC and canonical grid codes."""

    notam_id: str
    action: str
    grid_cells: tuple[str, ...]
    lower_m: int
    upper_m: int
    window: UtcHalfOpenWindow
    restriction_type: str
    summary: str
    tokens: tuple[str, ...]
    slot_rank: int = 1

    def as_storage_dict(self) -> dict[str, Any]:
        return {
            "notam_id": self.notam_id,
            "action": self.action,
            "grid_cells": list(self.grid_cells),
            "lower_m": self.lower_m,
            "upper_m": self.upper_m,
            "effective_epoch_s": self.window.start_epoch_s,
            "expiry_epoch_s": self.window.end_epoch_s,
            "effective_utc": self.window.start_utc_iso,
            "expiry_utc": self.window.end_utc_iso,
            "start_bucket_id": self.window.start_bucket_id,
            "restriction_type": self.restriction_type,
            "summary": self.summary,
            "tokens": list(self.tokens),
            "slot_rank": self.slot_rank,
        }


class QuarantinedNotamItem(NamedTuple):
    """Isolated corrupted, truncated, or semantically inverted NOTAM input."""

    raw_notam_id: str
    reason_codes: tuple[str, ...]
    raw_excerpt: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "raw_notam_id": self.raw_notam_id,
            "reason_codes": list(self.reason_codes),
            "raw_excerpt": self.raw_excerpt,
        }


class ParsedNotamBatch(NamedTuple):
    """Partitioned ingestion result separating valid NOTAMs from quarantined records."""

    batch_code: str
    issuer: str
    valid_records: tuple[ParsedNotamRecord, ...]
    quarantined: tuple[QuarantinedNotamItem, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "batch_code": self.batch_code,
            "issuer": self.issuer,
            "valid_count": len(self.valid_records),
            "quarantined_count": len(self.quarantined),
            "valid_records": [r.as_storage_dict() for r in self.valid_records],
            "quarantined": [q.as_dict() for q in self.quarantined],
        }
