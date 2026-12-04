"""Data contracts for half-open temporal validity evaluation and flight plans."""

from __future__ import annotations

from typing import Any, NamedTuple


class FlightSegmentSpec(NamedTuple):
    """One dispatched route leg (航段) with its own corridor, altitude band, and UTC window."""

    segment_id: str
    corridor_grids: tuple[str, ...]
    cruise_min_m: int
    cruise_max_m: int
    window_start_s: int
    window_end_s: int
    window_start_utc: str
    window_end_utc: str
    keywords: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "segment_id": self.segment_id,
            "corridor_grids": list(self.corridor_grids),
            "cruise_min_m": self.cruise_min_m,
            "cruise_max_m": self.cruise_max_m,
            "window_start_utc": self.window_start_utc,
            "window_end_utc": self.window_end_utc,
            "keywords": list(self.keywords),
        }


class FlightCorridorQuery(NamedTuple):
    """Normalized general-aviation flight corridor query with UTC half-open [start, end) window."""

    flight_plan_id: str
    dispatcher: str
    corridor_grids: tuple[str, ...]
    cruise_min_m: int
    cruise_max_m: int
    window_start_s: int
    window_end_s: int
    window_start_utc: str
    window_end_utc: str
    keywords: tuple[str, ...]
    top_n: int = 10
    plan_version: int = 1
    request_id: str = ""
    segments: tuple[FlightSegmentSpec, ...] = ()
    evidence_budget: int = 0

    def duration_seconds(self) -> int:
        return max(0, self.window_end_s - self.window_start_s)

    def effective_segments(self) -> tuple[FlightSegmentSpec, ...]:
        """Return declared route legs, or one implicit leg synthesized from plan-level fields."""
        if self.segments:
            return self.segments
        return (
            FlightSegmentSpec(
                segment_id="LEG-1",
                corridor_grids=self.corridor_grids,
                cruise_min_m=self.cruise_min_m,
                cruise_max_m=self.cruise_max_m,
                window_start_s=self.window_start_s,
                window_end_s=self.window_end_s,
                window_start_utc=self.window_start_utc,
                window_end_utc=self.window_end_utc,
                keywords=self.keywords,
            ),
        )

    def segment_view(self, segment: FlightSegmentSpec) -> "FlightCorridorQuery":
        """Project this query onto one leg so per-leg evaluation reuses the plan-level pipeline."""
        return self._replace(
            corridor_grids=segment.corridor_grids,
            cruise_min_m=segment.cruise_min_m,
            cruise_max_m=segment.cruise_max_m,
            window_start_s=segment.window_start_s,
            window_end_s=segment.window_end_s,
            window_start_utc=segment.window_start_utc,
            window_end_utc=segment.window_end_utc,
            keywords=segment.keywords,
            segments=(),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "flight_plan_id": self.flight_plan_id,
            "dispatcher": self.dispatcher,
            "corridor_grids": list(self.corridor_grids),
            "cruise_min_m": self.cruise_min_m,
            "cruise_max_m": self.cruise_max_m,
            "window_start_utc": self.window_start_utc,
            "window_end_utc": self.window_end_utc,
            "keywords": list(self.keywords),
            "top_n": self.top_n,
            "plan_version": self.plan_version,
            "request_id": self.request_id,
            "evidence_budget": self.evidence_budget,
            "segments": [s.as_dict() for s in self.segments],
        }


class WindowOverlapMatch(NamedTuple):
    """Single NOTAM surviving half-open temporal window intersection with overlap telemetry."""

    notam_id: str
    overlap_seconds: int
    overlap_ratio: float
    altitude_overlap_m: int
    altitude_overlap_ratio: float
    active_bucket_ids: tuple[str, ...]
    record: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return {
            "notam_id": self.notam_id,
            "overlap_seconds": self.overlap_seconds,
            "overlap_ratio": round(self.overlap_ratio, 6),
            "altitude_overlap_m": self.altitude_overlap_m,
            "altitude_overlap_ratio": round(self.altitude_overlap_ratio, 6),
            "active_bucket_ids": list(self.active_bucket_ids),
            "restriction_type": self.record.get("restriction_type", ""),
            "effective_utc": self.record.get("effective_utc", ""),
            "expiry_utc": self.record.get("expiry_utc", ""),
        }


class BatchWindowEvaluation(NamedTuple):
    """Batch evaluation output preserving per-plan isolation."""

    epoch_id: int
    matches_by_plan_id: dict[str, tuple[WindowOverlapMatch, ...]]
    batch_count: int
