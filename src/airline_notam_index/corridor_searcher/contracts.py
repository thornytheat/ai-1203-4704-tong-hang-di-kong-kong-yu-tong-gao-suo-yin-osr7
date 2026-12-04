"""Data contracts for corridor NOTAM search results and safe retrieval metrics."""

from __future__ import annotations

from typing import Any, NamedTuple


class RankedNotamHit(NamedTuple):
    """Single ranked low-altitude NOTAM candidate with multi-channel and softmax scores."""

    rank: int
    notam_id: str
    restriction_type: str
    grid_cells: tuple[str, ...]
    lower_m: int
    upper_m: int
    effective_utc: str
    expiry_utc: str
    summary: str
    grid_proximity_raw: float
    term_relevance_raw: float
    altitude_overlap_raw: float
    fused_rank_score: float
    urgency_logit: float
    urgency_probability: float
    overlap_seconds: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "rank": self.rank,
            "notam_id": self.notam_id,
            "restriction_type": self.restriction_type,
            "grid_cells": list(self.grid_cells),
            "lower_m": self.lower_m,
            "upper_m": self.upper_m,
            "effective_utc": self.effective_utc,
            "expiry_utc": self.expiry_utc,
            "summary": self.summary,
            "grid_proximity_raw": round(self.grid_proximity_raw, 6),
            "term_relevance_raw": round(self.term_relevance_raw, 6),
            "altitude_overlap_raw": round(self.altitude_overlap_raw, 6),
            "fused_rank_score": round(self.fused_rank_score, 6),
            "urgency_logit": round(self.urgency_logit, 6),
            "urgency_probability": round(self.urgency_probability, 6),
            "overlap_seconds": self.overlap_seconds,
        }


class CorridorSearchMetrics(NamedTuple):
    """Safe evaluation metrics under empty-hit or zero-positive-label regimes (TRAP-43)."""

    status_code: str
    empty_query_count: int
    precision_at_k: float | None
    recall_at_k: float | None
    pr_auc: float | None
    f1_score: float | None
    logsumexp_partition: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "status_code": self.status_code,
            "empty_query_count": self.empty_query_count,
            "precision_at_k": None if self.precision_at_k is None else round(self.precision_at_k, 6),
            "recall_at_k": None if self.recall_at_k is None else round(self.recall_at_k, 6),
            "pr_auc": None if self.pr_auc is None else round(self.pr_auc, 6),
            "f1_score": None if self.f1_score is None else round(self.f1_score, 6),
            "logsumexp_partition": round(self.logsumexp_partition, 6),
        }


class CorridorSearchResult(NamedTuple):
    """Complete corridor search outcome bound to active index epoch and safe status code."""

    flight_plan_id: str
    epoch_id: int
    cache_signature: str
    status_code: str
    hits: tuple[RankedNotamHit, ...]
    logsumexp_z: float
    diagnostics: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "flight_plan_id": self.flight_plan_id,
            "epoch_id": self.epoch_id,
            "cache_signature": self.cache_signature,
            "status_code": self.status_code,
            "hit_count": len(self.hits),
            "logsumexp_z": round(self.logsumexp_z, 6),
            "diagnostics": list(self.diagnostics),
            "hits": [h.as_dict() for h in self.hits],
        }
