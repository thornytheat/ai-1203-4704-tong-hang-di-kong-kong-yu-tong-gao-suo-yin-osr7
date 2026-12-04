"""Parser unifying Z/+08:00 timestamps to UTC (TRAP-11), [start, end) bounds (TRAP-23), and quarantine."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Iterable

from .contracts import (
    ParsedNotamBatch,
    ParsedNotamRecord,
    QuarantinedNotamItem,
    UtcHalfOpenWindow,
)

GRID_CODE_PATTERN = re.compile(r"^G\d{2}[NS]-\d{3}[EW]-L\d{2}$")
NOTAM_ID_PATTERN = re.compile(r"^[A-Z]\d{4}-[A-Z0-9_-]{3,20}$")
VALID_ACTIONS = frozenset({"UPSERT", "CANCEL"})
VALID_RESTRICTIONS = frozenset(
    {"PROHIBITED", "RESTRICTED", "DRONE_SWARM", "HELI_CORRIDOR", "WEATHER_SHEAR", "ADVISORY"}
)
WORD_SEGMENT_RE = re.compile(r"[a-zA-Z0-9_-]+|[\u4e00-\u9fff]+")


def parse_utc_timestamp_seconds(raw_timestamp: str) -> tuple[int, str]:
    """Normalize ISO-8601 strings mixing Z and ±HH:MM offsets into UTC epoch seconds (TRAP-11)."""
    if not isinstance(raw_timestamp, str) or not raw_timestamp.strip():
        raise ValueError("MISSING_TIMESTAMP")
    cleaned = raw_timestamp.strip()
    if cleaned.endswith(("Z", "z")):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError as exc:
        raise ValueError(f"MALFORMED_TIMESTAMP:{raw_timestamp}") from exc
    if dt.tzinfo is None:
        raise ValueError(f"MISSING_TIMEZONE_OFFSET:{raw_timestamp}")
    utc_dt = dt.astimezone(timezone.utc)
    epoch_s = int(utc_dt.timestamp())
    canonical_iso = utc_dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    return epoch_s, canonical_iso


def assign_time_bucket(utc_epoch_s: int, bucket_minutes: int = 15) -> str:
    """Map UTC epoch seconds into deterministic half-open [bucket_start, bucket_end) slot."""
    step_s = max(1, int(bucket_minutes)) * 60
    floored = (int(utc_epoch_s) // step_s) * step_s
    dt = datetime.fromtimestamp(floored, tz=timezone.utc)
    return dt.strftime("%Y%m%dT%H%MZ")


def tokenize_bulletin_text(summary: str, grid_cells: Iterable[str], restriction_type: str) -> tuple[str, ...]:
    """Extract lowercase indexable terms and CJK bi-grams from NOTAM summary text."""
    seen: list[str] = []
    seen_set: set[str] = set()

    def _add(tok: str) -> None:
        clean = tok.strip().lower()
        if clean and clean not in seen_set:
            seen_set.add(clean)
            seen.append(clean)

    _add(restriction_type)
    for cell in grid_cells:
        _add(cell)

    for segment in WORD_SEGMENT_RE.findall(summary or ""):
        if segment.isascii():
            _add(segment)
        else:
            _add(segment)
            if len(segment) >= 2:
                for idx in range(len(segment) - 1):
                    _add(segment[idx:idx + 2])
    return tuple(seen)


def parse_single_notam(
    raw: dict[str, Any],
    bucket_minutes: int = 15,
    altitude_ceiling_m: int = 3000,
) -> tuple[ParsedNotamRecord | None, QuarantinedNotamItem | None]:
    """Parse one raw NOTAM payload; quarantine truncated or inverted records with reason codes."""
    if not isinstance(raw, dict):
        return None, QuarantinedNotamItem("UNKNOWN", ("NON_OBJECT_RECORD",), str(raw)[:120])

    notam_id = str(raw.get("notam_id", "")).strip().upper()
    action = str(raw.get("action", "UPSERT")).strip().upper()
    restriction = str(raw.get("restriction_type", "")).strip().upper()
    summary = str(raw.get("summary", "")).strip()
    reasons: list[str] = []

    if not notam_id or not NOTAM_ID_PATTERN.match(notam_id):
        reasons.append("INVALID_NOTAM_ID")
    if action not in VALID_ACTIONS:
        reasons.append(f"UNSUPPORTED_ACTION:{action}")
    if restriction not in VALID_RESTRICTIONS:
        reasons.append(f"UNKNOWN_RESTRICTION_TYPE:{restriction}")
    if not summary:
        reasons.append("TRUNCATED_EMPTY_SUMMARY")

    raw_grids = raw.get("grid_cells")
    cleaned_grids: list[str] = []
    if not isinstance(raw_grids, list) or not raw_grids:
        reasons.append("MISSING_GRID_CELLS")
    else:
        for cell in raw_grids:
            code = str(cell).strip().upper()
            if not GRID_CODE_PATTERN.match(code):
                reasons.append(f"MALFORMED_GRID_CODE:{code}")
            elif code not in cleaned_grids:
                cleaned_grids.append(code)

    try:
        lower_m = int(raw["lower_m"])
        upper_m = int(raw["upper_m"])
        if lower_m < 0 or upper_m <= lower_m or upper_m > altitude_ceiling_m:
            reasons.append(f"INVALID_ALTITUDE_BAND:{lower_m}..{upper_m}")
    except (KeyError, TypeError, ValueError):
        lower_m, upper_m = 0, 0
        reasons.append("MISSING_OR_BAD_ALTITUDE")

    start_s = end_s = 0
    start_iso = end_iso = ""
    try:
        start_s, start_iso = parse_utc_timestamp_seconds(str(raw.get("effective_at", "")))
    except ValueError as exc:
        reasons.append(f"EFFECTIVE_TIME:{exc}")
    try:
        end_s, end_iso = parse_utc_timestamp_seconds(str(raw.get("expiry_at", "")))
    except ValueError as exc:
        reasons.append(f"EXPIRY_TIME:{exc}")

    if start_iso and end_iso and end_s <= start_s:
        reasons.append(f"EMPTY_OR_INVERTED_WINDOW:{start_iso}>={end_iso}")

    if reasons:
        excerpt = f"id={notam_id or 'MISSING'} action={action} summary={summary[:48]}"
        return None, QuarantinedNotamItem(
            raw_notam_id=notam_id or "MISSING",
            reason_codes=tuple(reasons),
            raw_excerpt=excerpt,
        )

    bucket_id = assign_time_bucket(start_s, bucket_minutes=bucket_minutes)
    window = UtcHalfOpenWindow(
        start_epoch_s=start_s,
        end_epoch_s=end_s,
        start_utc_iso=start_iso,
        end_utc_iso=end_iso,
        start_bucket_id=bucket_id,
    )
    tokens = tokenize_bulletin_text(summary, cleaned_grids, restriction)
    slot_rank = max(1, int(raw.get("slot_rank", 1)))
    parsed = ParsedNotamRecord(
        notam_id=notam_id,
        action=action,
        grid_cells=tuple(cleaned_grids),
        lower_m=lower_m,
        upper_m=upper_m,
        window=window,
        restriction_type=restriction,
        summary=summary,
        tokens=tokens,
        slot_rank=slot_rank,
    )
    return parsed, None


def parse_notam_batch(
    batch_payload: dict[str, Any],
    bucket_minutes: int = 15,
    altitude_ceiling_m: int = 3000,
) -> ParsedNotamBatch:
    """Parse an entire NOTAM batch payload, isolating bad items without aborting valid records."""
    batch_code = str(batch_payload.get("batch_code", "UNNAMED-BATCH")).strip()
    issuer = str(batch_payload.get("issuer", "ga_atc")).strip()
    raw_items = batch_payload.get("records", [])
    valid: list[ParsedNotamRecord] = []
    quarantined: list[QuarantinedNotamItem] = []

    if not isinstance(raw_items, list):
        quarantined.append(
            QuarantinedNotamItem("BATCH", ("RECORDS_NOT_LIST",), str(raw_items)[:100])
        )
    else:
        for entry in raw_items:
            parsed, bad = parse_single_notam(
                entry,
                bucket_minutes=bucket_minutes,
                altitude_ceiling_m=altitude_ceiling_m,
            )
            if parsed is not None:
                valid.append(parsed)
            elif bad is not None:
                quarantined.append(bad)

    return ParsedNotamBatch(
        batch_code=batch_code,
        issuer=issuer,
        valid_records=tuple(valid),
        quarantined=tuple(quarantined),
    )
