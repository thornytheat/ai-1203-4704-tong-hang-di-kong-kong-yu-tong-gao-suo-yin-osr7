"""Half-open temporal window evaluator (TRAP-23) with strict batch=1 vs batch=N invariance (TRAP-53)."""

from __future__ import annotations

from typing import Any, Iterable

from ..delta_segment_builder.contracts import CompiledIndexSegment
from ..notam_parser.service import (
    assign_time_bucket,
    parse_utc_timestamp_seconds,
    tokenize_bulletin_text,
)
from .contracts import (
    BatchWindowEvaluation,
    FlightCorridorQuery,
    WindowOverlapMatch,
)


def evaluate_half_open_overlap(
    start_a: int,
    end_a: int,
    start_b: int,
    end_b: int,
) -> int:
    """Return strictly positive overlap seconds between [start_a, end_a) and [start_b, end_b) (TRAP-23)."""
    if end_a <= start_a or end_b <= start_b:
        return 0
    left = start_a if start_a >= start_b else start_b
    right = end_a if end_a <= end_b else end_b
    return (right - left) if right > left else 0


def evaluate_altitude_overlap(
    flight_low_m: int,
    flight_high_m: int,
    notam_low_m: int,
    notam_high_m: int,
) -> tuple[int, float]:
    """Compute vertical intersection thickness and normalized ratio over flight band."""
    if flight_high_m <= flight_low_m or notam_high_m <= notam_low_m:
        return 0, 0.0
    lo = max(flight_low_m, notam_low_m)
    hi = min(flight_high_m, notam_high_m)
    if hi <= lo:
        return 0, 0.0
    overlap_m = hi - lo
    band = max(1, flight_high_m - flight_low_m)
    return overlap_m, min(1.0, overlap_m / band)


def enumerate_half_open_buckets(
    start_s: int,
    end_s: int,
    bucket_minutes: int = 15,
) -> tuple[str, ...]:
    """Enumerate all half-open time buckets touched by [start_s, end_s) without double-counting end_s."""
    if end_s <= start_s:
        return ()
    step_s = max(1, int(bucket_minutes)) * 60
    cursor = (start_s // step_s) * step_s
    buckets: list[str] = []
    while cursor < end_s:
        buckets.append(assign_time_bucket(cursor, bucket_minutes=bucket_minutes))
        cursor += step_s
    return tuple(buckets)


def build_flight_query(raw: dict[str, Any], default_top_n: int = 10) -> FlightCorridorQuery:
    """Normalize incoming flight plan JSON with mixed timezones into a FlightCorridorQuery."""
    plan_id = str(raw.get("flight_plan_id", "FP-UNNAMED")).strip()
    dispatcher = str(raw.get("dispatcher", "DSP-DEFAULT")).strip()
    raw_grids = raw.get("corridor_grids", [])
    grids = tuple(
        dict.fromkeys(str(g).strip().upper() for g in raw_grids if str(g).strip())
    )
    cruise_min = int(raw.get("cruise_min_m", 0))
    cruise_max = int(raw.get("cruise_max_m", 1200))
    if cruise_max <= cruise_min:
        raise ValueError(f"Invalid flight altitude range: {cruise_min}..{cruise_max}")

    start_s, start_iso = parse_utc_timestamp_seconds(str(raw["window_start"]))
    end_s, end_iso = parse_utc_timestamp_seconds(str(raw["window_end"]))
    if end_s <= start_s:
        raise ValueError(f"Flight window must satisfy start < end: {start_iso} >= {end_iso}")

    raw_kw = raw.get("keywords", "")
    if isinstance(raw_kw, list):
        kw_text = " ".join(str(x) for x in raw_kw)
    else:
        kw_text = str(raw_kw)
    keywords = tuple(
        tok
        for tok in tokenize_bulletin_text(kw_text, (), "")
        if tok
    )
    top_n = max(1, int(raw.get("top_n", default_top_n)))
    return FlightCorridorQuery(
        flight_plan_id=plan_id,
        dispatcher=dispatcher,
        corridor_grids=grids,
        cruise_min_m=cruise_min,
        cruise_max_m=cruise_max,
        window_start_s=start_s,
        window_end_s=end_s,
        window_start_utc=start_iso,
        window_end_utc=end_iso,
        keywords=keywords,
        top_n=top_n,
    )


class WindowValidityEvaluator:
    """Filters active segment NOTAMs by half-open [start, end) overlap without cross-batch drift."""

    def __init__(self, bucket_minutes: int = 15) -> None:
        self._bucket_minutes = max(1, int(bucket_minutes))

    def evaluate_single(
        self,
        segment: CompiledIndexSegment,
        query: FlightCorridorQuery,
    ) -> tuple[WindowOverlapMatch, ...]:
        """Evaluate every active NOTAM independently for one flight plan (batch-invariant)."""
        flight_span = max(1, query.duration_seconds())
        matches: list[WindowOverlapMatch] = []

        for nid in sorted(segment.records_by_id):
            rec = segment.records_by_id[nid]
            n_start = int(rec["effective_epoch_s"])
            n_end = int(rec["expiry_epoch_s"])
            overlap_s = evaluate_half_open_overlap(
                query.window_start_s,
                query.window_end_s,
                n_start,
                n_end,
            )
            if overlap_s <= 0:
                continue

            alt_m, alt_ratio = evaluate_altitude_overlap(
                query.cruise_min_m,
                query.cruise_max_m,
                int(rec["lower_m"]),
                int(rec["upper_m"]),
            )
            overlap_left = max(query.window_start_s, n_start)
            overlap_right = min(query.window_end_s, n_end)
            buckets = enumerate_half_open_buckets(
                overlap_left,
                overlap_right,
                bucket_minutes=self._bucket_minutes,
            )
            matches.append(
                WindowOverlapMatch(
                    notam_id=nid,
                    overlap_seconds=overlap_s,
                    overlap_ratio=min(1.0, overlap_s / flight_span),
                    altitude_overlap_m=alt_m,
                    altitude_overlap_ratio=alt_ratio,
                    active_bucket_ids=buckets,
                    record=rec,
                )
            )

        matches.sort(key=lambda m: (-m.overlap_ratio, -m.altitude_overlap_ratio, m.notam_id))
        return tuple(matches)

    def evaluate_batch(
        self,
        segment: CompiledIndexSegment,
        queries: Iterable[FlightCorridorQuery],
    ) -> BatchWindowEvaluation:
        """Evaluate multiple mixed-duration flight plans with zero shared mutable state (TRAP-53)."""
        query_list = list(queries)
        by_plan: dict[str, tuple[WindowOverlapMatch, ...]] = {}
        for plan in query_list:
            by_plan[plan.flight_plan_id] = self.evaluate_single(segment, plan)
        return BatchWindowEvaluation(
            epoch_id=segment.epoch_id,
            matches_by_plan_id=by_plan,
            batch_count=len(query_list),
        )
